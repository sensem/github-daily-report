#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拓展发现：星数榜单之外的 8 个信息源。

    python discover.py --out data/discover.json [--force | --retry-failed]

模块：
    new_repos    新项目速报（近 30 天新建 + 已有一定星数）
    help_wanted  求贡献榜（help-wanted issue 多）
    pypi         今日榜里的 Python 项目在 PyPI 的周下载量
    npm          JS / TS 项目的 npm 周下载量
    hn           Hacker News 上的 Show HN 精选
    lobsters     Lobsters 热门
    producthunt  Product Hunt 新品（官方 Atom feed）
    hellogithub  HelloGitHub 精选（中文编辑推荐）

任何一个源失败都只影响自己那一块：结果里对应模块写成 ok=false + error，
报告里显示「暂时取不到」，不影响其它模块和整份日报。

R2：新项目速报、求贡献榜、HelloGitHub 保留接口本次已经返回的候选池，
由 candidate_trial.py 在所有名单过滤之后决定展示哪些。这里不翻下一页、
不为补位多发请求；实际展示仍每栏最多 5 条。
"""

import argparse
import copy
import xml.etree.ElementTree as ET
import html
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import requests

from state_store import atomic_write_json

UA = "Mozilla/5.0 (compatible; github-daily/1.0)"
HEADERS = {"User-Agent": UA, "Accept": "application/json, text/html;q=0.9, */*;q=0.8"}
LIMIT = 5
CANDIDATE_LIMIT = 20
_REQUEST_COUNT = {"total": 0}


def _get(url, *, missing_ok=False, **kw):
    kw.setdefault("headers", HEADERS)
    kw.setdefault("timeout", 20)
    _REQUEST_COUNT["total"] += 1
    response = requests.get(url, **kw)
    if missing_ok and response.status_code == 404:
        return None
    if response.status_code != 200:
        raise RuntimeError("HTTP %s" % response.status_code)
    return response


def _items(doc, key=None):
    """只有符合协议的空列表才能记成无匹配项。"""
    if key is not None:
        if not isinstance(doc, dict) or doc.get("error") or doc.get("incomplete_results"):
            raise ValueError("来源返回错误或不完整结果")
        doc = doc.get(key)
    if not isinstance(doc, list) or not all(isinstance(it, dict) for it in doc):
        raise ValueError("来源列表结构异常")
    return doc


GH_PATH = re.compile(r"/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)(?:/|$)")
GH_NON_REPO = {"topics", "orgs", "users", "settings", "marketplace", "collections",
               "sponsors", "features", "explore", "search", "trending", "login", "apps"}


def _gh_key(url):
    """只认 GitHub 仓库路径，兼容包元数据中的 Git 地址及仓库内的深层链接。"""
    if not isinstance(url, str):
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if (parsed.hostname not in ("github.com", "www.github.com")
            or parsed.scheme not in ("http", "https", "git", "git+https", "ssh", "git+ssh")):
        return ""
    match = GH_PATH.match(parsed.path)
    if not match or match[1].lower() in GH_NON_REPO:
        return ""
    name = match[2].removesuffix(".git")
    return match[1] + "/" + name if name not in ("", ".", "..") else ""


def _trim(s, n=120):
    s = re.sub(r"\s+", " ", (s or "")).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _gh_get(path, params=None, token="", attempts=3):
    """带退避重试：GitHub 的二级限流（突发请求）也返回 403，等几秒通常就恢复。"""
    headers = dict(HEADERS)
    headers["Accept"] = "application/vnd.github+json"
    if token:
        headers["Authorization"] = "Bearer " + token
    last = ""
    for i in range(attempts):
        _REQUEST_COUNT["total"] += 1
        r = requests.get("https://api.github.com" + path, headers=headers,
                         params=params, timeout=25)
        if r.status_code in (403, 429):
            last = "HTTP %d %s" % (r.status_code, (r.text or "")[:80])
            wait = int(r.headers.get("Retry-After") or 0) or (2 + 3 * i)
            time.sleep(min(wait, 20))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("GitHub API 限流（重试 %d 次仍失败）：%s" % (attempts, last))


# --------------------------------------------------------------------------
# 三个 GitHub 侧的模块
# --------------------------------------------------------------------------

def collect_new_repos(token, blocked):
    since = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    data = _gh_get("/search/repositories", {
        "q": "created:>%s stars:>500" % since,
        "sort": "stars", "order": "desc", "per_page": 20,
    }, token)
    candidates = []
    for it in _items(data, "items")[:CANDIDATE_LIMIT]:
        key = it["full_name"]
        candidates.append({
            "repo": key,
            "url": it["html_url"],
            "stars": it.get("stargazers_count"),
            "lang": it.get("language") or "",
            "desc": _trim(it.get("description"), 110),
            "created": (it.get("created_at") or "")[:10],
        })
    return {"ok": True, "query": "created:>%s stars:>500" % since,
            "candidates": candidates}


def collect_help_wanted(token, blocked):
    data = _gh_get("/search/repositories", {
        "q": "help-wanted-issues:>20 stars:>1000",
        "sort": "help-wanted-issues", "order": "desc", "per_page": 20,
    }, token)
    candidates = []
    for it in _items(data, "items")[:CANDIDATE_LIMIT]:
        key = it["full_name"]
        if it.get("archived"):
            continue
        candidates.append({
            "repo": key,
            "url": it["html_url"],
            "stars": it.get("stargazers_count"),
            "issues": it.get("open_issues_count"),
            "lang": it.get("language") or "",
            "desc": _trim(it.get("description"), 100),
        })
    return {"ok": True, "query": "help-wanted-issues:>20 stars:>1000",
            "candidates": candidates}


# --------------------------------------------------------------------------
# PyPI：给今日榜里的 Python 项目补一个「真实使用量」
# --------------------------------------------------------------------------

def _pypi_candidates(name):
    base = name.lower()
    return list(dict.fromkeys([base, base.replace("_", "-"), base.replace("-", "_")]))


def _pypi_meta(pkg):
    r = _get("https://pypi.org/pypi/%s/json" % pkg, timeout=15, missing_ok=True)
    if r is None:
        return None
    info = r.json().get("info")
    if not isinstance(info, dict) or not info.get("name"):
        raise ValueError("PyPI 元数据异常")
    return info


def _pypi_owner_repo(info):
    """从 PyPI 元数据里找出它指向的 GitHub 仓库，用于核实归属。"""
    urls = [info.get("home_page") or ""]
    urls += list((info.get("project_urls") or {}).values())
    for u in urls:
        key = _gh_key(u)
        if key:
            return key.lower()
    return ""


def _pypi_week(pkg, attempts=2):
    for i in range(attempts):
        try:
            _REQUEST_COUNT["total"] += 1
            r = requests.get("https://pypistats.org/api/packages/%s/recent" % pkg,
                             headers=HEADERS, timeout=20)
            if r.status_code == 429:
                time.sleep(3 + 2 * i)
                continue
            if r.status_code != 200:
                return None
            return int(r.json()["data"]["last_week"])
        except Exception:
            return None
    return None


def collect_pypi(snap, blocked):
    """只收录能核实归属（PyPI 元数据里 GitHub 链接指向本仓库）的包，避免同名撞车。"""
    seen, items = set(), []
    python_total = 0
    for period in ("daily", "weekly", "monthly"):
        for r in (snap.get("periods", {}).get(period) or {}).get("repos", []):
            key = "%s/%s" % (r.get("owner"), r.get("name"))
            if key in seen:
                continue
            if (r.get("lang") or "") != "Python":
                continue
            seen.add(key)
            python_total += 1
            for cand in _pypi_candidates(r.get("name") or ""):
                info = _pypi_meta(cand)
                if not info:
                    continue
                if _pypi_owner_repo(info) != key.lower():
                    continue          # 同名但不是这个仓库：跳过
                items.append({
                    "repo": key,
                    "url": r.get("url") or ("https://github.com/" + key),
                    "package": cand,
                    "week": _pypi_week(cand),
                    "stars": r.get("total_stars"),
                })
                break
            if len(items) >= LIMIT:
                break
    return {"ok": True, "py_repos": python_total, "items": items}


def _npm_meta(pkg):
    r = _get("https://registry.npmjs.org/" + pkg, timeout=15, missing_ok=True)
    if r is None:
        return None
    meta = r.json()
    if not isinstance(meta, dict) or not meta.get("name") or meta.get("error"):
        raise ValueError("npm 元数据异常")
    return meta


def _npm_owner_repo(meta):
    """npm 包元数据里的 repository 字段，用来核实它确实属于这个 GitHub 仓库。"""
    repo = (meta or {}).get("repository")
    url = repo.get("url") if isinstance(repo, dict) else (repo or "")
    return _gh_key(url).lower()


def _npm_week(pkg):
    try:
        _REQUEST_COUNT["total"] += 1
        r = requests.get("https://api.npmjs.org/downloads/point/last-week/" + pkg,
                         headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        return int(r.json()["downloads"])
    except Exception:
        return None


def collect_npm(snap, blocked):
    """今日榜里 JS / TS 项目在 npm 的周下载量；只收元数据能核实归属的包。"""
    seen, items = set(), []
    js_total = 0
    for period in ("daily", "weekly", "monthly"):
        for r in (snap.get("periods", {}).get(period) or {}).get("repos", []):
            key = "%s/%s" % (r.get("owner"), r.get("name"))
            if key in seen:
                continue
            if (r.get("lang") or "") not in ("JavaScript", "TypeScript"):
                continue
            seen.add(key)
            js_total += 1
            name = (r.get("name") or "").lower()
            for cand in dict.fromkeys([name, name.replace("_", "-"), name.replace(".", "-")]):
                meta = _npm_meta(cand)
                if not meta:
                    continue
                if _npm_owner_repo(meta) != key.lower():
                    continue
                items.append({
                    "repo": key,
                    "url": r.get("url") or ("https://github.com/" + key),
                    "package": cand,
                    "week": _npm_week(cand),
                    "stars": r.get("total_stars"),
                })
                break
            if len(items) >= LIMIT:
                break
    return {"ok": True, "js_repos": js_total, "items": items}


# --------------------------------------------------------------------------
# 四个社区来源
# --------------------------------------------------------------------------

def collect_hn():
    since = int((datetime.now(timezone.utc) - timedelta(days=3)).timestamp())
    r = _get("https://hn.algolia.com/api/v1/search", params={
        "tags": "show_hn",
        "numericFilters": "points>60,created_at_i>%d" % since,
        "hitsPerPage": 30,
    })
    hits = _items(r.json(), "hits")
    hits.sort(key=lambda h: h.get("points") or 0, reverse=True)
    items = []
    for h in hits[:LIMIT]:
        items.append({
            "title": _trim(h.get("title"), 90),
            "url": h.get("url") or ("https://news.ycombinator.com/item?id=%s" % h.get("objectID")),
            "points": h.get("points") or 0,
            "comments": h.get("num_comments") or 0,
        })
    return {"ok": True, "items": items}


def collect_lobsters():
    r = _get("https://lobste.rs/hottest.json")
    data = _items(r.json())
    data.sort(key=lambda x: x.get("score") or 0, reverse=True)
    items = []
    for it in data[:LIMIT]:
        items.append({
            "title": _trim(it.get("title"), 90),
            "url": it.get("url") or it.get("short_id_url"),
            "score": it.get("score") or 0,
            "comments": it.get("comment_count") or 0,
        })
    return {"ok": True, "items": items}


def collect_producthunt():
    r = _get("https://www.producthunt.com/feed")
    feed = ET.fromstring(r.content)
    if feed.tag.rsplit("}", 1)[-1] != "feed":
        raise ValueError("Product Hunt 未返回 Atom feed")
    items = []
    for entry in feed.findall("{*}entry")[:LIMIT]:
        title = entry.findtext("{*}title") or ""
        link = next((n.get("href") for n in entry.findall("{*}link")
                     if n.get("rel", "alternate") == "alternate" and n.get("href")), None)
        if not title.strip() or not link:
            raise ValueError("Product Hunt 条目缺少标题或链接")
        raw = html.unescape(entry.findtext("{*}content") or "")
        m = re.search(r"<p>\s*(.*?)\s*</p>", raw, re.S)
        tagline = _trim(re.sub(r"<[^>]+>", " ", m.group(1) if m else raw), 100)
        items.append({"title": _trim(title, 80), "url": link, "desc": tagline})
    return {"ok": True, "items": items}


def collect_hellogithub():
    r = _get("https://api.hellogithub.com/v1/", params={"sort_by": "featured", "page": 1})
    data = r.json()
    items = []
    for it in _items(data, "data")[:CANDIDATE_LIMIT]:
        items.append({
            "repo": it.get("full_name"),
            "url": "https://github.com/" + (it.get("full_name") or ""),
            "title": _trim(it.get("title"), 60),
            "desc": _trim(it.get("summary"), 120),
        })
    return {"ok": True, "candidates": items, "candidate_total": len(data.get("data") or [])}


# --------------------------------------------------------------------------

def _business_day(snap):
    return (snap.get("fetched_at") or "")[:10] or datetime.now().strftime("%Y-%m-%d")


def matches_snapshot(doc, snap):
    """整批缓存必须结构完整。单个来源可以明确标记采集失败。"""
    if (not isinstance(doc, dict) or doc.get("schema") != 2 or doc.get("ok") is not True
            or doc.get("date") != _business_day(snap)
            or doc.get("snap_fetched_at") != (snap.get("fetched_at") or "")):
        return False
    modules = doc.get("modules")
    pools = {"new_repos", "help_wanted", "hellogithub"}
    if not isinstance(modules, dict) or set(modules) != pools | {"pypi", "npm", "hn", "lobsters", "producthunt"}:
        return False
    for name, mod in modules.items():
        if not isinstance(mod, dict) or not isinstance(mod.get("ok"), bool):
            return False
        fields = ["items"]
        if mod["ok"] and name in pools:
            fields.append("candidates")
        for field in fields:
            rows = mod.get(field)
            if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                return False
    return True


def retry_modules(doc):
    """旧版固定模块可能已丢弃被过滤的条目，联网时也需要补齐原始候选。"""
    return {name for name, mod in doc["modules"].items()
            if not mod["ok"] or (not doc.get("unfiltered") and mod.get("filtered")
                                  and name not in ("new_repos", "help_wanted", "hellogithub"))}


def collect(snap, blocked=None, token="", muted=None, *, previous=None):
    # 兼容旧调用参数。采集阶段不读个人名单，全部过滤统一放在展示阶段。
    blocked = set()
    reuse = previous if matches_snapshot(previous, snap) else None
    retry = retry_modules(reuse) if reuse else None
    initial_requests = _REQUEST_COUNT["total"]
    modules = {}
    tasks = [
        ("new_repos", lambda: collect_new_repos(token, blocked)),
        ("help_wanted", lambda: collect_help_wanted(token, blocked)),
        ("pypi", lambda: collect_pypi(snap, blocked)),
        ("npm", lambda: collect_npm(snap, blocked)),
        ("hn", collect_hn),
        ("lobsters", collect_lobsters),
        ("producthunt", collect_producthunt),
        ("hellogithub", collect_hellogithub),
    ]
    for name, fn in tasks:
        if reuse and name not in retry:
            modules[name] = copy.deepcopy(reuse["modules"][name])
            continue
        attempted = datetime.now().astimezone().isoformat(timespec="seconds")
        before_requests = _REQUEST_COUNT["total"]
        try:
            mod = fn()
            for it in mod.get("candidates", mod.get("items", [])):
                if (not (it.get("repo") or it.get("title")) or
                        not re.match(r"^https?://[^/\s]+", it.get("url") or "")):
                    raise ValueError("来源条目缺少有效标题或链接")
        except Exception as exc:  # noqa: BLE001
            modules[name] = {"ok": False, "error": _trim(str(exc), 120), "items": [],
                             "attempted_at": attempted,
                             "request_count": _REQUEST_COUNT["total"] - before_requests}
            continue
        mod["attempted_at"] = attempted
        mod["request_count"] = _REQUEST_COUNT["total"] - before_requests
        if name in ("new_repos", "help_wanted", "hellogithub"):
            raw_items = mod.get("candidates") or []
            kept = []
            for it in raw_items:
                key = it.get("key") or it.get("repo") or _gh_key(it.get("url"))
                it["key"] = key or ""
                kept.append(it)
            # 候选池原样保留；屏蔽、已关注、重复和近期展示都在拿到名单后统一处理。
            mod["candidates"] = kept
            mod["items"] = []
            mod["filtered"] = 0
            mod["selection_pending"] = True
            modules[name] = mod
            continue
        for it in mod.get("items") or []:
            it["key"] = it.get("key") or it.get("repo") or _gh_key(it.get("url")) or ""
        mod["filtered"] = 0
        modules[name] = mod
    return {
        "schema": 2,
        "ok": True,
        "unfiltered": True,
        "date": _business_day(snap),
        "snap_fetched_at": snap.get("fetched_at") or "",
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "request_count": sum(m.get("request_count", 0) for m in modules.values()),
        "last_attempt_requests": _REQUEST_COUNT["total"] - initial_requests,
        "modules": modules,
    }


def main():
    import os
    import pathlib
    import publication

    root = pathlib.Path(__file__).resolve().parents[1]
    home = publication.runtime_home(root)
    data = home / "data" if home != root else pathlib.Path("data")
    ap = argparse.ArgumentParser(description="收集拓展发现模块")
    ap.add_argument("--snap", default=str(data / "last_raw.json"), help="抓取结果 JSON")
    ap.add_argument("--muted", help=argparse.SUPPRESS)
    ap.add_argument("--blocked", help=argparse.SUPPRESS)
    ap.add_argument("--out", default=str(data / "discover.json"))
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--force", action="store_true")
    mode.add_argument("--retry-failed", action="store_true", help="仅补采同批失败来源和不完整的旧候选池")
    args = ap.parse_args()

    out = pathlib.Path(args.out).expanduser()
    try:
        publication.check_destination(root, home, out)
    except ValueError as exc:
        ap.error(str(exc))
    snap = {}
    if os.path.exists(args.snap):
        snap = json.loads(pathlib.Path(args.snap).read_text(encoding="utf-8-sig"))
    if args.retry_failed and (not snap.get("fetched_at") or _business_day(snap) != datetime.now().date().isoformat()):
        print("仅能补采当天的原始三榜批次，已保留现有缓存。", file=sys.stderr)
        return 2
    previous = None
    if not args.force and out.exists():
        try:
            cur = json.loads(out.read_text(encoding="utf-8-sig"))
            if matches_snapshot(cur, snap):
                if not args.retry_failed or not retry_modules(cur):
                    print("本批拓展发现已缓存，跳过（--force 强制刷新）")
                    return 0
                previous = cur
        except (ValueError, OSError):
            pass

    if args.retry_failed and previous is None:
        print("没有可补采的同批拓展缓存，已取消重试。", file=sys.stderr)
        return 2
    data = collect(snap, previous=previous)
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out, data)
    ok = [k for k, v in data["modules"].items() if v.get("ok")]
    bad = [k for k, v in data["modules"].items() if not v.get("ok")]
    print("拓展发现：%d 个模块成功，%d 个失败%s"
          % (len(ok), len(bad), ("（%s）" % "、".join(bad)) if bad else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
