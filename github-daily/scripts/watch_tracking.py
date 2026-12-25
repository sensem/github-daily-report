#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R3：关注动态的时间基线与“有证据的变化”。

三个时间不是一回事：
  last_board_seen       上次进入日/周/月榜
  last_appeared         上次在任一正式展示模块出现（含拓展）
  last_success_check   上次完整核实了仓库元数据、Release 与提交

只有本次核实成功，run_daily 才会在日报成功写出后推进 last_success_check。
缺少证据时渲染层必须说“未核实”，不能把旧 changes 或安装步骤当成本期更新。
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path

import state_store

WATCH_STATE_FILE = "watch_state.json"
SCHEMA = 1


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return copy.deepcopy(default)


def load_state(path):
    doc = _load_json(Path(path), {"schema": SCHEMA, "repos": {}, "pending_review": {}})
    if not isinstance(doc, dict) or not isinstance(doc.get("repos"), dict):
        doc = {"schema": SCHEMA, "repos": {}, "pending_review": {}}
    doc.setdefault("pending_review", {})
    if not isinstance(doc["pending_review"], dict):
        doc["pending_review"] = {}
    doc["schema"] = SCHEMA
    return doc


def utc_now_iso(now=None):
    value = now or datetime.now(timezone.utc)
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def date_to_utc_midnight(day):
    return "%sT00:00:00Z" % day


def parse_time(value):
    """把 ISO 时间解析成 UTC datetime；只有日期时补当天 UTC 零点。"""
    if not value:
        return None
    s = str(value).strip()
    try:
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _history_last_board(repo, history, today):
    last = None
    for d in sorted((history or {})):
        if d >= today:
            continue
        for period in ("daily", "weekly", "monthly"):
            repos = ((history[d] or {}).get("periods", {}).get(period) or {}).get("repos") or []
            if any("%s/%s" % (r.get("owner"), r.get("name")) == repo for r in repos):
                last = d
                break
    return last


def _history_last_extension(repo, history, today):
    last = None
    for p in (history or {}).get("publications", []):
        if not isinstance(p, dict) or not p.get("date") or p.get("date") >= today:
            continue
        for keys in (p.get("modules") or {}).values():
            if repo in (keys or []):
                last = max(last or "", p["date"])
                break
    return last or None


def prior_context(repo, watch_entry, history, exposure_history, state, today):
    """在更新本次状态前，算清楚“上次”是哪一次。"""
    rec = copy.deepcopy((state or {}).get("repos", {}).get(repo) or {})
    history_board = _history_last_board(repo, history, today)
    history_ext = _history_last_extension(repo, exposure_history, today)
    board_seen = rec.get("last_board_seen") or history_board
    appeared_candidates = [x for x in
                           (rec.get("last_appeared"), history_ext, history_board) if x]
    appeared_known = bool(appeared_candidates)
    appeared = max(appeared_candidates) if appeared_candidates else None
    prev_at = rec.get("last_success_check_at")
    since = (watch_entry or {}).get("since") or ""
    source = None
    baseline_date = None
    baseline_at = None
    if prev_at:
        baseline_at = prev_at
        baseline_date = str(prev_at)[:10]
        source = "last_success_check"
    elif rec.get("tracking_since"):
        baseline_date = rec.get("tracking_since")
        baseline_at = date_to_utc_midnight(baseline_date)
        source = "tracking_since"
    elif appeared_known and not rec:
        # 从旧版本升级或第一次见到仅拓展出现过的项目：用已知的上次展示日期。
        baseline_date = appeared
        baseline_at = date_to_utc_midnight(appeared)
        source = "prior_appearance"
    elif since and since < today:
        baseline_date = since
        baseline_at = date_to_utc_midnight(since) if len(since) == 10 else utc_now_iso(since)
        source = "watch_since"
    elif rec and appeared:
        baseline_date = appeared
        baseline_at = date_to_utc_midnight(appeared)
        source = "prior_appearance"
    else:
        baseline_date = today
        baseline_at = date_to_utc_midnight(today)
        source = "first_baseline"
    return {
        "last_board_seen": board_seen,
        "last_appeared": appeared,
        "last_appeared_known": appeared_known,
        "last_success_check_at": prev_at,
        "last_success_check_date": rec.get("last_success_check_date"),
        "tracking_since": rec.get("tracking_since"),
        "last_release_id": rec.get("last_release_id"),
        "last_release_tag": rec.get("last_release_tag"),
        "last_release_published_at": rec.get("last_release_published_at"),
        "baseline_at": baseline_at,
        "baseline_date": baseline_date,
        "baseline_source": source,
        "first_baseline": source == "first_baseline",
    }


