#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub Trending 每日任务执行器。

渲染层在 render/（上游脚本的分支，可自由修改）；这里只做编排：
  1. 调用 render/fetch_trending.py 抓取日/周/月榜（url 已在源头拼对）
  2. 算出「近N日新增」等派生数据，写进 render_input.json 交给渲染层
  3. 调用 render/build_report.py 渲染日报 HTML（缺注解自动降级为「待补」）
  4. 与「上一次运行」的抓取结果做差异对比，输出 md + 注入日报 HTML
  5. 追加黑名单折叠、关注名单动态、名单同步区块，发布到输出目录

用法:
    python run_daily.py                    # 抓取 + 渲染 + 差异（每日任务用这个）
    python run_daily.py --no-fetch         # 用上一次抓取结果重渲染（补完注解后用）
    python run_daily.py --only-diff        # 只打印最近一次差异，不抓取不渲染

产物:
    data/last_raw.json            最近一次抓取的原始数据（下一次的对比基线）
    data/render_input.json        交给渲染层的输入（含 star_3d 等派生字段）
    data/snapshots/*.json         每次运行的存档
    data/annotations.json         注解缓存（owner/name -> intro/tags），跨天累积
    data/diff/<日期>.md           当日差异（人读）
    data/diff/latest.html         差异 HTML 片段（注入日报用）
    data/reports/<日期>.html      当日日报
    data/latest.html              最新日报（固定路径，方便打开）
"""

import argparse
import csv
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # github-daily/
WORKSPACE = ROOT.parent                             # 工作区
RENDER = ROOT / "render"                            # 我们自己的渲染层（上游分支，可自由改）
LEGACY_SKILL = WORKSPACE / "github-trending-daily"  # 上游原始副本，只作参考
VENDOR = ROOT / "vendor"                            # 内置最小 bs4（本机装不了 bs4）
DATA = ROOT / "data"

# 每日 HTML 的对外输出目录（可用 --outdir 或环境变量 GITHUB_DAILY_OUTDIR 覆盖）
DEFAULT_OUTDIR = Path(os.environ.get("GITHUB_DAILY_OUTDIR")
                      or (Path.home() / "Desktop" / "日报" / "github"))

PERIOD_CN = {"daily": "今日", "weekly": "本周", "monthly": "本月"}
PERIODS = ("daily", "weekly", "monthly")
TRENDING_PREFIX = "https://github.com/trending/"


def _stdout_utf8():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _load(path, default=None):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _dump(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def fix_urls(snap):
    """兼容旧快照：早期抓取把 url 拼成了 trending 列表页前缀，读历史时需要纠正。"""
    n = 0
    for period in snap.get("periods", {}).values():
        for repo in period.get("repos", []):
            u = repo.get("url") or ""
            if u.startswith(TRENDING_PREFIX):
                repo["url"] = "https://github.com/" + u[len(TRENDING_PREFIX):]
                n += 1
    return n


def fetch_snapshot(timeout_note=""):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = DATA / "last_raw.tmp.json"
    if tmp.exists():
        tmp.unlink()
    cmd = [
        sys.executable,
        str(RENDER / "fetch_trending.py"),
        "--out", str(tmp),
        "--periods", "daily,weekly,monthly",
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(VENDOR) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0 or not tmp.exists():
        raise RuntimeError(
            "抓取失败：\n<stdout>\n%s\n<stderr>\n%s" % (proc.stdout, proc.stderr))
    snap = _load(tmp, {})
    tmp.unlink()
    return snap


# --------------------------------------------------------------------------
# 差异计算
# --------------------------------------------------------------------------

def _period_index(snap, period):
    out = {}
    repos = (snap.get("periods", {}).get(period) or {}).get("repos") or []
    for i, r in enumerate(repos):
        key = "%s/%s" % (r.get("owner"), r.get("name"))
        out[key] = {
            "rank": i + 1,
            "total_stars": r.get("total_stars"),
            "period_stars": r.get("period_stars"),
            "lang": r.get("lang"),
        }
    return out


def compute_diff(prev, cur):
    """返回结构化差异：{period: {added, dropped, moved, star_jumps}}"""
    result = {}
    for period in PERIODS:
        cur_idx = _period_index(cur, period)
        if not cur_idx:
            continue
        prev_idx = _period_index(prev, period) if prev else {}
        added = [k for k in cur_idx if k not in prev_idx]
        dropped = [k for k in prev_idx if k not in cur_idx]
        moved = []
        star_jumps = []
        for k, c in cur_idx.items():
            p = prev_idx.get(k)
            if not p:
                continue
            rank_delta = p["rank"] - c["rank"]          # >0 = 排名上升
            if rank_delta:
                moved.append((k, rank_delta, p["rank"], c["rank"]))
            ps, cs = p.get("total_stars"), c.get("total_stars")
            if isinstance(ps, int) and isinstance(cs, int) and cs != ps:
                star_jumps.append((k, cs - ps, ps, cs))
        moved.sort(key=lambda x: -x[1])
        star_jumps.sort(key=lambda x: -x[1])
        result[period] = {
            "added": added,
            "dropped": dropped,
            "moved": moved,
            "star_jumps": star_jumps,
            "count": len(cur_idx),
        }
    return result


def diff_text(prev_at, cur_at, diff, missing_annotations, first_time=None):
    lines = []
    if not prev_at:
        lines.append("首次运行，没有上一份结果可对比。")
    else:
        lines.append("对比基线：%s → 本次 %s" % (prev_at, cur_at))
    lines.append("")

    if prev_at:
        for period in PERIODS:
            d = diff.get(period)
            if not d:
                continue
            head = "【%s榜】%d 个仓库" % (PERIOD_CN[period], d["count"])
            ft = first_time or set()
            n_first = sum(1 for k in d["added"] if k in ft)
            n_back = len(d["added"]) - n_first
            changes = []
            changes.append("首次进榜 %d" % n_first)
            changes.append("重回榜 %d" % n_back)
            changes.append("掉榜 %d" % len(d["dropped"]))
            changes.append("排名变动 %d" % len(d["moved"]))
            lines.append(head + "：" + "，".join(changes))
            for k in d["added"][:8]:
                lines.append(("  + 首次进榜  %s" if k in ft else "  ↩ 重回榜    %s") % k)
            for k in d["dropped"][:8]:
                lines.append("  - 掉榜    %s" % k)
            for k, delta, old, new in d["moved"][:5]:
                arrow = "↑" if delta > 0 else "↓"
                lines.append("  %s 排名 %s  #%d → #%d" % (arrow, k, old, new))
            for k, delta, old, new in d["star_jumps"][:5]:
                lines.append("  ★ 星数 %s  %s → %s（%+d）"
                             % (k, format(old, ","), format(new, ","), delta))
            if len(d["added"]) + len(d["dropped"]) + len(d["moved"]) == 0:
                lines.append("  榜单与上次一致，无进出与排名变化")
            lines.append("")

    if missing_annotations:
        lines.append("待补注解 %d 个：%s"
                     % (len(missing_annotations), "、".join(missing_annotations[:10])
                        + ("…" if len(missing_annotations) > 10 else "")))
    else:
        lines.append("注解齐全，无待补。")
    return "\n".join(lines).rstrip() + "\n"


def diff_html(prev_at, cur_at, diff, missing_annotations, first_time=None):
    # 折叠样式内联，保证单文件离线可用；<details> 原生展开，不需要 JS
    style = (
        "<style>"
        "#diff details{margin:0;padding:5px 0;border-top:1px dashed #d5e5dc}"
        "#diff details:first-of-type{border-top:0;padding-top:0}"
        "#diff summary{cursor:pointer;list-style:none;display:flex;align-items:baseline;"
        "gap:8px;flex-wrap:wrap;font-size:14px;font-weight:700;color:#1c1a17;outline:none}"
        "#diff summary::-webkit-details-marker{display:none}"
        "#diff summary .tri{font-size:10px;color:#0f6b5f;transition:transform .15s;display:inline-block}"
        "#diff details[open] summary .tri{transform:rotate(90deg)}"
        "#diff summary .hint{margin-left:auto;font-weight:400;font-size:12px;color:#0f6b5f}"
        "#diff details[open] summary .hint{visibility:hidden}"
        "#diff ul{margin:6px 0 2px;padding-left:44px;font-size:13.5px;color:#35322d;line-height:1.75}"
        "</style>"
    )
    if not prev_at:
        body = "<p style='margin:0;color:#6b675f'>首次运行，本次结果作为后续对比基线。</p>"
    else:
        blocks = []
        for period in PERIODS:
            d = diff.get(period)
            if not d:
                continue
            rows = []
            ft = first_time or set()
            for k in d["added"]:
                if k in ft:
                    rows.append("<li><b style='color:#0f6b5f'>+ 首次进榜</b> %s</li>"
                                % html.escape(k))
                else:
                    rows.append("<li><b style='color:#8a6d1f'>↩ 重回榜</b> %s</li>"
                                % html.escape(k))
            for k in d["dropped"]:
                rows.append("<li><b style='color:#b04a2f'>− 掉榜</b> %s</li>" % html.escape(k))
            for k, delta, old, new in d["moved"]:
                arrow = "↑" if delta > 0 else "↓"
                rows.append("<li>%s 排名 <code>%s</code> #%d → #%d</li>"
                            % (arrow, html.escape(k), old, new))
            for k, delta, old, new in d["star_jumps"]:
                rows.append("<li>★ 星数 <code>%s</code> %s → %s（%+d）</li>"
                            % (html.escape(k), format(old, ","), format(new, ","), delta))
            if not rows:
                rows.append("<li>榜单与上次一致</li>")
            n_first = sum(1 for k in d["added"] if k in ft)
            n_back = len(d["added"]) - n_first
            blocks.append(
                "<details><summary><span class='tri'>▶</span><span>%s榜</span>"
                "<span style='font-weight:400;font-size:13px;color:#6b675f'>"
                "%d 个仓库 · 首次 %d / 重回 %d / 掉榜 %d / 排名变动 %d</span>"
                "<span class='hint'>点击展开</span></summary><ul>%s</ul></details>"
                % (PERIOD_CN[period], d["count"], n_first, n_back,
                   len(d["dropped"]), len(d["moved"]), "".join(rows)))
        body = ("<p style='margin:0 0 4px;font-size:13px;color:#6b675f'>对比基线：%s → 本次 %s</p>"
                % (html.escape(str(prev_at)), html.escape(str(cur_at)))) + "".join(blocks)

    note = ""
    if missing_annotations:
        note = ("<p style='margin:8px 0 0;font-size:13px;color:#b04a2f'>待补注解 %d 个：%s</p>"
                % (len(missing_annotations),
                   html.escape("、".join(missing_annotations[:10])
                               + ("…" if len(missing_annotations) > 10 else ""))))
    return (
        "<section class=\"sec\" id=\"diff\" style=\"margin:0 0 34px;border:1px solid #cfe0d8;"
        "background:#f2f8f5;border-radius:10px;padding:16px 18px\">"
        + style +
        "<div style='border-bottom:1px solid #cfe0d8;padding-bottom:8px;margin-bottom:8px'>"
        "<span style='font-family:Georgia,serif;font-size:19px;font-weight:700'>与上次的差异</span>"
        "<span style='font-size:12.5px;color:#6b675f;margin-left:8px'>GitHub 趋势日报</span></div>"
        + body + note + "</section>"
    )


def missing_annotations(snap, annotations, extra_keys=None):
    """哪些仓库还缺中文注解：三榜 + 拓展发现里能认出仓库的条目。"""
    have = annotations.get("repos", {}) if annotations else {}
    missing = []
    for period in snap.get("periods", {}).values():
        for r in period.get("repos", []):
            key = "%s/%s" % (r.get("owner"), r.get("name"))
            ann = have.get(key) or {}
            if not ann.get("intro"):
                missing.append(key)
    for key in (extra_keys or ()):
        if not ((have.get(key) or {}).get("intro")):
            missing.append(key)
    # 去重保序
    seen, out = set(), []
    for k in missing:
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


# --------------------------------------------------------------------------
# 渲染
# --------------------------------------------------------------------------

DISCOVER_FILE = DATA / "discover.json"


def collect_discover(snap, blacklist):
    """拓展发现：当天首次渲染时抓一次，之后复用缓存。

    缓存不只看日期，还看它对应的抓取批次（snap_fetched_at）——同一天重跑抓取后要刷新。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    cached = _load(DISCOVER_FILE, {}) or {}
    if (cached.get("date") == today and (cached.get("modules") or {})
            and cached.get("snap_fetched_at") == (snap.get("fetched_at") or "")):
        return cached
    cmd = [
        sys.executable,
        str(ROOT / "scripts" / "discover.py"),
        "--snap", str(DATA / "last_raw.json"),
        "--blocked", str(DATA / "blacklist.json"),
        "--out", str(DISCOVER_FILE),
        "--force",
    ]
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        subprocess.run(cmd, env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=180)
    except Exception as exc:
        print("拓展发现抓取失败：%s" % exc)
    return _load(DISCOVER_FILE, {}) or {}


def build_report(context_path, annotations_path, out_path):
    cmd = [
        sys.executable,
        str(RENDER / "build_report.py"),
        "--context", str(context_path),
        "--annotations", str(annotations_path),
        "--template", str(RENDER / "assets" / "report_template.html"),
        "--out", str(out_path),
    ]
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError("渲染失败：\n<stdout>\n%s\n<stderr>\n%s"
                           % (proc.stdout, proc.stderr))
    return proc.stdout.strip()


WATCH_FACTS_FILE = DATA / "watch_facts.json"
GITHUB_API = "https://api.github.com"


SERVER_FILE = ROOT / "scripts" / "local_server.py"
SERVER_PORT = int(os.environ.get("GITHUB_DAILY_SERVER_PORT") or 8765)


SERVER_LABEL = {
    "running": "已在运行",
    "started": "已自动启动",
    "port-busy": "端口被其他程序占用",
    "missing": "服务脚本缺失",
    "failed": "启动失败，可用 python github-daily\\scripts\\local_server.py 手动起",
    "skipped": "已跳过（--no-server）",
}


def _server_ping(port=SERVER_PORT, timeout=0.8):
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/ping" % port, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8")).get("ok") is True
    except Exception:
        return False


def _port_open(port=SERVER_PORT, timeout=0.5):
    import socket
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        return sock.connect_ex(("127.0.0.1", port)) == 0
    finally:
        sock.close()


def ensure_local_server(port=SERVER_PORT):
    """生成日报时顺手确认按钮服务在跑；没跑就后台拉起（不阻塞本次日报）。"""
    if _server_ping(port):
        return "running"
    if _port_open(port):
        return "port-busy"
    if not SERVER_FILE.exists():
        return "missing"
    log = DATA / "local_server.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    with open(log, "ab") as fh:
        try:
            subprocess.Popen(
                [sys.executable, str(SERVER_FILE), "--port", str(port)],
                cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
                close_fds=True, creationflags=flags)
        except Exception as exc:                  # noqa: BLE001
            print("本地按钮服务启动异常：%s" % exc, file=sys.stderr)
            return "failed"
    for _ in range(20):
        time.sleep(0.15)
        if _server_ping(port):
            return "started"
    return "failed"


def _snapshot_date(snap):
    return (snap.get("fetched_at") or "")[:10]


def load_history():
    """把 data/snapshots/*.json 与 data/last_raw.json 读成 {日期: 快照}。

    同一天跑过多次只保留最后一次（统计口径是「进过多少天」，不是「跑过多少次」）。
    """
    by_date = {}
    files = sorted((DATA / "snapshots").glob("*.json"))
    last = DATA / "last_raw.json"
    if last.exists():
        files.append(last)
    for path in files:
        snap = _load(path)
        d = _snapshot_date(snap or {})
        if not snap or not d:
            continue
        prev = by_date.get(d)
        if prev is None or (snap.get("fetched_at") or "") >= (prev.get("fetched_at") or ""):
            by_date[d] = snap
    return by_date


def _iter_keys(snap):
    for period in PERIODS:
        for r in ((snap.get("periods", {}).get(period) or {}).get("repos") or []):
            yield period, "%s/%s" % (r.get("owner"), r.get("name")), r


def compute_history_stats(history):
    """{repo: {daily, weekly, monthly, total, first, last, lang, url}}，按天累加。"""
    stats = {}
    for date in sorted(history):
        for period, key, repo in _iter_keys(history[date]):
            s = stats.setdefault(key, {
                "daily": 0, "weekly": 0, "monthly": 0,
                "first": date, "last": date,
                "lang": repo.get("lang"), "url": repo.get("url"),
            })
            s[period] += 1
            s["first"] = min(s["first"], date)
            s["last"] = max(s["last"], date)
            if repo.get("lang"):
                s["lang"] = repo["lang"]
            if repo.get("url"):
                s["url"] = repo["url"]
    for s in stats.values():
        s["total"] = s["daily"] + s["weekly"] + s["monthly"]
    return stats


def write_stats_csv(stats, path, blacklist=None):
    """累计进榜统计表（utf-8-sig，Excel 直接打开不乱码）。"""
    blocked = set((blacklist or {}).get("repos", {}))
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(stats.items(), key=lambda kv: (-kv[1]["total"], -kv[1]["daily"], kv[0]))
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["仓库", "日榜次数", "周榜次数", "月榜次数", "合计",
                    "首见日期", "最近日期", "语言", "链接", "已屏蔽"])
        for key, s in rows:
            w.writerow([key, s["daily"], s["weekly"], s["monthly"], s["total"],
                        s["first"], s["last"], s["lang"] or "", s["url"] or "",
                        "是" if key in blocked else "否"])
    return len(rows)


def filter_diff(diff, blacklist):
    """黑名单项目不参与差异展示（它们本来就不该再打扰阅读）。"""
    blocked = set((blacklist or {}).get("repos", {}))
    if not blocked or not diff:
        return diff
    out = {}
    for period, d in diff.items():
        nd = dict(d)
        nd["added"] = [k for k in d.get("added") or [] if k not in blocked]
        nd["dropped"] = [k for k in d.get("dropped") or [] if k not in blocked]
        nd["moved"] = [m for m in d.get("moved") or [] if m[0] not in blocked]
        nd["star_jumps"] = [s for s in d.get("star_jumps") or [] if s[0] not in blocked]
        out[period] = nd
    return out


def _local_token():
    """本地 token 文件（gitignore，不进仓库）作为环境变量之外的兜底，避免撞匿名限流。"""
    for name in (".github-token-write.txt", ".github-token.txt", ".github-token-read.txt"):
        path = DATA.parent / name
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        m = re.search(r"(github_pat_[A-Za-z0-9_]+|gh[pousr]_[A-Za-z0-9]{20,})", text)
        if m:
            return m.group(1)
    return ""


def _api_get(path, params=None, timeout=15):
    import requests
    headers = {"User-Agent": "github-daily-report", "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or _local_token()
    if token:
        headers["Authorization"] = "Bearer " + token
    resp = requests.get(GITHUB_API + path, headers=headers, params=params, timeout=timeout)
    if resp.status_code == 404:
        return None
    if resp.status_code in (403, 429):
        raise RuntimeError("API 限流 HTTP %d" % resp.status_code)
    resp.raise_for_status()
    return resp.json()


def recent_star_delta(history, snap, today, days=3):
    """近 N 日新增星数：基线取离 (today-days) 最近的一次历史快照。

    返回 {repo: {delta, window, base}}；window 是基线距今天数（工作日节奏下通常是 3~4 天）。
    """
    dates = sorted(d for d in history if d < today)
    if not dates:
        return {}
    target = datetime.strptime(today, "%Y-%m-%d").date() - timedelta(days=days)

    def dist(d):
        dd = datetime.strptime(d, "%Y-%m-%d").date()
        return (abs((dd - target).days), dd > target)

    base_date = min(dates, key=dist)
    window = (datetime.strptime(today, "%Y-%m-%d").date()
              - datetime.strptime(base_date, "%Y-%m-%d").date()).days
    if window > 7:
        return {}
    base = {}
    for _p, k, r in _iter_keys(history[base_date]):
        if isinstance(r.get("total_stars"), int):
            base[k] = r["total_stars"]
    out = {}
    for _p, k, r in _iter_keys(snap):
        now = r.get("total_stars")
        if k in base and isinstance(now, int):
            out[k] = {"delta": now - base[k], "window": window, "base": base_date}
    return out


def attach_star_3d(snap, recent, days=3):
    """把近 N 日新增写进**日榜**快照的每个 repo，交给渲染层决定怎么显示。"""
    n = 0
    for repo in (snap.get("periods", {}).get("daily") or {}).get("repos", []):
        key = "%s/%s" % (repo.get("owner"), repo.get("name"))
        info = (recent or {}).get(key)
        if not info:
            continue
        repo["star_3d"] = dict(info)
        n += 1
    return n


def _local_watch_facts(repo, history, today, snap):
    """本地历史能给出的事实：上次上榜日期、间隔天数、星数变化。"""
    last_seen, stars_then = None, None
    for d in sorted(history):
        if d >= today:
            continue
        hit = None
        for _p, key, r in _iter_keys(history[d]):
            if key == repo:
                hit = r
                break
        if hit is not None:
            last_seen = d
            stars_then = hit.get("total_stars")
    stars_now = None
    for _p, key, r in _iter_keys(snap):
        if key == repo:
            stars_now = r.get("total_stars")
            break
    gap = None
    if last_seen:
        gap = (datetime.strptime(today, "%Y-%m-%d")
               - datetime.strptime(last_seen, "%Y-%m-%d")).days
    delta = None
    if isinstance(stars_then, int) and isinstance(stars_now, int):
        delta = stars_now - stars_then
    return {"last_seen": last_seen, "gap": gap, "star_delta": delta, "stars": stars_now}


def collect_watch_facts(watchlist, snap, history, today, extra_keys=None):
    """只为「今天出现过」的关注项目取更新事实；同一天重渲染复用缓存，避免重复打 API。

    extra_keys 用来把「拓展发现」里出现的关注项目也算进来——它们不一定在三个榜单上。
    """
    repos = list((watchlist or {}).get("repos", {}))
    if not repos:
        return {}
    today_keys = {k for _p, k, _r in _iter_keys(snap)} | set(extra_keys or ())
    cache = (_load(WATCH_FACTS_FILE, {"repos": {}}) or {}).get("repos", {})
    facts = {}
    for repo in repos:
        if repo not in today_keys:
            continue
        cached = cache.get(repo)
        if cached and cached.get("date") == today:
            facts[repo] = cached
            continue
        f = {"date": today}
        f.update(_local_watch_facts(repo, history, today, snap))
        # 提交数统计窗口：上次上榜那天起；从没上过榜则取最近 7 天
        since = f.get("last_seen") or (
            datetime.strptime(today, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
        f["commits_since"] = since
        try:
            meta = _api_get("/repos/" + repo) or {}
            f["pushed_at"] = meta.get("pushed_at")
            f["stars"] = meta.get("stargazers_count") or f.get("stars")
            f["open_issues"] = meta.get("open_issues_count")
            f["archived"] = bool(meta.get("archived"))
            f["description"] = (meta.get("description") or "").strip()[:240]
            try:
                rel = _api_get("/repos/%s/releases/latest" % repo)
                if rel and rel.get("tag_name"):
                    f["release"] = {"tag": rel.get("tag_name"),
                                    "at": rel.get("published_at")}
                    body = (rel.get("body") or "").strip()
                    if body:
                        if len(body) > 12000:
                            body = body[:7000] + "\n...\n" + body[-5000:]
                        f["release"]["body"] = body
            except Exception:
                pass
            try:
                commits = _api_get("/repos/%s/commits" % repo,
                                   {"since": since + "T00:00:00Z", "per_page": 100})
                if isinstance(commits, list):
                    f["commits"] = len(commits)
                    titles = []
                    for c in commits[:15]:
                        msg = ((c.get("commit") or {}).get("message") or "").strip()
                        first = msg.splitlines()[0] if msg else ""
                        if first:
                            titles.append(first[:100])
                    if titles:
                        f["commit_titles"] = titles
            except Exception:
                pass
        except Exception as exc:
            f["api_error"] = str(exc)[:120]
        facts[repo] = f
    _dump(WATCH_FACTS_FILE, {"date": today, "repos": facts})
    return facts


def main():
    _stdout_utf8()
    ap = argparse.ArgumentParser(description="GitHub Trending 每日任务")
    ap.add_argument("--no-fetch", action="store_true", help="用上次抓取结果重渲染")
    ap.add_argument("--only-diff", action="store_true", help="只打印最近一次差异")
    ap.add_argument("--outdir", default=str(DEFAULT_OUTDIR),
                    help="每日 HTML 与统计 CSV 的对外输出目录")
    ap.add_argument("--block", metavar="OWNER/NAME", help="加入黑名单并立即重渲染")
    ap.add_argument("--unblock", metavar="OWNER/NAME", help="移出黑名单并立即重渲染")
    ap.add_argument("--list-blocked", action="store_true", help="打印当前黑名单")
    ap.add_argument("--watch", metavar="OWNER/NAME", help="加入关注名单并立即重渲染")
    ap.add_argument("--unwatch", metavar="OWNER/NAME", help="移出关注名单并立即重渲染")
    ap.add_argument("--list-watched", action="store_true", help="打印关注名单")
    ap.add_argument("--no-server", action="store_true",
                    help="不检查/不自动启动本地按钮服务")
    args = ap.parse_args()

    DATA.mkdir(parents=True, exist_ok=True)
    ann_path = DATA / "annotations.json"
    annotations = _load(ann_path, {"summary": {}, "repos": {}})

    bl_path = DATA / "blacklist.json"
    blacklist = _load(bl_path, {"repos": {}})
    if not isinstance(blacklist, dict) or "repos" not in blacklist:
        blacklist = {"repos": {}}

    if args.list_blocked:
        keys = sorted(blacklist["repos"])
        print("黑名单共 %d 个：" % len(keys))
        for k in keys:
            print("  " + k)
        return 0

    changed = False
    for value, action in ((args.block, "add"), (args.unblock, "remove")):
        if not value:
            continue
        repo = value.strip()
        if "/" not in repo:
            print("仓库要写成 owner/name：%s" % repo, file=sys.stderr)
            return 2
        if action == "add":
            if repo not in blacklist["repos"]:
                blacklist["repos"][repo] = {"since": datetime.now().strftime("%Y-%m-%d")}
                changed = True
            print("已加入黑名单：%s" % repo)
        else:
            if blacklist["repos"].pop(repo, None) is not None:
                changed = True
            print("已移出黑名单：%s" % repo)
    if changed:
        _dump(bl_path, blacklist)
        args.no_fetch = True          # 改完直接重渲染，不必再抓一次

    wl_path = DATA / "watchlist.json"
    watchlist = _load(wl_path, {"repos": {}})
    if not isinstance(watchlist, dict) or "repos" not in watchlist:
        watchlist = {"repos": {}}

    if args.list_watched:
        keys = sorted(watchlist["repos"])
        print("关注名单共 %d 个：" % len(keys))
        for k in keys:
            note = (watchlist["repos"][k] or {}).get("note") or "（建议待补）"
            print("  %-42s %s" % (k, note))
        return 0

    wchanged = False
    for value, action in ((args.watch, "add"), (args.unwatch, "remove")):
        if not value:
            continue
        repo = value.strip()
        if "/" not in repo:
            print("仓库要写成 owner/name：%s" % repo, file=sys.stderr)
            return 2
        if action == "add":
            if repo not in watchlist["repos"]:
                watchlist["repos"][repo] = {
                    "since": datetime.now().strftime("%Y-%m-%d"), "note": ""}
                wchanged = True
            print("已加入关注名单：%s" % repo)
        else:
            if watchlist["repos"].pop(repo, None) is not None:
                wchanged = True
            print("已移出关注名单：%s" % repo)
    if wchanged:
        _dump(wl_path, watchlist)
        args.no_fetch = True

    if args.only_diff:
        p = DATA / "diff" / "latest.md"
        print(p.read_text(encoding="utf-8") if p.exists() else "还没有差异记录，先跑一次 run_daily.py")
        return 0

    now = datetime.now().astimezone()
    day = now.strftime("%Y-%m-%d")
    last_path = DATA / "last_raw.json"
    state_path = DATA / "diff" / "latest.json"

    if args.no_fetch:
        snap = _load(last_path)
        state = _load(state_path)
        if not snap or not state:
            print("没有可复用的抓取结果，请先完整跑一次（去掉 --no-fetch）", file=sys.stderr)
            return 2
        prev_at, cur_at = state.get("prev_at"), state.get("cur_at")
        diff = state.get("diff") or {}
    else:
        prev = _load(last_path)
        prev_at = prev.get("fetched_at") if prev else None
        snap = fetch_snapshot()
        cur_at = snap.get("fetched_at")
        diff = compute_diff(prev, snap)
        _dump(last_path, snap)
        _dump(DATA / "snapshots" / ("%s.json" % now.strftime("%Y%m%d-%H%M%S")), snap)

    # 黑名单项目不参与差异展示
    raw_diff = diff
    diff = filter_diff(raw_diff, blacklist)

    # 历史统计（含本次）：用于「累计上榜次数」与「新进榜/重回榜」判定
    history = load_history()
    stats = compute_history_stats(history)
    cur_date = _snapshot_date(snap) or day
    prior_keys = set()
    for d, old in history.items():
        if d >= cur_date:
            continue
        for _period, key, _repo in _iter_keys(old):
            prior_keys.add(key)
    added_all = set()
    added_by_period = {}
    if prev_at:
        for period in PERIODS:
            added_by_period[period] = set((diff.get(period) or {}).get("added") or [])
            added_all |= added_by_period[period]
    first_time = {k for k in added_all if k not in prior_keys}

    # 拓展发现先抓：它里面的项目也可能在关注名单里，供下面的关注事实一并覆盖
    discover = collect_discover(snap, blacklist)
    discover_keys = {it.get("key")
                     for m in (discover.get("modules") or {}).values()
                     for it in (m.get("items") or []) if it.get("key")}

    # 关注名单：对今天在榜或在拓展发现里出现过的关注项目取更新事实（有缓存则复用）
    watch_facts = collect_watch_facts(watchlist, snap, history, cur_date, discover_keys)

    miss = missing_annotations(snap, annotations, discover_keys)
    diff_md = diff_text(prev_at, cur_at, diff, miss, first_time)
    fragment = diff_html(prev_at, cur_at, diff, miss, first_time)

    (DATA / "diff").mkdir(parents=True, exist_ok=True)
    (DATA / "diff" / "latest.md").write_text(diff_md, encoding="utf-8")
    (DATA / "diff" / "latest.html").write_text(fragment, encoding="utf-8")
    (DATA / "diff" / ("%s.md" % day)).write_text(diff_md, encoding="utf-8")
    _dump(state_path, {"prev_at": prev_at, "cur_at": cur_at, "diff": raw_diff,
                       "missing": miss, "first_time": sorted(first_time)})

    # 渲染：先把「近N日新增」等派生数据算进快照，再一次性交给渲染层
    recent = recent_star_delta(history, snap, cur_date)
    attach_star_3d(snap, recent)
    if discover:
        mods = discover.get("modules") or {}
        ok = sum(1 for m in mods.values() if m.get("ok"))
        print("拓展发现：%d / %d 个模块（%s）" % (
            ok, len(mods),
            "、".join("%s %d" % (k, len((v.get("items") or []))) for k, v in mods.items())))

    context = {
        "date": day,
        "snap": snap,
        "added": {p: sorted(v) for p, v in added_by_period.items()},
        "first_time": sorted(first_time),
        "stats": stats,
        "blacklist": sorted((blacklist or {}).get("repos", {})),
        "watchlist": watchlist or {},
        "watch_facts": watch_facts or {},
        "diff_html": fragment,
        "discover": discover,
        "community_notes": (_load(DATA / "community_notes.json", {}) or {}).get("items", {}),
        "muted_links": (_load(DATA / "muted_links.json", {}) or {}).get("links", []),
    }
    context_path = DATA / "render_context.json"
    _dump(context_path, context)

    ann_path.parent.mkdir(parents=True, exist_ok=True)
    if not ann_path.exists():
        _dump(ann_path, {"summary": {}, "repos": {}})
    report = DATA / "reports" / ("%s.html" % day)
    report.parent.mkdir(parents=True, exist_ok=True)
    render_note = build_report(context_path, ann_path, report)
    shutil.copyfile(report, DATA / "latest.html")

    # 累计进榜统计表
    stats_path = DATA / "stats.csv"
    write_stats_csv(stats, stats_path, blacklist)

    # 对外输出：<输出目录>/<日期>.html 与 进榜统计.csv
    outdir = Path(args.outdir)
    published = stats_published = None
    publish_note = ""
    try:
        outdir.mkdir(parents=True, exist_ok=True)
        published = outdir / ("%s.html" % day)
        shutil.copyfile(report, published)
        stats_published = outdir / "进榜统计.csv"
        shutil.copyfile(stats_path, stats_published)
    except OSError as exc:
        publish_note = "警告：写入输出目录失败（%s），本次只保留工作区副本。" % exc
        published = stats_published = None

    # 生成完顺手确认按钮服务在跑（不在就后台拉起，不影响本次产物）
    server_state = "skipped" if args.no_server else ensure_local_server()

    print("=" * 68)
    print("GitHub 趋势日报 · %s" % day)
    print("=" * 68)
    print(diff_md.strip())
    print("-" * 68)
    if stats:
        print("进榜统计：%s ~ %s 共 %d 天记录，%d 个仓库；本次首次进榜 %d 个"
              % (min(history), max(history), len(history), len(stats), len(first_time)))
        for key, s in sorted(stats.items(),
                             key=lambda kv: (-kv[1]["total"], kv[0]))[:3]:
            print("  上榜最多：%-38s 日%d 周%d 月%d"
                  % (key, s["daily"], s["weekly"], s["monthly"]))
    if published:
        print("日报（对外）：%s" % published)
    else:
        print("日报（工作区）：%s" % report)
    print("日报（工作区）：%s" % report)
    print("统计表：%s%s" % (stats_path,
                          "" if not stats_published else "  |  对外：%s" % stats_published))
    print("本地按钮服务：%s（127.0.0.1:%d）"
          % (SERVER_LABEL.get(server_state, server_state), SERVER_PORT))
    if watch_facts:
        print("关注项目在榜 %d 个：%s" % (len(watch_facts), "、".join(watch_facts)))
        pending = [r for r in watch_facts
                   if not (watchlist["repos"].get(r) or {}).get("note")
                   or (watchlist["repos"].get(r) or {}).get("note_date") != cur_date]
        if pending:
            print("关注项目建议待复核 %d 个（写 note 和 note_date 后重跑 --no-fetch）：%s"
                  % (len(pending), "、".join(pending)))
    if blacklist["repos"]:
        print("黑名单：%d 个（不显示卡片，只在各板块末尾折叠列出）" % len(blacklist["repos"]))
    print("最新：%s" % (DATA / "latest.html"))
    if publish_note:
        print(publish_note)
    if miss:
        print("待补注解 %d 个，补完 data/annotations.json 后执行："
              "python scripts/run_daily.py --no-fetch" % len(miss))
    return 0


if __name__ == "__main__":
    sys.exit(main())
