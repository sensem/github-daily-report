#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub Trending 每日任务执行器。

渲染层在 render/（上游脚本的分支，可自由修改）；这里只做编排：
  1. 调用 render/fetch_trending.py 抓取日/周/月榜（url 已在源头拼对）
  2. 算出「近N日新增」等派生数据，写进 render_context.json 交给渲染层
  3. 调用 render/build_report.py 渲染日报 HTML（缺注解自动降级为「待补」）
  4. 与上一次成功发布的抓取结果做差异对比，输出 md + 注入日报 HTML
  5. 追加黑名单折叠、关注名单动态、名单同步区块，发布到输出目录

用法:
    python run_daily.py                    # 抓取 + 渲染 + 差异（每日任务用这个）
    python run_daily.py --no-fetch         # 复用原榜，同日可补采
    python run_daily.py --check-home       # 只读检查 GITHUB_DAILY_HOME
    python run_daily.py --require-home     # 双库定时任务，漏配时拒绝运行
    python run_daily.py --offline          # 只用本批缓存，不联网，不启动服务
    python run_daily.py --only-diff        # 只打印最近一次差异，不抓取不渲染

产物:
    data/last_raw.json            最近一次成功发布的原始数据（下一次的对比基线）
    data/render_context.json        交给渲染层的输入（含 star_3d 等派生字段）
    data/snapshots/*.json         成功发布的抓取存档
    data/annotations.json         注解缓存（owner/name -> intro/tags），跨天累积
    data/diff/<日期>.md           当日差异（人读）
    data/diff/latest.html         差异 HTML 片段（注入日报用）
    data/reports/<日期>.html      当日个人版日报
    data/share/<日期>.html        仅公开三榜的分享版
    data/latest.html              最新日报（固定路径，方便打开）
"""

import argparse
import copy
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
sys.path.insert(0, str(VENDOR))
sys.path.insert(0, str(RENDER))
sys.path.insert(0, str(ROOT / "scripts"))
from build_report import validate_delivery
import publication
from discover import matches_snapshot, retry_modules
import state_store as list_state  # noqa: E402
import watch_tracking  # noqa: E402
import candidate_trial  # noqa: E402

# 每日 HTML 的对外输出目录（可用 --outdir 或环境变量 GITHUB_DAILY_OUTDIR 覆盖）
HOME = publication.runtime_home(ROOT)
DATA = HOME / "data"
INSTANCE = publication.identity(HOME)
DEFAULT_OUTDIR = publication.default_output(HOME)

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
    elif not watch_tracking.parse_time(snap["fetched_at"]) or not re.match(
            r"^\d{4}-\d\d-\d\dT", snap["fetched_at"]):
        errors.append("无效 fetched_at 日期")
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
        if pd.get("row_count", len(repos)) != len(repos):
            errors.append("%s榜原始行数与解析数量不符" % PERIOD_CN[period])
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
        # 比较时忽略 GitHub 标识大小写，展示保留原榜拼写。
        old = {k.lower(): v for k, v in prev_idx.items()}
        now = {k.lower() for k in cur_idx}
        added = [k for k in cur_idx if k.lower() not in old]
        dropped = [k for k in prev_idx if k.lower() not in now]
        moved = []
        star_jumps = []
        for k, c in cur_idx.items():
            p = old.get(k.lower())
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
    have = {k.lower(): v for k, v in have.items()}
    missing = []
    for period in snap.get("periods", {}).values():
        for r in period.get("repos", []):
            key = "%s/%s" % (r.get("owner"), r.get("name"))
            ann = have.get(key.lower()) or {}
            if not ann.get("intro"):
                missing.append(key)
    for key in (extra_keys or ()):
        if not ((have.get(key.lower()) or {}).get("intro")):
            missing.append(key)
    # 去重保序
    seen, out = set(), []
    for k in missing:
        if k.lower() not in seen:
            seen.add(k.lower())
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


def collect_discover(snap, blacklist, *, offline=False, dest=None):
    """按原榜日期和批次复用成功来源，允许联网时只补采失败或不完整的来源。

    子进程异常保留同批已有结果。没有本批缓存时明确返回失败占位。
    """
    today = _snapshot_date(snap) or datetime.now().strftime("%Y-%m-%d")
    batch = batch_id(snap)
    try:
        cached = _load(DISCOVER_FILE, {}) or {}
    except (OSError, ValueError):
        cached = {}
    matched = matches_snapshot(cached, snap)
    if matched and (offline or not retry_modules(cached)):
        return cached
    if offline:
        return _discover_failure(today, batch, "离线重绘缺少本批拓展缓存")
    dest = dest or DATA
    source = dest / "last_raw.json"
    if not source.exists():
        source = DATA / "last_raw.json"
    target = dest / (".disc-" + uuid.uuid4().hex[:16] + ".tmp")
    cmd = [
        sys.executable,
        str(ROOT / "scripts" / "discover.py"),
        "--snap", str(source),
        "--out", str(target),
        "--retry-failed" if matched else "--force",
    ]
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        if matched:
            # 只给子进程暂存副本，超时、半写或渲染失败都不会破坏原批次。
            _dump(target, cached)
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=180)
        if proc.returncode:
            raise RuntimeError("discover.py 退出码 %d" % proc.returncode)
        fresh = _load(target, {}) or {}
        if not matches_snapshot(fresh, snap):
            raise ValueError("拓展结果无效或不属于本批次")
        _dump(dest / DISCOVER_FILE.name, fresh)
    except (subprocess.SubprocessError, OSError, ValueError, RuntimeError) as exc:
        if matched:
            print("拓展补采失败，保留本批已成功来源：%s" % exc, file=sys.stderr)
            return cached
        return _discover_failure(today, batch, exc)
    finally:
        target.unlink(missing_ok=True)
    return fresh


def build_report(context_path, annotations_path, out_path):
    cmd = [
        sys.executable,
        str(RENDER / "build_report.py"),
        "--context", str(context_path),
        "--annotations", str(annotations_path),
        "--template", str(RENDER / "assets" / "report_template.html"),
        "--out", str(out_path),
        "--share", str(out_path.parent.parent / "share" / out_path.name),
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
SERVER_PORT = publication.port_for(HOME)


SERVER_LABEL = {
    "running": "已在运行",
    "started": "已自动启动",
    "port-busy": "端口被其他程序占用",
    "missing": "服务脚本缺失",
    "failed": "启动失败，可用 python scripts/local_server.py 手动起",
    "skipped": "已跳过（--no-server）",
}


def _server_ping(port=SERVER_PORT, timeout=0.8):
    import urllib.request
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:%d/ping" % port, timeout=timeout) as resp:
            hello = json.loads(resp.read().decode("utf-8"))
            return (hello.get("ok") is True and hello.get("api") == publication.API_VERSION
                    and hello.get("offline_rebuild") is True
                    and (HOME == ROOT or hello.get("split_home") is True)
                    and hello.get("instance") == INSTANCE)
    except Exception:
        return False


def _service_outdir(log):
    """持有生成锁后再选镜像。旧服务的启动参数可能已经过期，不能用作回退。"""
    success = log.get("last_success") or {}
    outputs = success.get("outputs") or {}
    if (outputs.get("latest_html") != str(DATA / "latest.html")
            or outputs.get("instance", INSTANCE) != INSTANCE):
        return None
    target = outputs.get("outdir")
    if not target and outputs.get("outdir_ok") and outputs.get("outdir_html"):
        # 兼容仅记录成功输出文件的旧版本。
        target = Path(outputs["outdir_html"]).parent
    if not target:
        return None
    try:
        root = Path(target)
        marker = root / ".github-daily-owner"
        if (root.is_absolute() and root.resolve() == root and not marker.is_symlink()
                and marker.read_text(encoding="ascii").strip() == INSTANCE):
            publication.check_destination(ROOT, HOME, root)
            return root
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    return None


def _port_open(port=SERVER_PORT, timeout=0.5):
    import socket
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        return sock.connect_ex(("127.0.0.1", port)) == 0
    finally:
        sock.close()


def ensure_local_server(port=SERVER_PORT, outdir=DEFAULT_OUTDIR):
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
                [sys.executable, str(SERVER_FILE), "--port", str(port), "--outdir", str(outdir)],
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


def _published_baseline(last, committed_at, excluded):
    """兼容升级前先写原榜、后渲染的旧版本。只接受上次成功的批次。"""
    if last and not validate_snapshot(last) and (not committed_at or batch_id(last) == committed_at):
        return last
    if not committed_at:
        return None
    # 保留旧文件，排除失败时已经写入的快照，包括同一天的多次尝试。
    confirmed = None
    cutoff = watch_tracking.parse_time(committed_at)
    for path in (DATA / "snapshots").glob("*.json"):
        candidate = _load(path)
        stamp = batch_id(candidate)
        dt = watch_tracking.parse_time(stamp)
        if dt and cutoff and dt > cutoff:
            excluded.add(stamp)
        elif stamp == committed_at and not validate_snapshot(candidate):
            confirmed = candidate
    if confirmed is None:
        print("未找到上次成功批次的存档，本次从空基线开始。", file=sys.stderr)
    return confirmed


def _history_index(excluded, current=None):
    """按日期和榜单归并成功批次，另记严格早于本批的仓库，重绘不能把自己算作历史。"""
    cutoff = watch_tracking.parse_time(batch_id(current))
    current_day = _snapshot_date(current or {})
    earlier = {}
    files = sorted((DATA / "snapshots").glob("*.json"))
    files.append(DATA / "last_raw.json")
    days, prior = {}, set()
    # 当前批次尚在发布暂存区。重复的存档、last_raw 和当前批次由下方集合去重。
    def snapshots():
        for path in files:
            yield _load(path)
        if current is not None:
            yield current

    for snap in snapshots():
        if validate_snapshot(snap) or batch_id(snap) in excluded:
            continue
        stamp = watch_tracking.parse_time(batch_id(snap))
        if cutoff and stamp > cutoff:
            continue
        day = _snapshot_date(snap)
        record = days.setdefault(day, {"stamp": stamp, "fetched_at": batch_id(snap),
                                       "boards": {p: {} for p in PERIODS}, "latest": {}})
        if stamp >= record["stamp"]:
            record.update(stamp=stamp, fetched_at=batch_id(snap))
        for period, key, repo in _iter_keys(snap):
            key = key.lower()
            if cutoff and stamp < cutoff:
                prior.add(key)
                if day == current_day and (key not in earlier or stamp >= earlier[key][0]):
                    earlier[key] = (stamp, repo.get("total_stars"))
            record["boards"][period][key] = None
            # 排名仍用原快照。历史比较只用该仓库当天最后一次观测的星数和名称，
            # 避免早批次的周榜、月榜覆盖稍后日榜的数据。
            last = record["latest"].get(key)
            if not last or stamp >= last[0]:
                record["latest"][key] = (stamp, repo)

    history = {}
    for day, record in days.items():
        periods = {p: {"repos": [record["latest"][k][1] for k in keys]}
                   for p, keys in record["boards"].items()}
        history[day] = {"fetched_at": record["fetched_at"], "periods": periods}
        if day == current_day and earlier:
            history[day]["earlier_stars"] = {key: pair[1] for key, pair in earlier.items()}
    return history, prior


def load_history(excluded=None):
    """供历史统计使用的每日去重视图，不作为排名或差异基线。"""
    if excluded is None:
        excluded = set((_load(RUN_STATUS_FILE, {}) or {}).get("excluded_batches", []))
    return _history_index(excluded)[0]


def _iter_keys(snap):
    for period in PERIODS:
        for r in ((snap.get("periods", {}).get(period) or {}).get("repos") or []):
            yield period, "%s/%s" % (r.get("owner"), r.get("name")), r


def compute_history_stats(history):
    """{repo: {daily, weekly, monthly, total, first, last, lang, url}}，按天累加。"""
    stats, names = {}, {}
    for date in sorted(history):
        for period, key, repo in _iter_keys(history[date]):
            names[key.lower()] = key
            s = stats.setdefault(key.lower(), {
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
    return {names[key]: row for key, row in stats.items()}


def write_stats_csv(stats, path, blacklist=None):
    """累计进榜统计表（utf-8-sig，Excel 直接打开不乱码）。"""
    blocked = {k.lower() for k in (blacklist or {}).get("repos", {})}
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(stats.items(), key=lambda kv: (-kv[1]["total"], -kv[1]["daily"], kv[0]))
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    w.writerow(["仓库", "日榜次数", "周榜次数", "月榜次数", "合计",
                "首见日期", "最近日期", "语言", "链接", "已屏蔽"])
    for key, s in rows:
        w.writerow([key, s["daily"], s["weekly"], s["monthly"], s["total"],
                    s["first"], s["last"], s["lang"] or "", s["url"] or "",
                    "是" if key.lower() in blocked else "否"])
    _write_text(path, buf.getvalue(), encoding="utf-8-sig")
    return len(rows)


def filter_diff(diff, blacklist):
    """黑名单项目不参与差异展示（它们本来就不该再打扰阅读）。"""
    blocked = {k.lower() for k in (blacklist or {}).get("repos", {})}
    if not blocked or not diff:
        return diff
    out = {}
    for period, d in diff.items():
        nd = dict(d)
        nd["added"] = [k for k in d.get("added") or [] if k.lower() not in blocked]
        nd["dropped"] = [k for k in d.get("dropped") or [] if k.lower() not in blocked]
        nd["moved"] = [m for m in d.get("moved") or [] if m[0].lower() not in blocked]
        nd["star_jumps"] = [s for s in d.get("star_jumps") or [] if s[0].lower() not in blocked]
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
    data = resp.json()
    if path.endswith("/commits") and isinstance(data, list):
        page = _CommitPage(data)
        page.more = "next" in resp.links
        return page
    return data


class _CommitPage(list):
    """GitHub 的 Link 分页信号，满 100 条也可能已是末页。"""


def _cursor_commits(cursor):
    return [{"sha": sha, "commit": {"message": msg}} for sha, msg in cursor["seen"].items()]


def _commit_window(repo, start, end, page_limit=5, *, cursor=None):
    """每轮最多查指定页数。按 SHA 去重，只保留前 15 条标题供页面使用。"""
    if cursor is None:
        cursor = {}
    if not cursor:
        lower, upper = watch_tracking.parse_time(start), watch_tracking.parse_time(end)
        if not lower or not upper or lower > upper:
            return [], "failed", "提交查询时间窗口无效，保留上次核实基线"
        cursor.update(since=start, until=end, next_page=1, seen={}, complete=False)
    seen = cursor["seen"]

    def result(status, error=""):
        return _cursor_commits(cursor), status, error

    if cursor["complete"]:
        return result("ok")
    for _ in range(page_limit):
        page = cursor["next_page"]
        try:
            group = _api_get("/repos/%s/commits" % repo,
                             {"since": cursor["since"], "until": cursor["until"],
                              "per_page": 100, "page": page})
            if not isinstance(group, list) or len(group) > 100:
                raise ValueError("提交列表格式异常")
            more = getattr(group, "more", len(group) == 100)
            if not group and more:
                raise ValueError("分页标记与空提交页不符")
            # 整页校验完才移动页码。中断时重新读取出错页。
            additions = {}
            for row in group:
                if not isinstance(row, dict) or not isinstance(row.get("commit"), dict):
                    raise ValueError("提交详情格式异常")
                ident = row.get("sha")
                if not isinstance(ident, str) or not ident.strip():
                    raise ValueError("提交标识格式异常")
                if ident in seen or ident in additions:
                    continue
                message = (row["commit"].get("message") or "").strip()
                title = message.splitlines()[0][:100] if message and len(seen) + len(additions) < 15 else ""
                additions[ident] = title
            seen.update(additions)
            cursor["next_page"] = page + 1
            if not more:
                cursor["complete"] = True
                return result("ok")
        except Exception as exc:
            return result("partial" if seen else "failed", str(exc)[:120])
    return result("partial", "达到本轮页数上限，下次从第 %d 页继续" % cursor["next_page"])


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
            base[k.lower()] = r["total_stars"]
    out = {}
    for _p, k, r in _iter_keys(snap):
        now = r.get("total_stars")
        if k.lower() in base and isinstance(now, int):
            out[k] = {"delta": now - base[k.lower()], "window": window, "base": base_date}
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


def _local_watch_facts(repo, ctx, today, snap):
    """本地历史能给出的事实：上次上三榜日期、间隔天数、星数变化。"""
    last_seen, stars_then = ctx["last_board_seen"], ctx["last_board_stars"]
    stars_now = None
    for _p, key, r in _iter_keys(snap):
        if key.lower() == repo.lower():
            stars_now = r.get("total_stars")
            break
    gap = None
    if last_seen:
        gap = (datetime.strptime(today, "%Y-%m-%d")
               - datetime.strptime(last_seen, "%Y-%m-%d")).days
    delta = None
    if isinstance(stars_then, int) and isinstance(stars_now, int):
        delta = stars_now - stars_then
    return {"last_seen": last_seen, "last_board_seen": last_seen,
            "gap": gap, "star_delta": delta, "stars": stars_now}


def _release_window(f, latest, pending, verified):
    """只对冻结终点以内的版本下结论。保留补查期间已看见、尚未核实的版本。"""
    observed = list(pending)
    if latest:
        observed.append(latest)
    # latest 可能已从 v2 变成 v3；按版本 ID 合并，不再请求历史列表。
    unique = {}
    for row in observed:
        key = (("id", str(row["id"])) if row.get("id") is not None
               else ("tag", row["tag"], row["published_at"]))
        unique[key] = row
    end = watch_tracking.parse_time(f.get("commits_until_at") or f.get("checked_at"))
    ordered = sorted(unique.values(), key=lambda r: watch_tracking.parse_time(r["published_at"]))
    current = [r for r in ordered if not end or watch_tracking.parse_time(r["published_at"]) <= end]
    remaining = ordered[len(current):] if verified else ordered
    if remaining:
        f["pending_releases"] = remaining
    # 历史观测不能充当本次接口的正式版，也不能把窗口以外的正文贴到旧版上。
    if latest not in current:
        f.pop("release", None)
    return current


def _watch_evidence(f, meta, release_status, latest_release, commits_status, commits,
                    baseline_at, prev_release_id, first_baseline, pending_releases=()):
    """把“拿到了什么证据”和“能下什么结论”分开。"""
    observed = None
    if release_status == "ok":
        raw = latest_release if isinstance(latest_release, dict) else {}
        observed = {"id": raw.get("id"), "tag": raw.get("tag_name"),
                    "published_at": raw.get("published_at") or raw.get("created_at")}
        if not watch_tracking.valid_releases([observed]):
            observed, release_status = None, "failed"
            f["release_error"] = "版本标识、标签或发布时间无效"
    verified = bool(meta is not None and meta.get("_ok") and commits_status == "ok"
                    and release_status in ("ok", "no_release"))
    releases = _release_window(f, observed, pending_releases, verified)
    # 若当前正式版已回滚，使用接口返回的版本。仅当新版本尚在冻结窗口外时，
    # 才沿用窗口内最后观测到的版本作为下一次去重的依据。
    latest = observed if observed in releases else (releases[-1] if observed and releases else {})
    historical = [r for r in releases if r != latest]
    rel_id, rel_tag, rel_pub = latest.get("id"), latest.get("tag"), latest.get("published_at")
    base_dt = watch_tracking.parse_time(baseline_at)
    release_in_window = bool(latest and base_dt and not first_baseline
                             and watch_tracking.parse_time(rel_pub) > base_dt)
    repeated = release_in_window and prev_release_id is not None and str(rel_id) == str(prev_release_id)
    release_new = verified and release_in_window and not repeated

    commits_count = None
    commit_titles = []
    if commits_status in ("ok", "partial") and isinstance(commits, list):
        commits_count = len(commits)
        for c in commits[:15]:
            msg = ((c.get("commit") or {}).get("message") or "").strip()
            first = msg.splitlines()[0] if msg else ""
            if first:
                commit_titles.append(first[:100])
        if commit_titles:
            f["commit_titles"] = commit_titles

    has_changes = bool(not first_baseline and (verified or commits_status == "partial")
                       and (release_new or (commits_count or 0) > 0))
    ev = {
        "schema": 1,
        "verified": verified,
        "meta_status": "ok" if meta is not None and meta.get("_ok") else "failed",
        "release_status": release_status,
        "commits_status": commits_status,
        "commits_complete": commits_status == "ok",
        "commits_in_window": commits_count,
        "release_in_window": release_in_window,
        "release_new": bool(release_new),
        "same_release_as_last_verified": repeated,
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
    if verified and historical:
        ev["historical_releases"] = historical
    _summarize_watch_evidence(ev)
    f["evidence"] = ev
    return ev


def _summarize_watch_evidence(ev):
    """新版核实和旧缓存校正共用展示口径。"""
    verified = ev["verified"]
    commits_count = ev.get("commits_in_window")
    label = watch_tracking.evidence_label(ev.get("baseline_source"))
    rel_tag = ev.get("latest_release_tag")
    if verified:
        if ev.get("first_baseline"):
            ev["summary"] = "本次首次完整核实并建立基线，不据此声称自上次以后有变化。"
        elif ev["has_changes"]:
            parts = []
            if ev["release_new"]:
                parts.append("新版本 %s" % rel_tag)
            if (commits_count or 0) > 0:
                parts.append("%d 次提交" % commits_count)
            ev["summary"] = "%s起核实到：%s。" % (label, "、".join(parts))
        elif ev["release_in_window"] and not ev["release_new"]:
            ev["summary"] = "核实窗口内仍是上次已核实的 %s，本轮未见新版本或新提交。" % (rel_tag or "")
        else:
            ev["summary"] = "%s起未核实到新版本或新提交；星数变化本身不算更新证据。" % label
    else:
        ev["summary"] = ("已取得至少 %d 次提交，尚未完整核实，不推进核实时间。" % commits_count
                         if ev["commits_status"] == "partial" and commits_count else
                         "本次更新事实未核实，不能判断有没有变化。")
    historical = ev.get("historical_releases")
    if verified and historical and watch_tracking.valid_releases(historical):
        notice = "补查期间曾见 %s" % "、".join(r["tag"] for r in historical)
        if ev["release_status"] == "no_release":
            notice += "，当前无正式版本"
        ev["summary"] += notice + "。"
    if verified and ev.get("baseline_source") == "tracking_since":
        ev["summary"] += "旧记录缺少精确的首次观测时刻，按日期统计，首日更新可能早于关注。"


def _restore_withdrawn_release(fact):
    """旧缓存明确记录接口无正式版时，保留历史观测，清除错误的当前版本。"""
    ev = fact["evidence"]
    if (ev.get("release_status") != "no_release" or not watch_tracking.is_verified(fact)
            or not (ev.get("latest_release_tag") or fact.get("release") or ev.get("release_new"))):
        return
    row = {k: ev.get("latest_release_" + k) for k in ("id", "tag", "published_at")}
    if watch_tracking.valid_releases([row]):
        ev["historical_releases"] = [row]
    fact.pop("release", None)
    ev.update(latest_release_id=None, latest_release_tag=None, latest_release_published_at=None,
              release_new=False, release_in_window=False, same_release_as_last_verified=False,
              has_changes=bool(fact["commits"] and not fact.get("first_baseline")))
    _summarize_watch_evidence(ev)


def _watch_cache(path):
    try:
        doc = _load(path, {})
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict) or doc.get("schema") != 3 or not isinstance(doc.get("repos"), dict):
        return {}
    batch, day = doc.get("batch_id"), doc.get("date")
    if (not isinstance(batch, str) or not batch or batch[:10] != day
            or doc.get("snap_fetched_at", batch) != batch):
        return {}
    doc["repos"] = {k: v for k, v in doc["repos"].items()
                    if watch_tracking.valid_fact(v, k, day, batch)}
    for fact in doc["repos"].values():
        _restore_withdrawn_release(fact)
    return doc


def collect_watch_facts(watchlist, snap, history, today, extra_keys=None, *,
                        offline=False, output=None, prior_state=None):
    """只为「今天出现过」的关注项目取事实，并按证据质量标注是否核实。

    同一天同一批次的补注重渲染复用缓存。版本、提交任一关键来源失败都标为
    未核实；只有本次核实成功且日报真正写出后，状态任务才推进基线时间。
    """
    repos = list((watchlist or {}).get("repos", {}))
    if not repos:
        return {}
    batch = batch_id(snap)
    today_keys = {k.casefold() for _p, k, _r in _iter_keys(snap)}
    today_keys.update(k.casefold() for k in (extra_keys or ()))
    output = output or WATCH_FACTS_FILE
    cache_doc = _watch_cache(output if output.exists() else WATCH_FACTS_FILE)
    cache = cache_doc.get("repos", {}) if (cache_doc.get("schema") == 3
          and cache_doc.get("date") == today and cache_doc.get("batch_id") == batch) else {}
    state = prior_state if prior_state is not None else watch_tracking.load_state(WATCH_STATE_FILE)
    watch_tracking.retain_incomplete_windows(state, cache_doc)
    exposure = candidate_trial.load_exposure_history(DATA / "exposure_history.json")
    facts = {}
    for repo in repos:
        if repo.casefold() not in today_keys:
            continue
        record = state.get("repos", {}).get(repo, {})
        entry = (watchlist.get("repos") or {}).get(repo) or {}
        ctx = watch_tracking.prior_context(repo, entry, history, exposure, state, today, batch=batch)
        local = _local_watch_facts(repo, ctx, today, snap)
        cached = cache.get(repo)
        if cached and not watch_tracking.matches_published_state(cached, record):
            cached = None
        if cached:
            legacy_limit = watch_tracking.legacy_full_page(cached)
            if legacy_limit and offline:
                cached.update(check_verified=False, check_status="unverified")
                cached.setdefault("evidence", {}).update(
                    verified=False, commits_complete=False, commits_status="partial",
                    summary="旧缓存包含至少 100 次提交，待联网补全。")
            if offline or watch_tracking.is_verified(cached):
                # 旧缓存可能把日内日期和跨日星数混用，重绘时只更新本地事实。
                if local["stars"] is None:
                    local["stars"] = cached.get("stars")
                cached.update(local)
                facts[repo] = cached
                continue
        if (cached and cached.get("baseline_at")
                and ctx["baseline_source"] not in ("first_observation", "tracking_since")):
            # 同批失败重试保留原窗口，不能把上一次未核实的展示当作成功基线。
            for field in ("last_appeared", "last_success_check_at",
                          "last_success_check_date", "baseline_at", "baseline_date",
                          "baseline_source", "first_baseline"):
                if field in cached:
                    ctx[field] = cached[field]
        # 已发布的跟踪状态优先，缺席一批或事实缓存损坏都不应丢掉进度。
        progress = record.get("commit_cursor")
        if not progress:
            progress = (cached or {}).get("commit_cursor")
        cursor = copy.deepcopy(progress) if watch_tracking.valid_cursor(progress) else {}
        if cursor:
            ctx.update(baseline_at=cursor["since"],
                       baseline_date=cursor.get("baseline_date", cursor["since"][:10]),
                       baseline_source=cursor.get("source", ctx["baseline_source"]),
                       first_baseline=cursor.get("first_baseline", ctx["first_baseline"]))
        f = {"schema": 3, "date": today, "batch_id": batch, "repo": repo,
             "checked_at": watch_tracking.utc_now_iso()}
        f.update(local)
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
            if offline:
                raise RuntimeError("离线重绘缺少本批缓存")
            raw_meta = _api_get("/repos/" + repo)
            if not isinstance(raw_meta, dict) or not raw_meta:
                raise ValueError("未取得仓库元数据")
            raw_meta["_ok"] = True
            f["pushed_at"] = raw_meta.get("pushed_at")
            if f["stars"] is None:
                f["stars"] = raw_meta.get("stargazers_count")
            f["open_issues"] = raw_meta.get("open_issues_count")
            f["archived"] = bool(raw_meta.get("archived"))
            f["description"] = (raw_meta.get("description") or "").strip()[:240]
            meta = raw_meta
        except Exception as exc:  # noqa: BLE001
            f["api_error"] = str(exc)[:120]
        if meta is not None:
            try:
                latest_release = _api_get("/repos/%s/releases/latest" % repo)
                if latest_release is None:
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
            commits, commits_status, problem = _commit_window(
                repo, ctx["baseline_at"], f["checked_at"], cursor=cursor)
            if cursor:
                cursor.update(source=ctx["baseline_source"], first_baseline=ctx["first_baseline"],
                              baseline_date=ctx["baseline_date"])
                cursor.setdefault("window_date", today)
            if problem:
                f["commits_error"] = problem
        elif cursor and (cursor["seen"] or cursor["complete"]):
            # 离线或仓库接口暂不可用时，保留上次发布已取得的下限和续查位置。
            commits = _cursor_commits(cursor)
            commits_status = "ok" if cursor["complete"] else "partial"
        if commits_status in ("ok", "partial"):
            f["commits"] = len(commits)
        if cursor:
            f["commits_until_at"] = cursor["until"]
            f["commits_until_date"] = cursor.get("window_date", today)
        pending = record.get("pending_releases") or (cached or {}).get("pending_releases", [])
        ev = _watch_evidence(f, meta, release_status, latest_release,
                             commits_status, commits, ctx["baseline_at"],
                             ctx["last_release_id"], ctx["first_baseline"], pending)
        if cursor and not ev["verified"]:
            f["commit_cursor"] = cursor
        f["check_verified"] = ev["verified"]
        f["check_status"] = "verified" if ev["verified"] else "unverified"
        facts[repo] = f
    _dump(output, {"schema": 3, "date": today, "batch_id": batch,
                   "snap_fetched_at": batch, "repos": facts})
    return facts


RUN_STATUS_FILE = DATA / "run_status.json"


def _clock():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def record_run_status(result, stage, message="", errors=None, snap=None,
                      outputs=None, display_counts=None, extra=None, output=None):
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
    _dump(output or path, doc)
    return doc


def _read_sync_arg(value):
    if value == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(value).read_text(encoding="utf-8-sig")
    return json.loads(raw)


def _display_counts(snap, blacklist, watchlist):
    """账要能对上：原始榜数 = 屏蔽 + 关注 + 实际要展示的普通卡片。"""
    blocked = {k.lower() for k in (blacklist or {}).get("repos", {})}
    watched = {k.lower() for k in (watchlist or {}).get("repos", {})}
    out = {}
    for period in PERIODS:
        repos = ((snap.get("periods", {}).get(period) or {}).get("repos") or [])
        keys = {(r["owner"] + "/" + r["name"]).lower() for r in repos}
        n_blocked = len(keys & blocked)
        n_watched = len(keys & watched)
        out[period] = {"raw": len(repos), "blocked": n_blocked,
                       "watched": n_watched,
                       "remaining": len(repos) - n_blocked - n_watched}
    return out


def _appearances_for_facts(snap, discover, watchlist=None):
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
    # 榜单和候选可能采用不同大小写，跟踪文件始终使用本地关注名单的名称。
    names = {k.lower(): k for k in (watchlist or {}).get("repos", {})}
    merged = {}
    for key, sources in out.items():
        labels_for_repo = merged.setdefault(names.get(key.lower(), key), [])
        for source in sources:
            if source not in labels_for_repo:
                labels_for_repo.append(source)
    return merged


def main():
    _stdout_utf8()
    ap = argparse.ArgumentParser(description="GitHub Trending 每日任务")
    ap.add_argument("--no-fetch", action="store_true", help="复用上次三榜重绘，同日允许联网补核，完全离线请用 --offline")
    ap.add_argument("--offline", action="store_true", help="仅使用同批缓存重绘，不联网也不拉起服务")
    ap.add_argument("--only-diff", action="store_true", help="只打印最近一次差异")
    ap.add_argument("--outdir", default=str(DEFAULT_OUTDIR),
                    help="每日 HTML 与统计 CSV 的对外输出目录")
    ap.add_argument("--block", metavar="OWNER/NAME", help="加入屏蔽名单并立即重渲染")
    ap.add_argument("--unblock", metavar="OWNER/NAME", help="移出屏蔽名单并立即重渲染")
    ap.add_argument("--list-blocked", action="store_true", help="打印当前屏蔽名单")
    ap.add_argument("--watch", metavar="OWNER/NAME", help="加入关注名单并立即重渲染")
    ap.add_argument("--unwatch", metavar="OWNER/NAME", help="移出关注名单并立即重渲染")
    ap.add_argument("--list-watched", action="store_true", help="打印关注名单")
    ap.add_argument("--update-watch", metavar="OWNER/NAME", help="在名单锁内更新已有关注的备注和说明")
    ap.add_argument("--note", help="关注建议，空字符串表示清空")
    ap.add_argument("--note-date", metavar="YYYY-MM-DD", help="建议对应的日报日期")
    ap.add_argument("--changes", help="更新说明，空字符串表示清空")
    ap.add_argument("--changes-date", metavar="YYYY-MM-DD", help="更新说明对应的日报日期")
    ap.add_argument("--undo-last", action="store_true", help="撤销最近一次已生效的名单操作")
    ap.add_argument("--list-conflicts", action="store_true", help="列出旧名单冲突，不自动清理")
    ap.add_argument("--resolve-conflict", nargs=2, metavar=("OWNER/NAME", "CHOICE"),
                    help="逐项裁决旧冲突：CHOICE 为 watch / block / normal")
    ap.add_argument("--sync-export", metavar="FILE", help="导出完整名单（不含备注），- 表示标准输出")
    ap.add_argument("--sync-base", metavar="FILE", help="配合 --sync-export，使用双方已确认的基线导出差量")
    ap.add_argument("--sync-preview", metavar="FILE",
                    help="预览跨设备同步包（只读，不写入）；- 表示标准输入")
    ap.add_argument("--sync-apply", metavar="FILE",
                    help="应用同步包中三方合并安全的项，冲突不覆盖")
    ap.add_argument("--r2-refill", choices=("on", "off", "status"), default=None,
                    help="R2 拓展候选补位试验开关（默认关闭）；status 查看当前值")
    ap.add_argument("--r2-report", action="store_true", help="查看最近 10 个发布日的 R2 本地计数")
    ap.add_argument("--no-server", action="store_true",
                    help="不检查/不自动启动本地按钮服务")
    ap.add_argument("--require-home", action="store_true", help="定时任务保护，必须指定 GITHUB_DAILY_HOME")
    ap.add_argument("--check-home", action="store_true", help="只读检查独立数据目录、当前名单和输出位置")
    args = ap.parse_args()
    if (args.require_home or args.check_home) and HOME == ROOT:
        ap.error("请先设置 GITHUB_DAILY_HOME，任务没有执行")
    try:
        publication.check_destination(ROOT, HOME, args.outdir)
        if args.sync_export and args.sync_export != "-":
            publication.check_destination(ROOT, HOME, args.sync_export)
        if args.check_home:
            if any(value != ap.get_default(key) for key, value in vars(args).items()
                   if key not in ("check_home", "require_home", "outdir")):
                ap.error("--check-home 请单独运行")
            if any(DATA.glob(".daily-publish-*.tmp/pending.json")):
                raise ValueError("有未完成的发布，请先核对恢复记录")
            snap, _, _ = list_state.inspect_lists(DATA)
            print(json.dumps({"data": str(DATA), "instance": INSTANCE, "revision": snap["revision"],
                              "outdir": str(Path(args.outdir).expanduser().resolve()), "port": SERVER_PORT},
                             ensure_ascii=False))
            return 0
    except (OSError, ValueError, list_state.StateError) as exc:
        ap.error(str(exc))

    fields = ("note", "note_date", "changes", "changes_date")
    args.watch_updates = {k: getattr(args, k) for k in fields if getattr(args, k) is not None}
    if bool(args.update_watch) != bool(args.watch_updates):
        ap.error("请同时指定 --update-watch 和至少一项备注、更新说明或对应日期")
    if args.update_watch and any((args.watch, args.unwatch, args.block, args.unblock, args.undo_last,
                                  args.sync_export, args.sync_apply is not None, args.sync_preview is not None,
                                  args.resolve_conflict, args.r2_refill)):
        ap.error("请单独运行 --update-watch，避免混合修改名单")
    if args.sync_base and not args.sync_export:
        ap.error("--sync-base 需要配合 --sync-export")
    args.list_actions = [(repo.strip(), action) for action in ("block", "unblock", "watch", "unwatch")
                         if (repo := getattr(args, action)) is not None]
    commands = (bool(args.list_actions), args.undo_last, bool(args.resolve_conflict),
                args.sync_apply is not None, args.sync_preview is not None, args.sync_export is not None)
    if sum(commands) > 1 or (args.sync_preview is not None and args.r2_refill in ("on", "off")):
        print("请分开执行名单修改、撤销、冲突裁决和同步命令。同步预览仅支持只读操作。", file=sys.stderr)
        return 2
    if args.offline:
        args.no_fetch = args.no_server = True
    try:
        if args.sync_preview is not None:
            # 预览不建立目录、不回放未完成的事务。名单日志由只读接口检查。
            if any(DATA.glob(".daily-publish-*.tmp/pending.json")):
                print("日报尚未完成恢复，请先重绘再预览。", file=sys.stderr)
                return 2
            return _run_commands(args)
        with list_state.file_lock(DATA, ".generation.lock", timeout=150):
            with list_state.data_lock(DATA):
                interrupted = publication.recover(DATA)
            if interrupted:
                record_run_status("failed", "interrupted", "检测到未完成的发布，已恢复上次成功批次")
            return _run_commands(args)
    except (OSError, ValueError, list_state.StateError) as exc:
        print("生成无法继续：%s" % exc, file=sys.stderr)
        return 4


def _run_commands(args):
    if args.sync_export:
        try:
            base = _read_sync_arg(args.sync_base) if args.sync_base else None
            packet = list_state.export_sync(DATA, base)
            if args.sync_export == "-":
                print(json.dumps(packet, ensure_ascii=False, indent=2))
            else:
                target = Path(args.sync_export).expanduser()
                if target.exists():
                    raise ValueError("导出目标已存在，请使用新文件名")
                _dump(target, packet)
            return 0
        except (list_state.StateError, OSError, ValueError) as exc:
            print("导出失败：%s" % exc, file=sys.stderr)
            return 2

    only_diff = args.only_diff
    list_requested = bool(args.list_blocked or args.list_watched or args.list_conflicts)
    mutations_requested = bool(args.list_actions or args.update_watch
                               or args.undo_last or args.resolve_conflict
                               or args.sync_apply is not None
                               or args.r2_refill in ("on", "off"))
    info_only = bool((args.r2_report or args.r2_refill == "status") and not mutations_requested
                     and not args.no_fetch and not list_requested)

    # ---- 名单操作：CLI、页面和同步包共用 state_store 的唯一状态机 ----
    try:
        if args.sync_preview is not None:
            state_snap, blacklist, watchlist = list_state.inspect_lists(DATA)
        else:
            with list_state.locked_view(DATA) as view:
                state_snap, blacklist, watchlist = view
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
        print("R2 本地计数（最近 %d 个有效日，每日最后一次八源完整展示，%s ~ %s）："
              % (summary["days"], summary.get("from") or "—", summary.get("to") or "—"))
        for mode, label in (("control", "旧版对照"), ("treatment", "补位试验")):
            item = summary[mode]
            print("  %s：不同仓库 %d，仓库卡片 %d，近 5 日重复卡片 %d，三个试验栏目的采集请求 %d"
                  % (label, item["distinct_repos_in_period"], item["repo_cards"],
                     item["recent_repeat_cards"], item["requests"]))
        print("  额外请求：%d" % summary["extra_requests"])

    changed = False
    exit_code = 0
    try:
        if args.update_watch:
            res = list_state.update_watch_notes(DATA, args.update_watch, args.watch_updates)
            print(res["message"])
            changed = bool(res["applied"])
        if len(args.list_actions) > 1:
            # 按实际执行顺序预检整组，避免后项非法时前项已经落盘。
            states = {k.lower(): v for k, v in state_snap["states"].items()}
            for repo, action in args.list_actions:
                key = list_state.repo_key(repo)
                current = states.get(key, "normal")
                remove = action.startswith("un")
                if current == "conflict" or (remove and current not in ("normal", action[2:])):
                    raise list_state.StateError("wrong_state", "%s 当前为 %s，不能执行 --%s，整组未写入"
                                                % (repo, current, action))
                states[key] = "normal" if remove else action
        for repo, action in args.list_actions:
            res = list_state.transition(DATA, repo, action, source="cli")
            print(res["message"])
            changed = changed or bool(res.get("applied"))
        if args.resolve_conflict:
            repo, choice = args.resolve_conflict[0].strip(), args.resolve_conflict[1].strip().lower()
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
            if not only_diff:
                return 0
        if args.sync_apply is not None:
            package = _read_sync_arg(args.sync_apply)
            applied_doc = list_state.apply_sync(DATA, package)
            applied_items = [item for item in applied_doc["applied"] if item.get("applied")]
            if applied_items:
                for item in applied_items:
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
    if mutations_requested and not changed and not (args.no_fetch or only_diff):
        return exit_code
    if info_only or (list_requested and not (changed or only_diff or args.r2_refill in ("on", "off")
                                              or args.undo_last or args.resolve_conflict)):
        return exit_code
    if only_diff:
        p = DATA / "diff" / "latest.md"
        print(p.read_text(encoding="utf-8") if p.exists() else "还没有差异记录，先跑一次 run_daily.py")
        return exit_code

    if changed:
        if not (DATA / "last_raw.json").exists():
            print("名单改动已保存，尚无日报快照，未发起抓取。")
            return exit_code
        args.no_fetch = True

    if state_snap["conflicts"]:
        print("旧名单冲突，请用 --list-conflicts 核对，再逐项执行 --resolve-conflict。")

    last_path = DATA / "last_raw.json"
    state_path = DATA / "diff" / "latest.json"
    log = _load(RUN_STATUS_FILE, {}) or {}
    if args.offline and os.environ.get("GITHUB_DAILY_SERVICE_REDRAW") == INSTANCE:
        args.outdir = _service_outdir(log)
    committed_at = (log.get("last_success") or {}).get("data_at")
    excluded = set(log.get("excluded_batches", []))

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
        if cur_at != batch_id(snap) or (committed_at and cur_at != committed_at):
            msg = "快照、差异与上次成功批次不一致，已拒绝重绘"
            record_run_status("rejected", "reuse", msg, snap=snap)
            print(msg, file=sys.stderr)
            return 3
        raw_diff = state.get("diff") or {}
    else:
        prev = _published_baseline(_load(last_path), committed_at, excluded)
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
        excluded.discard(cur_at)
        raw_diff = compute_diff(prev, snap)

    # 抓取和发布共用一个生成锁。名单锁仅用于读取一致视图与最终提交。
    for _ in range(3):
        with publication.batch(DATA) as tx:
            try:
                with list_state.locked_view(DATA) as view:
                    muted = list_state.read_muted(DATA / "muted_links.json")
                result = _publish(tx, args, snap, prev_at, raw_diff, view, muted, exit_code, excluded)
                if result is not None:
                    return result
            except Exception as exc:
                if tx.stage == "committed":
                    print("本地日报已发布，后续步骤异常：%s" % exc, file=sys.stderr)
                    return 4
                print("日报生成失败（%s）：%s" % (tx.stage, exc), file=sys.stderr)
                record_run_status("failed", tx.stage, str(exc)[:400], snap=snap)
                return 4
    msg = "名单持续变动，已放弃旧版渲染，保留上一份有效日报"
    record_run_status("failed", "revision", msg, snap=snap)
    print(msg, file=sys.stderr)
    return 4


def _publish(tx, args, raw, prev_at, raw_diff, view, muted, exit_code, excluded):
    state_snap, blacklist, watchlist = view
    conflicts = state_snap["conflicts"]
    snap = copy.deepcopy(raw)
    cur_at = batch_id(snap)
    now = datetime.now().astimezone()
    day = _snapshot_date(snap)
    offline = args.offline or (args.no_fetch and day != now.date().isoformat())
    r2_on = candidate_trial.r2_enabled(DATA)
    dest = tx.new
    if not args.no_fetch:
        _dump(dest / "last_raw.json", raw)
        stamp = datetime.fromisoformat(cur_at.replace("Z", "+00:00")).strftime("%Y%m%d-%H%M%S")
        name = stamp + ".json"
        if (DATA / "snapshots" / name).exists():
            name = stamp + "-" + uuid.uuid4().hex[:8] + ".json"
        _dump(dest / "snapshots" / name, raw)

    # 黑名单项目不参与差异展示；有效但全被名单过滤是正常结果，不是抓取失败。
    diff_filtered = filter_diff(raw_diff, blacklist)

    history, prior_keys = _history_index(excluded, raw)
    stats = compute_history_stats(history)
    added_all = set()
    added_by_period = {}
    if prev_at:
        for period in PERIODS:
            added_by_period[period] = set((diff_filtered.get(period) or {}).get("added") or [])
            added_all |= added_by_period[period]
    first_time = {k for k in added_all if k.lower() not in prior_keys}

    display_counts = _display_counts(snap, blacklist, watchlist)

    # 拓展发现：失败只降级本区，不把旧缓存内容冒充本批次。
    tx.stage = "discover"
    discover_raw = collect_discover(snap, blacklist, offline=offline, dest=dest)
    muted_links = muted.get("links") or []
    exposure_doc = candidate_trial.load_exposure_history(DATA / candidate_trial.EXPOSURE_FILE)
    discover, r2_meta = candidate_trial.select_discover(
        discover_raw, snap, blacklist, watchlist, muted_links, exposure_doc, r2_on, day)
    discover_keys = {it.get("key")
                     for m in (discover.get("modules") or {}).values()
                     for it in (m.get("items") or []) if it.get("key")}
    discover_keys |= set((discover.get("watch_sources") or {}).keys())

    prior_state = watch_tracking.load_state(WATCH_STATE_FILE)
    old_pending = watch_tracking.pending_summary(prior_state)
    tx.stage = "watch"
    watch_facts = collect_watch_facts(watchlist, snap, history, day, discover_keys,
                                      offline=offline, output=dest / WATCH_FACTS_FILE.name,
                                      prior_state=prior_state)
    if not (dest / WATCH_FACTS_FILE.name).exists():
        _dump(dest / WATCH_FACTS_FILE.name, {"schema": 3, "batch_id": cur_at, "date": day,
                                            "snap_fetched_at": cur_at, "repos": {}})
    annotations = _load(DATA / "annotations.json", {"summary": {}, "repos": {}})
    miss = missing_annotations(snap, annotations, discover_keys)
    diff_md = diff_text(prev_at, cur_at, diff_filtered, miss, first_time)
    fragment = diff_html(prev_at, cur_at, diff_filtered, miss, first_time)

    (dest / "diff").mkdir(parents=True, exist_ok=True)
    _write_text(dest / "diff" / "latest.md", diff_md)
    _write_text(dest / "diff" / "latest.html", fragment)
    _write_text(dest / "diff" / ("%s.md" % day), diff_md)
    _dump(dest / "diff" / "latest.json", {"prev_at": prev_at, "cur_at": cur_at, "diff": raw_diff,
                       "missing": miss, "first_time": sorted(first_time)})

    recent = recent_star_delta(history, snap, day)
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

    appearances = _appearances_for_facts(snap, discover, watchlist)
    context = {
        "date": day,
        "appearances": appearances,
        "batch_id": cur_at,
        "snap": snap,
        "added": {p: sorted(v) for p, v in added_by_period.items()},
        "first_time": sorted(first_time),
        "stats": stats,
        "blacklist": sorted((blacklist or {}).get("repos", {})),
        "watchlist": watchlist or {},
        "watch_facts": watch_facts or {},
        "watch_state": prior_state,
        "diff_html": fragment,
        "discover": discover,
        "community_notes": (_load(DATA / "community_notes.json", {}) or {}).get("items", {}),
        "muted_links": muted_links,
        "display_counts": display_counts,
        "list_revision": state_snap.get("revision", 0),
        "list_history_id": state_snap.get("history_id"),
        "list_states": state_snap.get("states", {}),
        "list_conflicts": conflicts,
        "server_port": SERVER_PORT, "instance": INSTANCE,
        "r2": discover.get("selection") or {"r2_enabled": bool(r2_on), "r2_ok": False},
    }
    tx.stage = "render"
    context_path = dest / "render_context.json"
    _dump(context_path, context)
    ann_path = DATA / "annotations.json"
    if not ann_path.exists():
        ann_path = tx.work / "annotations.json"
        _dump(ann_path, annotations)
    report = DATA / "reports" / (day + ".html")
    staged_report = dest / "reports" / report.name
    build_report(context_path, ann_path, staged_report)
    tx.stage = "validation"
    validate_delivery(context, staged_report)
    shutil.copyfile(staged_report, dest / "latest.html")
    tx.stage = "stats"
    stats_path = DATA / "stats.csv"
    write_stats_csv(stats, dest / "stats.csv", blacklist)

    # 关注核实、曝光历史和成功状态也在临时目录计算，避免任一失败提前推进。
    tx.stage = "history"
    for name in (candidate_trial.EXPOSURE_FILE, candidate_trial.LATEST_VALID_FILE):
        publication.copy_existing(DATA / name, dest / name)
    published_exposure = candidate_trial.record_publication(
        dest / candidate_trial.EXPOSURE_FILE, day, cur_at, r2_on, discover, now=_clock())
    new_watch_state = watch_tracking.update_after_publication(
        dest / WATCH_STATE_FILE.name, watchlist, watch_facts, appearances, day,
        cur_at, now=now, prior_state=prior_state)
    pending_now = watch_tracking.pending_summary(new_watch_state)
    outdir = Path(args.outdir).expanduser().resolve() if args.outdir is not None else None
    outputs = {
        "instance": INSTANCE, "outdir": str(outdir) if outdir is not None else None,
        "workspace_html": str(report), "latest_html": str(DATA / "latest.html"),
        "share_html": str(DATA / "share" / report.name),
        "stats_csv": str(stats_path), "outdir_html": None, "outdir_stats": None,
        "outdir_ok": False,
    }
    status = record_run_status(
        "success", "workspace_only", outputs=outputs, display_counts=display_counts,
        snap=snap, output=dest / RUN_STATUS_FILE, extra={
            "list_revision": state_snap["revision"],
            "r2": {"enabled": bool(r2_on), "control": context["r2"].get("control"),
                   "treatment": context["r2"].get("treatment")}})
    if excluded or "excluded_batches" in status:
        status["excluded_batches"] = sorted(excluded)
        _dump(dest / RUN_STATUS_FILE, status)
    tx.stage = "commit"
    with list_state.locked_view(DATA) as current:
        if current != view or (list_state.read_muted(DATA / "muted_links.json")) != muted:
            return None  # 状态已变化，丢弃本轮所有临时文件，同一原榜重新渲染。
        tx.commit()
    tx.stage = "committed"

    if not (DATA / "annotations.json").exists():
        try:
            with (DATA / "annotations.json").open("x", encoding="utf-8") as f:
                json.dump(annotations, f, ensure_ascii=False, indent=2)
        except FileExistsError:
            pass

    published = stats_published = None
    publish_note = ""
    try:
        if outdir is None:
            raise OSError("不能确认当前输出目录的归属，请用 --outdir 重新指定")
        publication.publish_copy(outdir, INSTANCE, day, DATA)
    except (OSError, ValueError, list_state.StateError) as exc:
        publish_note = "警告：外部输出失败（%s），本次只保留工作区副本。" % exc
    else:
        published = outdir / report.name
        stats_published = outdir / "进榜统计.csv"
        status["last_attempt"]["stage"] = status["last_success"]["stage"] = "published"
        status["last_success"]["outputs"].update(
            outdir_ok=True, outdir_html=str(published), outdir_stats=str(stats_published),
            outdir_share=str(outdir / (day + ".share.html")))
        _dump(DATA / RUN_STATUS_FILE, status)
    server_state = "skipped" if args.no_server else ensure_local_server(outdir=outdir)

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
        print("个人日报（输出目录）：%s" % published)
    print("日报（工作区）：%s" % report)
    print("分享版（仅公开三榜）：%s" % (outputs.get("outdir_share") or outputs["share_html"]))
    if server_state in ("started", "running"):
        print("本机交互版：http://127.0.0.1:%d/report/%s" % (SERVER_PORT, INSTANCE))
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
        print("曝光记录：已保留 %s 首次发布的展示集合" % day)
    if not context["r2"].get("r2_ok"):
        print("拓展来源未全部成功，本次展示不计入有效试验样本。")
    if blacklist.get("repos"):
        print("屏蔽名单：%d 个（不显示卡片，只在各板块末尾折叠列出）" % len(blacklist["repos"]))
    print("最新：%s" % (DATA / "latest.html"))
    if publish_note:
        print(publish_note)
    if miss:
        print("待补注解 %d 个，补完 %s 后在同一环境用 --offline 重绘" % (len(miss), DATA / "annotations.json"))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