def evidence_label(source):
    return {
        "last_success_check": "自上次成功核实",
        "tracking_since": "自开始跟踪",
        "prior_appearance": "自上次出现",
        "watch_since": "自加入关注",
        "first_baseline": "自首次基线",
    }.get(source or "", "比较起点未知")


def board_labels(appearances, repo):
    return [m for m in (appearances or {}).get(repo, [])
            if m in ("日榜", "周榜", "月榜")]


def update_after_publication(path, watchlist, facts, appearances, today, batch,
                             now=None, require_changes_date=None):
    """只在本地日报成功写出后调用。推进事实，同时维护下一轮的待复核清单。"""
    state = load_state(path)
    repos = state.setdefault("repos", {})
    pending = state.setdefault("pending_review", {})
    watched_cfg = (watchlist or {}).get("repos", {})
    watched = set(watched_cfg)
    # 取消关注即停止记忆，避免很久以后重新关注时拿旧基线来比较。
    for repo in list(repos):
        if repo not in watched:
            repos.pop(repo, None)
    for repo in list(pending):
        if repo not in watched:
            pending.pop(repo, None)

    for repo, fact in (facts or {}).items():
        if repo not in watched:
            continue
        rec = repos.setdefault(repo, {})
        f = fact or {}
        rec["last_appeared"] = today
        rec["last_appeared_batch"] = batch
        rec["last_appeared_modules"] = list((appearances or {}).get(repo) or [])
        if board_labels(appearances, repo):
            rec["last_board_seen"] = today
        if not rec.get("tracking_since"):
            rec["tracking_since"] = f.get("baseline_date") or today
        ev = f.get("evidence") or {}
        verified = bool(f.get("check_verified") or ev.get("verified"))
        if verified:
            checked_at = f.get("checked_at") or utc_now_iso(now)
            rec["last_success_check_at"] = checked_at
            rec["last_success_check_date"] = today
            rec["last_success_check_batch"] = batch
            if "latest_release_id" in ev:
                rec["last_release_id"] = ev.get("latest_release_id")
                rec["last_release_tag"] = ev.get("latest_release_tag")
                rec["last_release_published_at"] = ev.get("latest_release_published_at")
        entry = watched_cfg.get(repo) or {}
        reasons = []
        if not entry.get("note") or entry.get("note_date") != today:
            reasons.append("建议未按本期写")
        if verified and ev.get("has_changes"):
            if not entry.get("changes") or entry.get("changes_date") != today:
                reasons.append("有可核实变化但更新说明待补")
        if not verified:
            reasons.append("本次更新事实未核实")
        if reasons:
            old = pending.get(repo) or {}
            pending[repo] = {"since": old.get("since") or today,
                             "last_seen": today, "reasons": reasons}
        else:
            pending.pop(repo, None)
    state["updated_at"] = utc_now_iso(now)
    state["last_published_date"] = today
    state["last_published_batch"] = batch
    state_store.atomic_write_json(Path(path), state)
    return state


def pending_summary(state):
    pending = (state or {}).get("pending_review") or {}
    return [{"repo": repo, "since": (info or {}).get("since"),
             "last_seen": (info or {}).get("last_seen"),
             "reasons": (info or {}).get("reasons") or []}
            for repo, info in sorted(pending.items())]
