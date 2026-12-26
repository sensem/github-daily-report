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
from datetime import datetime, timezone
from pathlib import Path

import candidate_trial
import state_store

WATCH_STATE_FILE = "watch_state.json"
SCHEMA = 1


def valid_releases(rows):
    return isinstance(rows, list) and all(
        isinstance(row, dict) and (row.get("id") is None or type(row["id"]) in (str, int))
        and isinstance(row.get("tag"), str) and row["tag"].strip()
        and isinstance(row.get("published_at"), str) and parse_time(row["published_at"])
        for row in rows)


def _valid_record(rec):
    if not isinstance(rec, dict):
        return False
    for name in ("last_success_check_at", "pending_commits_since", "last_appeared",
                 "last_board_seen", "last_success_check_date", "tracking_since", "tracking_since_at",
                 "first_observed_at"):
        if name in rec and (not isinstance(rec[name], str) or not parse_time(rec[name])):
            return False
    return (("commit_cursor" not in rec or valid_cursor(rec["commit_cursor"]))
            and valid_releases(rec.get("pending_releases", [])))


def load_state(path):
    path = Path(path)
    doc = state_store.read_document(path, {"schema": SCHEMA, "repos": {}, "pending_review": {}})
    records = doc.get("repos")
    pending = doc.setdefault("pending_review", {})
    if (doc.get("schema", SCHEMA) != SCHEMA or not isinstance(records, dict)
            or not isinstance(pending, dict)
            or not all(_valid_record(v) for v in records.values())
            or not all(isinstance(v, dict) and isinstance(v.get("reasons", []), list)
                       and all(isinstance(reason, str) for reason in v.get("reasons", []))
                       for v in pending.values())):
        raise state_store.StateError("bad_state", "%s 跟踪历史结构错误，已停止写入" % path.name, 500)
    doc["schema"] = SCHEMA
    return doc


def utc_now_iso(now=None):
    value = now or datetime.now(timezone.utc)
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def date_to_utc_midnight(day, reference=None):
    """按快照的原始偏移解释业务日零点，再转成 UTC。完整时刻不截断。"""
    if len(day) > 10:
        return day
    zone = timezone.utc
    if reference:
        try:
            zone = datetime.fromisoformat(reference.replace("Z", "+00:00")).tzinfo or zone
        except (ValueError, TypeError, AttributeError):
            pass  # 仅旧记录可能没有可用的批次时间。
    return utc_now_iso(datetime.fromisoformat(day).replace(tzinfo=zone))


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
    except (ValueError, TypeError, OverflowError):
        return None


def _history_last_board(repo, history, today):
    """日期与星数始终来自同一条早于本批的上榜记录。"""
    key = repo.casefold()
    history = history or {}
    earlier = history.get(today, {}).get("earlier_stars", {})
    if key in earlier:
        return today, earlier[key]
    for d in sorted(history, reverse=True):
        if d >= today:
            continue
        for period in ("daily", "weekly", "monthly"):
            repos = ((history[d] or {}).get("periods", {}).get(period) or {}).get("repos") or []
            for row in repos:
                if ("%s/%s" % (row.get("owner"), row.get("name"))).casefold() == key:
                    return d, row.get("total_stars")
    return None, None


def _history_last_extension(repo, history, today):
    key = repo.casefold()
    last = None
    for p in candidate_trial.effective_publications(history):
        if not isinstance(p, dict) or not p.get("date") or p.get("date") >= today:
            continue
        for keys in (p.get("modules") or {}).values():
            if any(isinstance(k, str) and k.casefold() == key for k in (keys or [])):
                last = max(last or "", p["date"])
                break
    return last or None


def valid_cursor(cursor):
    """只有完整、可辨认的窗口才能安全续查。"""
    if not isinstance(cursor, dict):
        return False
    since, until = parse_time(cursor.get("since")), parse_time(cursor.get("until"))
    seen = cursor.get("seen")
    page = cursor.get("next_page")
    return bool(since and until and since <= until and isinstance(seen, dict)
                and all(isinstance(k, str) and k.strip() and isinstance(v, str) for k, v in seen.items())
                and type(page) is int and page >= 1 and len(seen) <= (page - 1) * 100
                and isinstance(cursor.get("complete"), bool)
                and (page > 1 if cursor["complete"] else page == 1 or seen)
                and isinstance(cursor.get("first_baseline", False), bool)
                and all(parse_time(cursor[name]) for name in ("baseline_date", "window_date")
                        if name in cursor))


def legacy_full_page(fact):
    """旧版恰有一整页，缺乏末页证据，只可用于恢复原查询起点。"""
    return (fact.get("commits") == 100 and "commits_complete" not in (fact.get("evidence") or {})
            and "commit_cursor" not in fact)


