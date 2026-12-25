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
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # github-daily/
WORKSPACE = ROOT.parent                             # 工作区
RENDER = ROOT / "render"                            # 我们自己的渲染层（上游分支，可自由改）
LEGACY_SKILL = WORKSPACE / "github-trending-daily"  # 上游原始副本，只作参考
VENDOR = ROOT / "vendor"                            # 内置最小 bs4（本机装不了 bs4）
DATA = ROOT / "data"
sys.path.insert(0, str(ROOT / "scripts"))
import state_store as list_state  # noqa: E402
import watch_tracking  # noqa: E402
import candidate_trial  # noqa: E402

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
    list_state.atomic_write_json(path, obj)


def _write_text(path, text, encoding="utf-8"):
    list_state.atomic_write_text(path, text, encoding=encoding)


class SnapshotValidationError(RuntimeError):
    """抓取进程返回了结构不完整或为空的批次；这类批次绝不能成为新基线。"""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("原始榜单校验失败：" + "；".join(self.errors))


_REPO_PART_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def validate_snapshot(snap):
    """只校验三份**原始**榜单，不看名单过滤后的卡片数。

    返回错误字符串列表；空列表代表可作为基线。HTTP 200 但解析为空、缺一个榜、
    仓库标识损坏或同榜重复，都会在这里被拦下，而不是进入差异和写盘。
    """
    errors = []
    if not isinstance(snap, dict):
        return ["抓取结果不是 JSON 对象"]
    if not isinstance(snap.get("fetched_at"), str) or not snap.get("fetched_at"):
        errors.append("缺少 fetched_at")
    periods = snap.get("periods")
    if not isinstance(periods, dict):
        errors.append("缺少 periods")
        return errors
    for period in PERIODS:
        pd = periods.get(period)
        if not isinstance(pd, dict):
            errors.append("%s榜缺失" % PERIOD_CN[period])
            continue
        repos = pd.get("repos")
        if not isinstance(repos, list):
            errors.append("%s榜 repos 不是列表" % PERIOD_CN[period])
            continue
        if not repos:
            errors.append("%s榜解析为空（原榜 0 个项目）" % PERIOD_CN[period])
            continue
        seen = set()
        for i, repo in enumerate(repos, 1):
            if not isinstance(repo, dict):
                errors.append("%s榜第 %d 项不是对象" % (PERIOD_CN[period], i))
                continue
            owner, name = repo.get("owner"), repo.get("name")
            if (not isinstance(owner, str) or not owner.strip()
                    or not isinstance(name, str) or not name.strip()):
                errors.append("%s榜第 %d 项缺 owner/name" % (PERIOD_CN[period], i))
                continue
            if "/" in owner or "/" in name or not _REPO_PART_RE.fullmatch(owner) \
                    or not _REPO_PART_RE.fullmatch(name):
                errors.append("%s榜第 %d 项仓库标识无效：%r/%r"
                              % (PERIOD_CN[period], i, owner, name))
                continue
            key = ("%s/%s" % (owner, name)).lower()
            if key in seen:
                errors.append("%s榜出现重复仓库：%s/%s" % (PERIOD_CN[period], owner, name))
            seen.add(key)
    return errors


def batch_id(snap):
    """本地批次身份：由真实抓取时间标识，缓存和状态推进都必须绑定它。"""
    return (snap or {}).get("fetched_at") or ""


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
DISCOVER_SCHEMA = 2


