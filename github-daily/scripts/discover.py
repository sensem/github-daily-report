#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拓展发现：星数榜单之外的 8 个信息源。

    python discover.py --out data/discover.json [--force]

模块：
    new_repos    新项目速报（近 30 天新建 + 已有一定星数）
    help_wanted  求贡献榜（help-wanted issue 多）
    pypi         今日榜里的 Python 项目在 PyPI 的周下载量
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
import html
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

UA = "Mozilla/5.0 (compatible; github-daily/1.0)"
HEADERS = {"User-Agent": UA, "Accept": "application/json, text/html;q=0.9, */*;q=0.8"}
LIMIT = 5
CANDIDATE_LIMIT = 20
_REQUEST_COUNT = {"total": 0}


def _get(url, **kw):
    kw.setdefault("headers", HEADERS)
    kw.setdefault("timeout", 20)
    _REQUEST_COUNT["total"] += 1
    return requests.get(url, **kw)



GH_URL = re.compile(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")


def _gh_key(url):
    """从链接里认出 GitHub 仓库（owner/name），认不出返回空串。"""
    m = GH_URL.search(url or "")
    if not m:
        return ""
    owner, name = m.group(1), m.group(2)
    if name.endswith(".git"):
        name = name[:-4]
    return "%s/%s" % (owner, name)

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
    for it in (data.get("items") or [])[:CANDIDATE_LIMIT]:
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
    for it in (data.get("items") or [])[:CANDIDATE_LIMIT]:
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
    try:
        _REQUEST_COUNT["total"] += 1
        r = requests.get("https://pypi.org/pypi/%s/json" % pkg, headers=HEADERS, timeout=15)
        return r.json().get("info") or {} if r.status_code == 200 else None
    except Exception:
        return None


def _pypi_owner_repo(info):
    """从 PyPI 元数据里找出它指向的 GitHub 仓库，用于核实归属。"""
    urls = [info.get("home_page") or ""]
    urls += list((info.get("project_urls") or {}).values())
    for u in urls:
        m = re.search(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", u or "")
        if m:
            return ("%s/%s" % (m.group(1), m.group(2))).lower()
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
            return int((r.json().get("data") or {}).get("last_week") or 0)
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
    try:
        _REQUEST_COUNT["total"] += 1
        r = requests.get("https://registry.npmjs.org/" + pkg, headers=HEADERS, timeout=20)
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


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
        return int((r.json() or {}).get("downloads") or 0)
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
    hits = (r.json().get("hits") or [])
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
    data = r.json()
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
    entries = re.findall(r"<entry>(.*?)</entry>", r.text, re.S)[:LIMIT]
    items = []
    for e in entries:
        title = re.search(r"<title>(.*?)</title>", e, re.S)
        link = re.search(r'<link[^>]*href="([^"]+)"', e)
        content = re.search(r"<content[^>]*>(.*?)</content>", e, re.S)
        tagline = ""
        if content:
            raw = html.unescape(html.unescape(content.group(1)))
            m = re.search(r"<p>\s*(.*?)\s*</p>", raw, re.S)
            tagline = _trim(re.sub(r"<[^>]+>", " ", html.unescape(m.group(1)) if m else raw), 100)
        if not title:
            continue
        items.append({
            "title": _trim(html.unescape(title.group(1)), 80),
            "url": html.unescape(link.group(1)) if link else "https://www.producthunt.com/",
            "desc": tagline,
        })
    return {"ok": True, "items": items}


def collect_hellogithub():
    r = _get("https://api.hellogithub.com/v1/", params={"sort_by": "featured", "page": 1})
    data = r.json()
    items = []
    for it in (data.get("data") or [])[:CANDIDATE_LIMIT]:
        items.append({
            "repo": it.get("full_name"),
            "url": "https://github.com/" + (it.get("full_name") or ""),
            "title": _trim(it.get("title"), 60),
            "desc": _trim(it.get("summary"), 120),
        })
    return {"ok": True, "candidates": items, "candidate_total": len(data.get("data") or [])}


# --------------------------------------------------------------------------

def collect(snap, blocked, token="", muted=None):
    muted = set(muted or ())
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
        before_requests = _REQUEST_COUNT["total"]
        try:
            mod = fn()
        except Exception as exc:  # noqa: BLE001
            modules[name] = {"ok": False, "error": _trim(str(exc), 120), "items": []}
            continue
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
        # 统一补 key（能认出 GitHub 仓库的才补），并按黑名单过滤
        raw_items = mod.get("items") or []
        kept = []
        for it in raw_items:
            key = it.get("key") or it.get("repo") or _gh_key(it.get("url"))
            it["key"] = key or ""
            if key and key in blocked:
                continue
            if it.get("url") in muted:
                continue
            kept.append(it)
        mod["items"] = kept
        # 采集阶段挡掉的 + 渲染前再挡掉的
        mod["filtered"] = mod.get("filtered", 0) + (len(raw_items) - len(kept))
        modules[name] = mod
    return {
        "schema": 2,
        "ok": True,
        "date": datetime.now().strftime("%Y-%m-%d"),
        "snap_fetched_at": snap.get("fetched_at") or "",
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "request_count": _REQUEST_COUNT["total"],
        "modules": modules,
    }


def main():
    ap = argparse.ArgumentParser(description="收集拓展发现模块")
    ap.add_argument("--snap", default="data/render_input.json", help="抓取结果 JSON")
    ap.add_argument("--blocked", default="data/blacklist.json", help="黑名单 JSON")
    ap.add_argument("--out", default="data/discover.json")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    import os
    import pathlib

    out = pathlib.Path(args.out)
    if not args.force and out.exists():
        try:
            cur = json.loads(out.read_text(encoding="utf-8"))
            if cur.get("date") == datetime.now().strftime("%Y-%m-%d"):
                print("今天的拓展发现已缓存，跳过（--force 强制刷新）")
                return 0
        except Exception:
            pass

    snap = {}
    if os.path.exists(args.snap):
        snap = json.loads(pathlib.Path(args.snap).read_text(encoding="utf-8"))
    blocked = set()
    if os.path.exists(args.blocked):
        try:
            blocked = set(json.loads(pathlib.Path(args.blocked).read_text(encoding="utf-8"))["repos"])
        except Exception:
            blocked = set()

    muted = set()
    muted_path = out.parent / "muted_links.json"
    if muted_path.exists():
        try:
            muted = set(json.loads(muted_path.read_text(encoding="utf-8")).get("links") or [])
        except Exception:
            muted = set()

    data = collect(snap, blocked, muted=muted)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ok = [k for k, v in data["modules"].items() if v.get("ok")]
    bad = [k for k, v in data["modules"].items() if not v.get("ok")]
    print("拓展发现：%d 个模块成功，%d 个失败%s"
          % (len(ok), len(bad), ("（%s）" % "、".join(bad)) if bad else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