def is_verified(fact):
    """显示和持久化共用同一标准，任一明确的未完成信号都不能当作核实成功。"""
    if not isinstance(fact, dict):
        return False
    ev = fact.get("evidence")
    if (not isinstance(ev, dict) or fact.get("check_verified") is not True
            or ev.get("verified") is not True or fact.get("check_status", "verified") != "verified"
            or "commit_cursor" in fact or ev.get("commits_complete", True) is not True
            or legacy_full_page(fact)):
        return False
    # 旧式调用仅含核实标识及证据，但显式失败的来源仍须拒绝。
    fallback = "ok" if fact.get("schema") != 3 else None
    if (ev.get("meta_status", fallback) != "ok" or ev.get("commits_status", fallback) != "ok"
            or ev.get("release_status", fallback) not in ("ok", "no_release")):
        return False
    if fact.get("schema") != 3:
        return True
    count = fact.get("commits")
    return (type(count) is int and count >= 0 and ev.get("commits_in_window") == count
            and ("commits_complete" in ev or count < 100))


def changes_evidence(fact):
    """手写说明只对应已完整核实的一次变化，重绘可复用同一份证据。"""
    if not is_verified(fact):
        return None
    ev = fact["evidence"]
    if not ev.get("has_changes") or ev.get("first_baseline"):
        return None
    return {"since": fact.get("baseline_at"), "until": fact.get("commits_until_at") or fact.get("checked_at"),
            "commits": ev.get("commits_in_window"), "release_id": ev.get("latest_release_id"),
            "release_tag": ev.get("latest_release_tag"), "published_at": ev.get("latest_release_published_at")}


def current_changes(entry, fact, day):
    """显示、排序、待办与交付检查共同判断这段说明是否仍适用。"""
    if not (entry.get("changes") or "").strip() or entry.get("changes_date") != day:
        return False
    evidence = changes_evidence(fact)
    if evidence is None or fact.get("date", day) != day:
        return False
    if "changes_evidence" in entry:
        return entry["changes_evidence"] == evidence
    # 旧格式只有日期。当天已核实过另一个窗口后，不能再把原说明套到新变化上。
    return fact.get("last_success_check_date") != day


def valid_fact(fact, repo, day, batch):
    """单条缓存须属于指定仓库和批次，且核实状态、证据与分页进度相符。"""
    if (not isinstance(fact, dict) or fact.get("schema") != 3 or fact.get("repo") != repo
            or fact.get("date") != day or fact.get("batch_id") != batch
            or not valid_releases(fact.get("pending_releases", []))):
        return False
    ev = fact.get("evidence")
    checked = fact.get("check_verified")
    if (not isinstance(ev, dict) or type(checked) is not bool or checked is not ev.get("verified")
            or fact.get("check_status") != ("verified" if checked else "unverified")):
        return False
    start = parse_time(fact.get("baseline_at"))
    end = parse_time(fact.get("commits_until_at") or fact.get("checked_at"))
    checked_at = parse_time(fact.get("checked_at"))
    if (not start or not end or not checked_at or not parse_time(fact.get("baseline_date"))
            or not parse_time(fact.get("commits_until_date", day))):
        return False
    if legacy_full_page(fact):
        return True  # 另走旧满页恢复逻辑，不按完整证据复用。
    if (fact.get("commits_since_at", fact["baseline_at"]) != fact["baseline_at"]
            or any(ev.get(name) != fact.get(name)
                   for name in ("baseline_at", "baseline_date", "baseline_source", "first_baseline"))):
        return False
    if checked:
        return start <= end <= checked_at and is_verified(fact)
    if "commit_cursor" not in fact:
        return True
    cursor = fact["commit_cursor"]
    return (valid_cursor(cursor) and cursor["since"] == fact.get("baseline_at")
            and cursor["until"] == fact.get("commits_until_at")
            and cursor["complete"] is ev.get("commits_complete")
            and cursor.get("first_baseline", False) is fact.get("first_baseline")
            and len(cursor["seen"]) == (fact.get("commits") or 0))


def matches_published_state(fact, record):
    """同批重绘以成功发布的进度为准。离线缓存不得覆盖起点、跳页或回退。"""
    if not record:
        return True
    if (fact.get("commit_cursor") != record.get("commit_cursor")
            or fact.get("pending_releases", []) != record.get("pending_releases", [])):
        return False
    if is_verified(fact):
        return (record.get("last_success_check_batch") == fact["batch_id"]
                and record.get("last_success_check_at") == (fact.get("commits_until_at") or fact["checked_at"]))
    observation = record.get("first_observed_at") if fact.get("baseline_source") == "first_observation" else None
    start = ((record.get("commit_cursor") or {}).get("since") or record.get("pending_commits_since")
             or record.get("last_success_check_at") or observation or record.get("tracking_since_at"))
    return not start or fact["baseline_at"] == start