def _discover_failure(today, batch, error):
    """一个明确的“本次未取得”占位，绝不能携带上一批的条目。"""
    return {"schema": DISCOVER_SCHEMA, "ok": False, "date": today,
            "snap_fetched_at": batch, "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "error": str(error)[:240], "modules": {}, "selection": {}}


def collect_discover(snap, blacklist):
    """拓展发现：当天首次渲染时抓一次，之后复用缓存。

    缓存不只看日期，还看它对应的抓取批次（snap_fetched_at）——同一天重跑抓取后要刷新。
    子进程失败、缓存不是当前批次或没有候选池结构时，明确返回失败占位，不读旧条目凑数。
    """
    today = _snapshot_date(snap) or datetime.now().strftime("%Y-%m-%d")
    batch = batch_id(snap)
    cached = _load(DISCOVER_FILE, {}) or {}
    if (cached.get("schema") == DISCOVER_SCHEMA and cached.get("date") == today
            and cached.get("snap_fetched_at") == batch
            and cached.get("ok", True) and (cached.get("modules") or {})):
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
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=180)
    except Exception as exc:                       # noqa: BLE001
        print("拓展发现抓取失败：%s" % exc)
        return _discover_failure(today, batch, exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-180:]
        err = " discover.py 退出码 %d：%s" % (proc.returncode, detail)
        print("拓展发现抓取失败：" + err)
        return _discover_failure(today, batch, err)
    fresh = _load(DISCOVER_FILE, {}) or {}
    if (fresh.get("schema") != DISCOVER_SCHEMA or fresh.get("date") != today
            or fresh.get("snap_fetched_at") != batch
            or not isinstance(fresh.get("modules"), dict)):
        err = " discover.py 返回了不匹配本批次的文件"
        print("拓展发现抓取失败：" + err)
        return _discover_failure(today, batch, err)
    return fresh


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
WATCH_STATE_FILE = DATA / "watch_state.json"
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
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    w.writerow(["仓库", "日榜次数", "周榜次数", "月榜次数", "合计",
                "首见日期", "最近日期", "语言", "链接", "已屏蔽"])
    for key, s in rows:
        w.writerow([key, s["daily"], s["weekly"], s["monthly"], s["total"],
                    s["first"], s["last"], s["lang"] or "", s["url"] or "",
                    "是" if key in blocked else "否"])
    _write_text(path, buf.getvalue(), encoding="utf-8-sig")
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
    """本地历史能给出的事实：上次上三榜日期、间隔天数、星数变化。"""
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


def _watch_evidence(f, meta, release_status, latest_release, commits_status, commits,
                    baseline_at, prev_release_id, first_baseline):
    """把“拿到了什么证据”和“能下什么结论”分开。"""
    release_new = False
    release_in_window = False
    rel_id = rel_tag = rel_pub = None
    if release_status == "ok" and isinstance(latest_release, dict):
        rel_id = latest_release.get("id")
        rel_tag = latest_release.get("tag_name")
        rel_pub = latest_release.get("published_at") or latest_release.get("created_at")
        pub_dt, base_dt = watch_tracking.parse_time(rel_pub), watch_tracking.parse_time(baseline_at)
        release_in_window = bool(pub_dt and base_dt and pub_dt > base_dt)
        same_as_seen = prev_release_id is not None and rel_id is not None \
            and str(prev_release_id) == str(rel_id)
        release_new = bool(release_in_window and not same_as_seen and not first_baseline)

    commits_count = None
    commit_titles = []
    if commits_status == "ok" and isinstance(commits, list):
        commits_count = len(commits)
        for c in commits[:15]:
            msg = ((c.get("commit") or {}).get("message") or "").strip()
            first = msg.splitlines()[0] if msg else ""
            if first:
                commit_titles.append(first[:100])
        if commit_titles:
            f["commit_titles"] = commit_titles

    verified = bool(meta is not None and meta.get("_ok") and commits_status == "ok"
                    and release_status in ("ok", "no_release"))
    has_changes = bool(verified and not first_baseline
                       and (release_new or (commits_count or 0) > 0))
    ev = {
        "schema": 1,
        "verified": verified,
        "meta_status": "ok" if meta is not None and meta.get("_ok") else "failed",
        "release_status": release_status,
        "commits_status": commits_status,
        "commits_in_window": commits_count,
        "release_in_window": bool(release_in_window and not first_baseline),
        "release_new": bool(release_new),
        "same_release_as_last_verified": bool(release_in_window and not release_new
                                                and not first_baseline),
        "baseline_at": baseline_at,
        "baseline_date": (f.get("baseline_date") or ""),
        "baseline_source": f.get("baseline_source"),
        "first_baseline": bool(first_baseline),
        "has_changes": has_changes,
        "latest_release_id": rel_id,
        "latest_release_tag": rel_tag,
        "latest_release_published_at": rel_pub,
        "summary": "",
    }
    if verified:
        if first_baseline:
            ev["summary"] = "本次首次完整核实并建立基线，不据此声称自上次以后有变化。"
        elif has_changes:
            parts = []
            if release_new:
                parts.append("新版本 %s" % (rel_tag or "（无标签）"))
            if (commits_count or 0) > 0:
                parts.append("%d 次提交" % commits_count)
            ev["summary"] = "%s起核实到：%s。" % (
                watch_tracking.evidence_label(f.get("baseline_source")), "、".join(parts))
        else:
            if release_in_window and not release_new:
                ev["summary"] = "最新版本仍是上次已核实的 %s，本轮未见新版本或新提交。" % (rel_tag or "")
            else:
                ev["summary"] = "%s起未核实到新版本或新提交；星数变化本身不算更新证据。" % (
                    watch_tracking.evidence_label(f.get("baseline_source")),)
    else:
        ev["summary"] = "本次更新事实未核实，不能判断有没有变化。"
    f["evidence"] = ev
    return ev


def collect_watch_facts(watchlist, snap, history, today, extra_keys=None):
    """只为「今天出现过」的关注项目取事实，并按证据质量标注是否核实。

    同一天同一批次的补注重渲染复用缓存。版本、提交任一关键来源失败都标为
    未核实；只有本次核实成功且日报真正写出后，状态任务才推进基线时间。
    """
    repos = list((watchlist or {}).get("repos", {}))
    if not repos:
        return {}
    batch = batch_id(snap)
    today_keys = {k for _p, k, _r in _iter_keys(snap)} | set(extra_keys or ())
    cache_doc = _load(WATCH_FACTS_FILE, {"repos": {}}) or {}
    cache = cache_doc.get("repos", {}) if (cache_doc.get("schema") == 3
          and cache_doc.get("date") == today and cache_doc.get("batch_id") == batch) else {}
    state = watch_tracking.load_state(WATCH_STATE_FILE)
    exposure = candidate_trial.load_exposure_history(DATA / "exposure_history.json")
    facts = {}
    for repo in repos:
        if repo not in today_keys:
            continue
        cached = cache.get(repo)
        if cached and cached.get("schema") == 3:
            facts[repo] = cached
            continue
        entry = (watchlist.get("repos") or {}).get(repo) or {}
        ctx = watch_tracking.prior_context(repo, entry, history, exposure, state, today)
        f = {"schema": 3, "date": today, "batch_id": batch, "repo": repo,
             "checked_at": watch_tracking.utc_now_iso()}
        f.update(_local_watch_facts(repo, history, today, snap))
        # 兼容渲染层旧字段 last_seen（含义仍是上次上三榜），另记上次任一模块。
        f["last_seen"] = ctx["last_board_seen"]
        f["last_board_seen"] = ctx["last_board_seen"]
        f["last_appeared"] = ctx["last_appeared"]
        f["last_success_check_at"] = ctx["last_success_check_at"]
        f["last_success_check_date"] = ctx["last_success_check_date"]
        f["baseline_at"] = ctx["baseline_at"]
        f["baseline_date"] = ctx["baseline_date"]
        f["baseline_source"] = ctx["baseline_source"]
        f["first_baseline"] = ctx["first_baseline"]
        f["commits_since"] = ctx["baseline_date"]
        f["commits_since_at"] = ctx["baseline_at"]
        meta, release_status, latest_release, commits_status, commits = None, "not_checked", None, "not_checked", None
        try:
            raw_meta = _api_get("/repos/" + repo) or {}
            if isinstance(raw_meta, dict):
                raw_meta["_ok"] = True
                meta = raw_meta
                f["pushed_at"] = raw_meta.get("pushed_at")
                f["stars"] = raw_meta.get("stargazers_count") or f.get("stars")
                f["open_issues"] = raw_meta.get("open_issues_count")
                f["archived"] = bool(raw_meta.get("archived"))
                f["description"] = (raw_meta.get("description") or "").strip()[:240]
        except Exception as exc:  # noqa: BLE001
            f["api_error"] = str(exc)[:120]
        if meta is not None:
            try:
                latest_release = _api_get("/repos/%s/releases/latest" % repo)
                if latest_release is None or not latest_release.get("tag_name"):
                    release_status = "no_release"
                    latest_release = None
                else:
                    release_status = "ok"
                    body = (latest_release.get("body") or "").strip()
                    if len(body) > 12000:
                        body = body[:7000] + "\n...\n" + body[-5000:]
                    f["release"] = {
                        "id": latest_release.get("id"),
                        "tag": latest_release.get("tag_name"),
                        "at": latest_release.get("published_at") or latest_release.get("created_at"),
                        "published_at": latest_release.get("published_at") or latest_release.get("created_at"),
                        "url": latest_release.get("html_url"),
                        "body": body,
                    }
            except Exception as exc:  # noqa: BLE001
                release_status = "failed"
                f["release_error"] = str(exc)[:120]
            try:
                commits = _api_get("/repos/%s/commits" % repo,
                                   {"since": ctx["baseline_at"], "per_page": 100})
                if isinstance(commits, list):
                    commits_status = "ok"
                    f["commits"] = len(commits)
                else:
                    commits_status = "failed"
            except Exception as exc:  # noqa: BLE001
                commits_status = "failed"
                f["commits_error"] = str(exc)[:120]
        ev = _watch_evidence(f, meta, release_status, latest_release,
                             commits_status, commits, ctx["baseline_at"],
                             ctx["last_release_id"], ctx["first_baseline"])
        f["check_verified"] = ev["verified"]
        f["check_status"] = "verified" if ev["verified"] else "unverified"
        facts[repo] = f
    _dump(WATCH_FACTS_FILE, {"schema": 3, "date": today, "batch_id": batch,
                              "snap_fetched_at": batch, "repos": facts})
    return facts