def _restore_first_release(rec, fact, batch):
    """仅修复旧缓存能证明的首次越界。已报过、不同批次或无时间证据时不推测。"""
    ev = fact.get("evidence") or {}
    if (fact.get("schema") != 3 or fact.get("first_baseline") is not True
            or fact.get("check_verified") is not True or ev.get("first_baseline") is not True
            or ev.get("verified") is not True or ev.get("commits_complete") is not True
            or ev.get("release_status") != "ok" or ev.get("release_new") is not False
            or ev.get("has_changes") is not False or "pending_releases" in fact
            or "pending_releases" in rec or rec.get("last_success_check_batch") != batch
            or fact.get("batch_id") != batch or not fact.get("commits_until_at")
            or rec.get("last_success_check_at") != fact["commits_until_at"]):
        return
    row = {k: ev.get("latest_release_" + k) for k in ("id", "tag", "published_at")}
    if (not valid_releases([row]) or row["id"] is None
            or any(rec.get("last_release_" + k) != v for k, v in row.items())):
        return
    end, checked = parse_time(fact["commits_until_at"]), parse_time(fact.get("checked_at"))
    if not (end and checked and end < parse_time(row["published_at"]) <= checked):
        return
    rec["pending_releases"] = [row]
    fact["pending_releases"] = [row]
    fact.pop("release", None)
    for key in row:
        rec.pop("last_release_" + key, None)
        ev["latest_release_" + key] = None


def retain_incomplete_windows(state, previous_facts):
    """用同一发布批次的旧事实恢复被跳过的版本或未查完的提交起点。"""
    if previous_facts.get("schema") != 3 or not previous_facts.get("batch_id"):
        return
    for repo, fact in previous_facts.get("repos", {}).items():
        rec = state["repos"].get(repo)
        if not rec or not isinstance(fact, dict):
            continue
        _restore_first_release(rec, fact, previous_facts["batch_id"])
        # 旧状态没有精确观测时间。只采信对应首次发布、未启动分页的原始失败记录。
        if (not rec.get("first_observed_at") and not rec.get("last_success_check_at")
                and not rec.get("commit_cursor") and not fact.get("commit_cursor")
                and rec.get("last_appeared_batch") == previous_facts["batch_id"]
                and fact.get("first_baseline") is True and fact.get("check_verified") is False
                and not fact.get("last_appeared") and rec.get("tracking_since") == fact.get("date")
                and valid_fact(fact, repo, previous_facts.get("date"), previous_facts["batch_id"])):
            rec["first_observed_at"] = fact["checked_at"]
        if fact.get("commits") != 100:
            continue
        # 只处理对应同一次旧核实的记录，不能把过期缓存套到新基线上。
        ev = fact.get("evidence") or {}
        start = fact.get("baseline_at") or ev.get("baseline_at")
        if (ev.get("commits_complete") is not True and parse_time(start)
                and rec.get("last_success_check_batch") == previous_facts["batch_id"]
                and fact.get("checked_at") and rec.get("last_success_check_at") == fact["checked_at"]):
            rec.setdefault("pending_commits_since", start)