RUN_STATUS_FILE = DATA / "run_status.json"


def _clock():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def record_run_status(result, stage, message="", errors=None, snap=None,
                      outputs=None, display_counts=None, extra=None):
    """独立的交付状态日志。失败时只写这份日志，不碰有效基线或成品。"""
    path = DATA / RUN_STATUS_FILE
    doc = _load(path, {}) or {}
    if not isinstance(doc, dict):
        doc = {}
    attempt = {"at": _clock(), "result": result, "stage": stage,
               "message": message, "errors": list(errors or [])}
    if snap:
        attempt["data_at"] = batch_id(snap)
    doc["last_attempt"] = attempt
    history = doc.get("attempts") if isinstance(doc.get("attempts"), list) else []
    history.append(attempt)
    doc["attempts"] = history[-80:]
    if result == "success":
        success = dict(attempt)
        success.update({"outputs": outputs or {}, "display_counts": display_counts or {},
                        "list_revision": extra.get("list_revision") if extra else None,
                        "r2": extra.get("r2") if extra else None})
        doc["last_success"] = success
    _dump(path, doc)
    return doc


def _read_sync_arg(value):
    if value == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(value).read_text(encoding="utf-8-sig")
    return json.loads(raw)


def _display_counts(snap, blacklist, watchlist):
    """账要能对上：原始榜数 = 屏蔽 + 关注 + 实际要展示的普通卡片。"""
    blocked = set((blacklist or {}).get("repos", {}))
    watched = set((watchlist or {}).get("repos", {}))
    out = {}
    for period in PERIODS:
        repos = ((snap.get("periods", {}).get(period) or {}).get("repos") or [])
        keys = {"%s/%s" % (r.get("owner"), r.get("name")) for r in repos}
        n_blocked = len(keys & blocked)
        n_watched = len(keys & watched)
        out[period] = {"raw": len(repos), "blocked": n_blocked,
                       "watched": n_watched,
                       "remaining": len(repos) - n_blocked - n_watched}
    return out


def _appearances_for_facts(snap, discover):
    """本次真正进入关注区的项目来自哪些模块；含只进入关注区的拓展候选来源。"""
    out = {}
    labels = ("daily", "weekly", "monthly", "new_repos", "help_wanted",
              "pypi", "npm", "hn", "lobsters", "producthunt", "hellogithub")
    cn = {"daily": "日榜", "weekly": "周榜", "monthly": "月榜",
          "new_repos": "新项目速报", "help_wanted": "求贡献榜", "pypi": "PyPI",
          "npm": "npm", "hn": "HN", "lobsters": "Lobsters",
          "producthunt": "Product Hunt", "hellogithub": "HelloGitHub"}
    for pid in ("daily", "weekly", "monthly"):
        for r in (snap.get("periods", {}).get(pid) or {}).get("repos", []):
            out.setdefault("%s/%s" % (r.get("owner"), r.get("name")), []).append(cn[pid])
    for mid in labels[3:]:
        mod = ((discover or {}).get("modules") or {}).get(mid) or {}
        for it in (mod.get("items") or []):
            key = it.get("key")
            if key and cn[mid] not in out.setdefault(key, []):
                out[key].append(cn[mid])
    for key, srcs in ((discover or {}).get("watch_sources") or {}).items():
        for src in srcs:
            if src not in out.setdefault(key, []):
                out[key].append(src)
    return out


def main():
    _stdout_utf8()
    ap = argparse.ArgumentParser(description="GitHub Trending 每日任务")
    ap.add_argument("--no-fetch", action="store_true", help="用上次抓取结果重渲染")
    ap.add_argument("--only-diff", action="store_true", help="只打印最近一次差异")
    ap.add_argument("--outdir", default=str(DEFAULT_OUTDIR),
                    help="每日 HTML 与统计 CSV 的对外输出目录")
    ap.add_argument("--block", metavar="OWNER/NAME", help="加入屏蔽名单并立即重渲染")
    ap.add_argument("--unblock", metavar="OWNER/NAME", help="移出屏蔽名单并立即重渲染")
    ap.add_argument("--list-blocked", action="store_true", help="打印当前屏蔽名单")
    ap.add_argument("--watch", metavar="OWNER/NAME", help="加入关注名单并立即重渲染")
    ap.add_argument("--unwatch", metavar="OWNER/NAME", help="移出关注名单并立即重渲染")
    ap.add_argument("--list-watched", action="store_true", help="打印关注名单")
    ap.add_argument("--undo-last", action="store_true", help="撤销最近一次已生效的名单操作")
    ap.add_argument("--list-conflicts", action="store_true", help="列出旧名单冲突，不自动清理")
    ap.add_argument("--resolve-conflict", nargs=2, metavar=("OWNER/NAME", "CHOICE"),
                    help="逐项裁决旧冲突：CHOICE 为 watch / block / normal")
    ap.add_argument("--sync-preview", metavar="FILE",
                    help="预览跨设备同步包（只读，不写入）；- 表示标准输入")
    ap.add_argument("--sync-apply", metavar="FILE",
                    help="应用同步包中三方合并安全的项，冲突不覆盖")
    ap.add_argument("--r2-refill", choices=("on", "off", "status"), default=None,
                    help="R2 拓展候选补位试验开关（默认关闭）；status 查看当前值")
    ap.add_argument("--r2-report", action="store_true", help="查看最近 10 个发布日的 R2 本地计数")
    ap.add_argument("--no-server", action="store_true",
                    help="不检查/不自动启动本地按钮服务")
    args = ap.parse_args()

    DATA.mkdir(parents=True, exist_ok=True)
    ann_path = DATA / "annotations.json"
    bl_path = DATA / "blacklist.json"
    wl_path = DATA / "watchlist.json"

    only_diff = args.only_diff
    list_requested = bool(args.list_blocked or args.list_watched or args.list_conflicts)
    mutations_requested = bool(args.block or args.unwatch or args.unblock or args.watch
                               or args.undo_last or args.resolve_conflict
                               or args.sync_apply is not None
                               or args.r2_refill in ("on", "off"))
    info_only = bool((args.sync_preview is not None or args.r2_report
                      or args.r2_refill == "status") and not mutations_requested
                     and not args.no_fetch and not list_requested)

    # ---- 名单操作：CLI、页面和同步包共用 state_store 的唯一状态机 ----
    try:
        state_snap = list_state.load_snapshot(DATA)
        blacklist, watchlist = list_state.effective_lists(DATA)
    except list_state.StateError as exc:
        print("名单状态错误：%s" % exc.message, file=sys.stderr)
        return 2

    if args.list_blocked:
        keys = sorted((blacklist or {}).get("repos", {}))
        print("屏蔽名单共 %d 个：" % len(keys))
        for k in keys:
            print("  " + k)
    if args.list_watched:
        keys = sorted((watchlist or {}).get("repos", {}))
        print("关注名单共 %d 个：" % len(keys))
        for k in keys:
            note = (watchlist["repos"][k] or {}).get("note") or "（建议待补）"
            print("  %-42s %s" % (k, note))
    if args.list_conflicts:
        conflicts = state_snap.get("conflicts") or []
        if conflicts:
            print("旧名单冲突 %d 个（尚未自动清理，请逐项 --resolve-conflict）：" % len(conflicts))
            for k in conflicts:
                print("  " + k)
        else:
            print("没有旧名单冲突。")

    if args.r2_refill == "status":
        print("R2 拓展候选补位试验：%s（默认关闭；环境变量 GITHUB_DAILY_R2_REFILL 可临时覆盖）"
              % ("开启" if candidate_trial.r2_enabled(DATA) else "关闭"))
    if args.r2_report:
        summary = candidate_trial.trial_summary(
            candidate_trial.load_exposure_history(DATA / candidate_trial.EXPOSURE_FILE))
        print("R2 本地计数（最近 %d 个发布日，%s ~ %s）："
              % (summary["days"], summary.get("from") or "—", summary.get("to") or "—"))
        for mode, label in (("control", "旧版对照"), ("treatment", "补位试验")):
            item = summary[mode]
            print("  %s：不同仓库 %d，仓库卡片 %d，近 5 日重复卡片 %d，请求 %d"
                  % (label, item["distinct_repos_in_period"], item["repo_cards"],
                     item["recent_repeat_cards"], item["requests"]))
        print("  额外请求：%d" % summary["extra_requests"])

    changed = False
    exit_code = 0
    try:
        for value, action in ((args.block, "block"), (args.unblock, "unblock"),
                              (args.watch, "watch"), (args.unwatch, "unwatch")):
            if not value:
                continue
            repo = value.strip()
            if "/" not in repo:
                print("仓库要写成 owner/name：%s" % repo, file=sys.stderr)
                return 2
            res = list_state.transition(DATA, repo, action, source="cli")
            print(res["message"])
            changed = changed or bool(res.get("applied"))
        if args.resolve_conflict:
            repo, choice = args.resolve_conflict[0].strip(), args.resolve_conflict[1].strip().lower()
            if "/" not in repo:
                print("仓库要写成 owner/name：%s" % repo, file=sys.stderr)
                return 2
            res = list_state.transition(DATA, repo, "resolve", choice=choice, source="cli")
            print(res["message"])
            changed = changed or bool(res.get("applied"))
        if args.undo_last:
            res = list_state.undo_latest(DATA, source="cli")
            print(res["message"])
            changed = changed or bool(res.get("applied"))
        if args.sync_preview is not None:
            package = _read_sync_arg(args.sync_preview)
            preview = list_state.preview_sync(DATA, package)
            print(list_state.format_sync_preview(preview))
        if args.sync_apply is not None:
            package = _read_sync_arg(args.sync_apply)
            applied_doc = list_state.apply_sync(DATA, package)
            if applied_doc["applied"]:
                for item in applied_doc["applied"]:
                    if item.get("applied"):
                        print(item["message"])
                changed = True
            else:
                print("同步包中没有可安全应用的新变更。")
            if applied_doc["conflicts"]:
                print(list_state.format_sync_preview({
                    "base_revision": package.get("base_revision"),
                    "local_revision": applied_doc["state"]["revision"],
                    "safe": [], "already": [], "conflicts": applied_doc["conflicts"]}))
                exit_code = 3
    except list_state.StateError as exc:
        print("名单操作未完成：%s" % exc.message, file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print("同步包无法读取：%s" % exc, file=sys.stderr)
        return 2

    if args.r2_refill in ("on", "off"):
        want = args.r2_refill == "on"
        candidate_trial.set_r2_enabled(DATA, want)
        print("R2 拓展候选补位试验已%s（只影响拓展三栏的候选选择）。" % ("开启" if want else "关闭"))
        changed = True

    # 同步包只有冲突、没有可应用项时到此结束，不能顺势触发一次完整抓取。
    if args.sync_apply is not None and not changed:
        return exit_code
    if info_only or (list_requested and not (changed or only_diff or args.r2_refill in ("on", "off")
                                              or args.undo_last or args.resolve_conflict)):
        return exit_code
    if only_diff:
        p = DATA / "diff" / "latest.md"
        print(p.read_text(encoding="utf-8") if p.exists() else "还没有差异记录，先跑一次 run_daily.py")
        return exit_code

    if changed:
        # 改完名单直接重渲染，不必再抓一次。
        args.no_fetch = True
        try:
            state_snap = list_state.load_snapshot(DATA)
            blacklist, watchlist = list_state.effective_lists(DATA)
        except list_state.StateError as exc:
            print("名单状态错误：%s" % exc.message, file=sys.stderr)
            return 2

    conflicts = state_snap.get("conflicts") or []
    if conflicts:
        print("⚠ 旧名单冲突（%d 个，未自动清理）：%s\n"
              "  请逐项运行 --resolve-conflict owner/name watch|block|normal" %
              (len(conflicts), "、".join(conflicts)))
    else:
        # 兼容旧日志里的一条提醒。
        _conflict = sorted(set((blacklist or {}).get("repos", {})) & set(watchlist.get("repos", {})))
        if _conflict:
            print("⚠ 镜像名单里仍有交集，请检查 list_state.json：%s" % "、".join(_conflict))

    now = datetime.now().astimezone()
    day = now.strftime("%Y-%m-%d")
    last_path = DATA / "last_raw.json"
    state_path = DATA / "diff" / "latest.json"
    r2_on = candidate_trial.r2_enabled(DATA)

    if args.no_fetch:
        snap = _load(last_path)
        state = _load(state_path)
        if not snap or not state:
            print("没有可复用的抓取结果，请先完整跑一次（去掉 --no-fetch）", file=sys.stderr)
            record_run_status("rejected", "reuse", "没有可复用的抓取结果或差异状态")
            return 2
        errors = validate_snapshot(snap)
        if errors:
            msg = "复用的原始榜单无效，未改动任何基线或成品"
            print(msg + "：" + "；".join(errors), file=sys.stderr)
            record_run_status("rejected", "raw_validation", msg, errors, snap)
            return 3
        prev_at, cur_at = state.get("prev_at"), state.get("cur_at")
        raw_diff = state.get("diff") or {}
    else:
        prev = _load(last_path)
        prev_at = prev.get("fetched_at") if prev else None
        try:
            snap = fetch_snapshot()
        except Exception as exc:  # noqa: BLE001
            msg = "抓取失败，保留上一份有效基线与成品：%s" % exc
            print(msg, file=sys.stderr)
            record_run_status("rejected", "fetch", str(exc)[:400])
            return 3
        errors = validate_snapshot(snap)
        if errors:
            msg = "原始三榜校验失败，未写入任何新基线或成品"
            print(msg + "：\n  - " + "\n  - ".join(errors), file=sys.stderr)
            record_run_status("rejected", "raw_validation", msg, errors, snap)
            return 3
        cur_at = batch_id(snap)
        raw_diff = compute_diff(prev, snap)
        # 只有原始数据通过校验才动差异基线和快照。
        _dump(last_path, snap)
        _dump(DATA / "snapshots" / ("%s.json" % now.strftime("%Y%m%d-%H%M%S")), snap)

    # 黑名单项目不参与差异展示；有效但全被名单过滤是正常结果，不是抓取失败。
    diff_filtered = filter_diff(raw_diff, blacklist)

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
            added_by_period[period] = set((diff_filtered.get(period) or {}).get("added") or [])
            added_all |= added_by_period[period]
    first_time = {k for k in added_all if k not in prior_keys}

    display_counts = _display_counts(snap, blacklist, watchlist)

    # 拓展发现：失败只降级本区，不把旧缓存内容冒充本批次。
    discover_raw = collect_discover(snap, blacklist)
    muted_links = ((_load(DATA / "muted_links.json", {}) or {}).get("links") or [])
    exposure_doc = candidate_trial.load_exposure_history(DATA / candidate_trial.EXPOSURE_FILE)
    discover, r2_meta = candidate_trial.select_discover(
        discover_raw, snap, blacklist, watchlist, muted_links, exposure_doc, r2_on, day)
    discover_keys = {it.get("key")
                     for m in (discover.get("modules") or {}).values()
                     for it in (m.get("items") or []) if it.get("key")}
    discover_keys |= set((discover.get("watch_sources") or {}).keys())

    old_pending = watch_tracking.pending_summary(watch_tracking.load_state(WATCH_STATE_FILE))
    watch_facts = collect_watch_facts(watchlist, snap, history, cur_date, discover_keys)
    annotations = _load(ann_path, {"summary": {}, "repos": {}})
    miss = missing_annotations(snap, annotations, discover_keys)
    diff_md = diff_text(prev_at, cur_at, diff_filtered, miss, first_time)
    fragment = diff_html(prev_at, cur_at, diff_filtered, miss, first_time)

    (DATA / "diff").mkdir(parents=True, exist_ok=True)
    _write_text(DATA / "diff" / "latest.md", diff_md)
    _write_text(DATA / "diff" / "latest.html", fragment)
    _write_text(DATA / "diff" / ("%s.md" % day), diff_md)
    _dump(state_path, {"prev_at": prev_at, "cur_at": cur_at, "diff": raw_diff,
                       "missing": miss, "first_time": sorted(first_time)})

    recent = recent_star_delta(history, snap, cur_date)
    attach_star_3d(snap, recent)
    if discover.get("ok") is False:
        print("拓展发现：本次未取得（%s）；已明确标记，未沿用旧缓存。"
              % (discover.get("error") or "无数据"))
    elif discover:
        mods = discover.get("modules") or {}
        ok = sum(1 for m in mods.values() if m.get("ok"))
        print("拓展发现：%d / %d 个模块（%s）" % (
            ok, len(mods), "、".join("%s %d" % (k, len((v.get("items") or [])))
                                      for k, v in mods.items())))

    context = {
        "date": day,
        "batch_id": cur_at,
        "snap": snap,
        "added": {p: sorted(v) for p, v in added_by_period.items()},
        "first_time": sorted(first_time),
        "stats": stats,
        "blacklist": sorted((blacklist or {}).get("repos", {})),
        "watchlist": watchlist or {},
        "watch_facts": watch_facts or {},
        "watch_state": watch_tracking.load_state(WATCH_STATE_FILE),
        "diff_html": fragment,
        "discover": discover,
        "community_notes": (_load(DATA / "community_notes.json", {}) or {}).get("items", {}),
        "muted_links": muted_links,
        "display_counts": display_counts,
        "list_revision": state_snap.get("revision", 0),
        "list_states": state_snap.get("states", {}),
        "list_conflicts": conflicts,
        "server_port": SERVER_PORT,
        "r2": discover.get("selection") or {"r2_enabled": bool(r2_on), "r2_ok": False},
    }
    context_path = DATA / "render_context.json"
    _dump(context_path, context)

    ann_path.parent.mkdir(parents=True, exist_ok=True)
    if not ann_path.exists():
        _dump(ann_path, {"summary": {}, "repos": {}})
    report = DATA / "reports" / ("%s.html" % day)
    report.parent.mkdir(parents=True, exist_ok=True)
    render_note = build_report(context_path, ann_path, report)
    report_html = report.read_text(encoding="utf-8")
    _write_text(DATA / "latest.html", report_html)

    stats_path = DATA / "stats.csv"
    write_stats_csv(stats, stats_path, blacklist)

    outdir = Path(args.outdir)
    published = stats_published = None
    publish_note = ""
    try:
        outdir.mkdir(parents=True, exist_ok=True)
        published = outdir / ("%s.html" % day)
        _write_text(published, report_html)
        stats_published = outdir / "进榜统计.csv"
        _write_text(stats_published, stats_path.read_text(encoding="utf-8-sig"), encoding="utf-8-sig")
    except OSError as exc:
        publish_note = "警告：写入输出目录失败（%s），本次只保留工作区副本。" % exc
        published = stats_published = None

    # 只有本地日报确实写出后，才记录首次发布展示并推进关注事实的成功检查基线。
    published_exposure = candidate_trial.record_publication(
        DATA / candidate_trial.EXPOSURE_FILE, day, batch_id(snap), r2_on, discover,
        now=_clock())
    appearances = _appearances_for_facts(snap, discover)
    new_watch_state = watch_tracking.update_after_publication(
        WATCH_STATE_FILE, watchlist, watch_facts, appearances, cur_date,
        batch_id(snap), now=now)
    pending_now = watch_tracking.pending_summary(new_watch_state)

    server_state = "skipped" if args.no_server else ensure_local_server()

    outputs = {
        "workspace_html": str(report), "latest_html": str(DATA / "latest.html"),
        "stats_csv": str(stats_path), "outdir_html": str(published) if published else None,
        "outdir_stats": str(stats_published) if stats_published else None,
        "outdir_ok": bool(published),
    }
    record_run_status("success", "published" if published else "workspace_only", "",
                      outputs=outputs, display_counts=display_counts, snap=snap,
                      extra={"list_revision": state_snap.get("revision", 0),
                             "r2": {"enabled": bool(r2_on),
                                    "control": (discover.get("selection") or {}).get("control"),
                                    "treatment": (discover.get("selection") or {}).get("treatment")}})

    print("=" * 68)
    print("GitHub 趋势日报 · %s" % day)
    print("=" * 68)
    print(diff_md.strip())
    print("-" * 68)
    for period in PERIODS:
        c = display_counts[period]
        print("展示账 · %s榜：原榜 %d = 已屏蔽 %d + 已关注 %d + 普通卡片 %d"
              % (PERIOD_CN[period], c["raw"], c["blocked"], c["watched"], c["remaining"]))
    if stats:
        print("进榜统计：%s ~ %s 共 %d 天记录，%d 个仓库；本次差异中首次进榜 %d 个"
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
        verified_n = sum(1 for f in watch_facts.values() if f.get("check_verified"))
        changed_n = sum(1 for f in watch_facts.values()
                        if (f.get("evidence") or {}).get("has_changes"))
        print("关注项目今日出现 %d 个：已核实 %d / 未核实 %d / 核实到变化 %d"
              % (len(watch_facts), verified_n, len(watch_facts) - verified_n, changed_n))
    if old_pending:
        print("往期遗留待复核 %d 个：%s" % (len(old_pending),
              "、".join("%s(%s)" % (p["repo"], "、".join(p["reasons"])) for p in old_pending)))
    if pending_now:
        print("当前待复核 %d 个（补写 note / changes 与当天日期后重跑 --no-fetch）：%s"
              % (len(pending_now), "、".join("%s(%s)" % (p["repo"], "、".join(p["reasons"]))
                                             for p in pending_now)))
    if r2_on:
        sel = discover.get("selection") or {}
        act = sel.get("treatment") or {}
        ctl = sel.get("control") or {}
        print("R2 补位试验：开启（仓库卡片 %d，对照 %d；不同仓库 %d，对照 %d；额外请求 0）"
              % (act.get("repo_cards", 0), ctl.get("repo_cards", 0),
                 act.get("distinct_repos", 0), ctl.get("distinct_repos", 0)))
    if published_exposure:
        print("曝光记录：已记录 %s 的最终展示集合（同日重绘不重复记录）" % day)
    if blacklist.get("repos"):
        print("屏蔽名单：%d 个（不显示卡片，只在各板块末尾折叠列出）" % len(blacklist["repos"]))
    print("最新：%s" % (DATA / "latest.html"))
    if publish_note:
        print(publish_note)
    if miss:
        print("待补注解 %d 个，补完 data/annotations.json 后执行："
              "python scripts/run_daily.py --no-fetch" % len(miss))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