def prior_context(repo, watch_entry, history, exposure_history, state, today, *, batch=None):
    """在更新本次状态前，算清楚“上次”是哪一次。"""
    rec = copy.deepcopy((state or {}).get("repos", {}).get(repo) or {})
    history_board, board_stars = _history_last_board(repo, history, today)
    history_ext = _history_last_extension(repo, exposure_history, today)
    board_seen = history_board
    remembered = rec.get("last_board_seen")
    if remembered and remembered > (history_board or "") and rec.get("last_appeared_batch") != batch:
        # 存档缺失时只能恢复日期，不借用更早的星数。
        board_seen, board_stars = remembered, None
    appeared_candidates = [x for x in
                           (rec.get("last_appeared"), history_ext, history_board) if x]
    appeared_known = bool(appeared_candidates)
    appeared = max(appeared_candidates) if appeared_candidates else None
    prev_at = rec.get("last_success_check_at")
    since = (watch_entry or {}).get("since") or ""

    def day_start(day):
        stamp = ((history or {}).get(day) or {}).get("fetched_at")
        if not stamp and rec.get("last_appeared") == day:
            stamp = rec.get("last_appeared_batch")
        return date_to_utc_midnight(day, stamp or batch)

    source = None
    baseline_date = None
    baseline_at = None
    if rec.get("pending_commits_since"):
        baseline_at = rec["pending_commits_since"]
        baseline_date = baseline_at[:10]
        source = "pending_commits"
    elif prev_at:
        baseline_at = prev_at
        baseline_date = rec.get("last_success_check_date") or str(prev_at)[:10]
        source = "last_success_check"
    elif rec.get("first_observed_at"):
        # 首次离线或元数据失败尚无冻结窗口。只查询从那次观测之后发生的事件。
        baseline_at = rec["first_observed_at"]
        baseline_date = rec.get("tracking_since") or baseline_at[:10]
        source = "first_observation"
    elif rec.get("tracking_since"):
        baseline_date = rec.get("tracking_since")
        baseline_at = rec.get("tracking_since_at") or day_start(baseline_date)
        source = "tracking_since"
    elif appeared_known and not rec and (not since or since[:10] < today):
        # 从旧版本升级或第一次见到仅拓展出现过的项目：用已知的上次展示日期。
        baseline_date = appeared
        baseline_at = day_start(appeared)
        source = "prior_appearance"
    elif since and since < today:
        baseline_date = since[:10]
        baseline_at = day_start(since)
        source = "watch_since"
    elif rec and appeared:
        baseline_date = appeared
        baseline_at = day_start(appeared)
        source = "prior_appearance"
    else:
        baseline_date = today
        baseline_at = day_start(today)
        source = "first_baseline"
    return {
        "last_board_seen": board_seen,
        "last_board_stars": board_stars,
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
        "pending_commits": "自上次未查完的提交窗口起点",
        "first_observation": "自首次观测",
        "tracking_since": "自开始跟踪",
        "prior_appearance": "自上次出现",
        "watch_since": "自加入关注",
        "first_baseline": "自首次基线",
    }.get(source or "", "比较起点未知")


def board_labels(appearances, repo):
    return [m for m in (appearances or {}).get(repo, [])
            if m in ("日榜", "周榜", "月榜")]


def update_after_publication(path, watchlist, facts, appearances, today, batch,
                             now=None, require_changes_date=None, prior_state=None):
    """只在本地日报成功写出后调用。推进事实，同时维护下一轮的待复核清单。"""
    state = copy.deepcopy(prior_state) if prior_state is not None else load_state(path)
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
        progress = rec.get("commit_cursor")
        if f.get("schema") == 3 and not valid_fact(f, repo, today, batch):
            f = {}
        if progress and (f.get("baseline_at") != progress["since"]
                         or f.get("commits_until_at") != progress["until"]
                         or (f.get("commits") or 0) < len(progress["seen"])):
            # 即使绕过缓存读取，其他窗口的核实结果也不能清掉已发布的游标。
            f = {}
        rec["last_appeared"] = today
        rec["last_appeared_batch"] = batch
        rec["last_appeared_modules"] = list((appearances or {}).get(repo) or [])
        if board_labels(appearances, repo):
            rec["last_board_seen"] = today
        if not rec.get("tracking_since"):
            rec["tracking_since"] = f.get("baseline_date") or today
            if (f.get("first_baseline") is True and not f.get("commit_cursor")
                    and f.get("check_verified") is False and parse_time(f.get("checked_at"))):
                # 日期起点留给旧数据兼容。后续重绘不能刷新首次观测时间。
                rec["first_observed_at"] = f["checked_at"]
        if (not rec.get("tracking_since_at") and not rec.get("last_success_check_at")
                and rec["tracking_since"] == f.get("baseline_date") and parse_time(f.get("baseline_at"))):
            rec["tracking_since_at"] = f["baseline_at"]
        ev = f.get("evidence") or {}
        verified = is_verified(f)
        if not verified and valid_cursor(f.get("commit_cursor")):
            rec["commit_cursor"] = copy.deepcopy(f["commit_cursor"])
        if f.get("pending_releases"):
            rec["pending_releases"] = copy.deepcopy(f["pending_releases"])
        elif verified:
            rec.pop("pending_releases", None)
        if verified:
            rec.pop("commit_cursor", None)
            rec.pop("pending_commits_since", None)
            checked_at = f.get("commits_until_at") or f.get("checked_at") or utc_now_iso(now)
            rec["last_success_check_at"] = checked_at
            rec["last_success_check_date"] = f.get("commits_until_date") or today
            rec["last_success_check_batch"] = batch
            if "latest_release_id" in ev and (ev.get("latest_release_id") is not None
                                               or ev.get("release_status") == "no_release"
                                               or not f.get("pending_releases")):
                rec["last_release_id"] = ev.get("latest_release_id")
                rec["last_release_tag"] = ev.get("latest_release_tag")
                rec["last_release_published_at"] = ev.get("latest_release_published_at")
        entry = watched_cfg.get(repo) or {}
        reasons = []
        if not entry.get("note") or entry.get("note_date") != today:
            reasons.append("建议未按本期写")
        if verified and ev.get("has_changes") and not current_changes(entry, f, today):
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
