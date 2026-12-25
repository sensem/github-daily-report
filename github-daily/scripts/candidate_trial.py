#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R2：从本次已经取回的拓展候选中补位，并把对照组/试验组匿名计数留在本地。

默认关闭。关闭时展示逻辑与旧版一致；打开时只改新项目速报、求贡献榜、
HelloGitHub 三栏的“选哪些条目”，不增加请求、不翻页、不改三榜。
"""

from __future__ import annotations

import copy
import json
import os
from datetime import datetime
from pathlib import Path

import state_store

SETTINGS_FILE = "settings.json"
EXPOSURE_FILE = "exposure_history.json"
TRIAL_MODULES = ("new_repos", "help_wanted", "hellogithub")
ALL_MODULES = ("new_repos", "help_wanted", "pypi", "npm", "hn",
               "lobsters", "producthunt", "hellogithub")
MODULE_LABELS = {
    "new_repos": "新项目速报", "help_wanted": "求贡献榜", "pypi": "PyPI",
    "npm": "npm", "hn": "HN", "lobsters": "Lobsters",
    "producthunt": "Product Hunt", "hellogithub": "HelloGitHub",
}
DEMOTE_DAYS = 5


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return copy.deepcopy(default)


def _truthy(value):
    return str(value).strip().lower() in ("1", "true", "yes", "on", "enabled")


def r2_enabled(data_dir):
    """环境变量用于隔离测试/临时试验；否则读本地 settings.json，缺省关闭。"""
    env = os.environ.get("GITHUB_DAILY_R2_REFILL")
    if env is not None and str(env).strip() != "":
        return _truthy(env)
    settings = _load_json(Path(data_dir) / SETTINGS_FILE, {})
    return bool(settings.get("r2_refill")) if isinstance(settings, dict) else False


def set_r2_enabled(data_dir, enabled):
    data_dir = Path(data_dir)
    with state_store.data_lock(data_dir):
        path = data_dir / SETTINGS_FILE
        doc = _load_json(path, {})
        if not isinstance(doc, dict):
            doc = {}
        doc["r2_refill"] = bool(enabled)
        doc["r2_updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        state_store.atomic_write_json(path, doc)
    return doc


def load_exposure_history(path):
    doc = _load_json(Path(path), {"schema": 1, "publications": []})
    if not isinstance(doc, dict) or not isinstance(doc.get("publications"), list):
        return {"schema": 1, "publications": []}
    return doc


def recent_exposure_keys(history, before_date, days=DEMOTE_DAYS):
    """最近 N 个**成功发布日**的拓展展示仓库；同日重绘不包含在内。"""
    pubs = [p for p in (history or {}).get("publications", [])
            if isinstance(p, dict) and p.get("date") and p.get("date") < before_date]
    dates = sorted({p["date"] for p in pubs})[-days:]
    wanted = set(dates)
    keys = set()
    for p in pubs:
        if p.get("date") not in wanted:
            continue
        for mid in ALL_MODULES:
            for key in ((p.get("modules") or {}).get(mid) or []):
                if isinstance(key, str) and key:
                    keys.add(key)
    return keys


def _keys_of(items):
    return [it.get("key") for it in items if it.get("key")]


def _watch_sources_for_preselected(preselected, watched, sources):
    for it in preselected:
        key = it.get("key")
        if key and key in watched:
            label = MODULE_LABELS.get(it.get("_module"))
            if label and label not in sources.setdefault(key, []):
                sources[key].append(label)


def _control_select(raw_mod, blocked, watched, muted, module_id):
    """旧版语义：先采集截前 5，再在渲染阶段挪走已关注。"""
    candidates = raw_mod.get("candidates") or []
    preselected, reasons = [], {}
    declined = _decline(reasons)
    if not raw_mod.get("ok", True):
        return [], {}, reasons
    if module_id == "hellogithub":
        # 旧版 HelloGitHub 先从接口结果截前 5，随后才过滤屏蔽/关注/隐藏。
        for it in candidates[:5]:
            if not it.get("key"):
                declined("invalid_identity")
                continue
            preselected.append(it)
        evaluated = []
        for it in preselected:
            key = it.get("key")
            if key in blocked:
                declined("blocked")
            elif key in watched:
                declined("watched")
            elif it.get("url") in muted:
                declined("muted_link")
            else:
                evaluated.append(it)
        return evaluated, {"preselected": preselected}, reasons
    for it in candidates:
        key = it.get("key")
        if not key:
            declined("invalid_identity")
            continue
        if key in blocked:
            declined("blocked")
            continue
        preselected.append(it)
        if len(preselected) >= 5:
            break
    # 旧版没看“近期重复”，也没有从第 6 个候选补位。
    evaluated = []
    for it in preselected:
        key = it.get("key")
        if key in watched:
            declined("watched")
        elif it.get("url") in muted:
            declined("muted_link")
        else:
            evaluated.append(it)
    return evaluated, {"preselected": preselected}, reasons


def _decline(reasons):
    def add(name):
        reasons[name] = reasons.get(name, 0) + 1
    return add


def _treatment_select(raw_mod, blocked, watched, muted, board_keys, fixed_keys,
                       already_selected, recent_seen):
    """试验：所有名单过滤之后，从同批候选中补位；近期展示过的后置。"""
    candidates = raw_mod.get("candidates") or []
    reasons = {}
    declined = _decline(reasons)
    eligible, watched_eligible = [], []
    if not raw_mod.get("ok", True):
        return [], {"preselected": []}, reasons
    for index, it in enumerate(candidates):
        key = it.get("key")
        if not key:
            declined("invalid_identity")
            continue
        if key in board_keys:
            declined("duplicate_board")
            continue
        if key in fixed_keys:
            declined("duplicate_extension")
            continue
        if key in already_selected:
            declined("duplicate_selected")
            continue
        if key in blocked:
            declined("blocked")
            continue
        if it.get("url") in muted:
            declined("muted_link")
            continue
        # 已关注项目原本会进入关注区：仍先记下来源，但不再占拓展卡片。
        if key in watched:
            declined("watched")
            watched_eligible.append((index, it))
            continue
        eligible.append((index, it))
    # stable sort：未在最近 5 个成功发布日展示过的优先，其余保持取回顺序。
    eligible.sort(key=lambda pair: (1 if pair[1].get("key") in recent_seen else 0, pair[0]))
    chosen = [it for _idx, it in eligible[:5]]
    # 关注来源：如果它没被关注，会在本栏前 5 中被展示，则保留原来源。
    with_watched = sorted(eligible + watched_eligible,
                          key=lambda pair: (1 if pair[1].get("key") in recent_seen else 0, pair[0]))
    return chosen, {"preselected": [it for _idx, it in with_watched[:5]],
                    "eligible_count": len(eligible),
                    "demoted_available": sum(1 for _idx, it in eligible
                                             if it.get("key") in recent_seen)}, reasons


def select_discover(discover, snap, blacklist_doc, watchlist_doc, muted_links,
                    exposure_history, enabled, today):
    """返回（供渲染的 discover, A/B 计数）。不修改传入的原始批次文档。

    discover 是 discover.py 产出的原始候选池。三榜已有仓库、其他拓展区已展示
    的仓库、关注/屏蔽/隐藏外链都不进入试验卡片；被关注过的候选来源另行保留。
    """
    selected = copy.deepcopy(discover or {})
    mods = selected.get("modules") if isinstance(selected.get("modules"), dict) else {}
    raw_mods = (discover or {}).get("modules") if isinstance((discover or {}).get("modules"), dict) else {}
    selected["modules"] = mods
    if not mods and (discover or {}).get("ok") is False:
        selected["selection"] = {"r2_enabled": bool(enabled), "r2_ok": False,
                                 "reason": "discover_unavailable"}
        return selected, {"enabled": bool(enabled), "available": False}

    blocked = set((blacklist_doc or {}).get("repos") or {})
    watched = set((watchlist_doc or {}).get("repos") or {})
    muted = set(muted_links or ())
    board_keys = {"%s/%s" % (r.get("owner"), r.get("name"))
                  for p in snap.get("periods", {}).values()
                  for r in (p.get("repos") or [])}

    # 固定模块（PyPI、npm、社区等）先按当前名单过滤；它们的可见身份也占用去重集合。
    fixed_visible, fixed_keys = {}, set()
    for mid in ALL_MODULES:
        if mid in TRIAL_MODULES:
            continue
        m = mods.get(mid) or {}
        out = []
        if m.get("ok"):
            for it in (m.get("items") or []):
                key = it.get("key") or ""
                if key and (key in blocked or key in watched):
                    continue
                if it.get("url") in muted:
                    continue
                out.append(it)
        m["items"] = out
        m["_had_items"] = bool(raw_mods.get(mid, {}).get("items"))
        # 失败与原结果保持一致；不让渲染层再以“全部过滤”掩盖接口失败。
        fixed_visible[mid] = out
        fixed_keys |= set(_keys_of(out))
    selected["modules"] = mods

    recent_seen = recent_exposure_keys(exposure_history, today)
    actual_by_module, control_by_module, treatment_by_module = {}, {}, {}
    reasons_control, reasons_treatment = {}, {}
    reasons_control_by, reasons_treatment_by = {}, {}
    meta_control, meta_treatment = {}, {}
    already = set()

    for mid in TRIAL_MODULES:
        raw_mod = raw_mods.get(mid) or {}
        if mid not in mods:
            continue

        # control
        c_items, c_meta, c_reasons = _control_select(raw_mod, blocked, watched, muted, mid)
        meta_control[mid] = c_meta
        control_by_module[mid] = c_items
        reasons_control_by[mid] = c_reasons
        for k, v in c_reasons.items():
            reasons_control[k] = reasons_control.get(k, 0) + v
        # treatment
        t_items, t_meta, t_reasons = _treatment_select(
            raw_mod, blocked, watched, muted, board_keys, fixed_keys, already, recent_seen)
        meta_treatment[mid] = t_meta
        for it in t_items:
            already.add(it.get("key"))
        treatment_by_module[mid] = [copy.deepcopy(it) for it in t_items]
        reasons_treatment_by[mid] = t_reasons
        for k, v in t_reasons.items():
            reasons_treatment[k] = reasons_treatment.get(k, 0) + v
    # 关注来源：关闭时取 control 的预选，打开时取 treatment 的预选。
    # 被关注项目不占卡片，但仍要知道它今天是从哪个来源被发现的。
    actual_sources = {}
    chosen_sources = meta_treatment if enabled else meta_control
    for mid in TRIAL_MODULES:
        for it in chosen_sources.get(mid, {}).get("preselected", []):
            key = it.get("key")
            if key in watched and key not in blocked:
                label = MODULE_LABELS[mid]
                if label not in actual_sources.setdefault(key, []):
                    actual_sources[key].append(label)
    # 非候选模块的关注来源也属于实际展示路径。
    for mid in ALL_MODULES:
        if mid in TRIAL_MODULES:
            continue
        for it in (raw_mods.get(mid) or {}).get("items") or []:
            key = it.get("key")
            if key in watched and key not in blocked and it.get("url") not in muted:
                label = MODULE_LABELS[mid]
                if label not in actual_sources.setdefault(key, []):
                    actual_sources[key].append(label)

    # 把实际选用的一组条目写回 discover 输出。items 为空是真实结果，不凑满。
    for mid in TRIAL_MODULES:
        m = mods.get(mid) or {}
        raw_mod = raw_mods.get(mid) or {}
        m["ok"] = raw_mod.get("ok", m.get("ok", True))
        if not m.get("ok"):
            m["error"] = raw_mod.get("error") or m.get("error") or "无数据"
            m["items"] = []
            continue
        actual = treatment_by_module.get(mid, []) if enabled else control_by_module.get(mid, [])
        m["items"] = [copy.deepcopy(it) for it in actual]
        if not enabled:
            # 旧版的 filtered 是采集挡掉的 + 渲染再挡掉的（不含后续才有的去重）。
            own = reasons_control_by.get(mid) or {}
            m["filtered"] = own.get("blocked", 0) + own.get("watched", 0) \
                + own.get("muted_link", 0)
        else:
            m["filtered"] = sum(v for k, v in (reasons_treatment_by.get(mid) or {}).items()
                                if k in ("blocked", "watched", "muted_link",
                                         "duplicate_board", "duplicate_extension",
                                         "duplicate_selected"))
        m.pop("selection_pending", None)
    selected["watch_sources"] = actual_sources

    def metrics_for(by_module, reasons, meta_by_module):
        combined = dict(fixed_visible)
        combined.update(by_module)
        repo_cards, distinct_order, external_urls = [], [], set()
        by_mod_repos = {}
        for mid in ALL_MODULES:
            mod_keys, urls = [], []
            for it in combined.get(mid, []):
                key = it.get("key")
                if key:
                    mod_keys.append(key)
                    repo_cards.append(key)
                    if key not in distinct_order:
                        distinct_order.append(key)
                else:
                    u = it.get("url")
                    if u:
                        urls.append(u)
                        external_urls.add(u)
            by_mod_repos[mid] = {"repo_keys": mod_keys, "external_links": urls}
        ext_only = [k for k in distinct_order if k not in board_keys]
        request_count = sum(int((raw_mods.get(mid) or {}).get("request_count") or 0)
                            for mid in TRIAL_MODULES)
        return {
            "repo_cards": len(repo_cards),
            "distinct_repos": len(distinct_order),
            "distinct_repo_keys": distinct_order,
            "extension_only_repos": len(ext_only),
            "duplicates_within_extension": len(repo_cards) - len(distinct_order),
            "recent_repeat_cards": sum(1 for k in repo_cards if k in recent_seen),
            "new_relative_to_recent_days": sum(1 for k in distinct_order if k not in recent_seen),
            "unique_external_links": len(external_urls),
            "filter_reasons": reasons,
            "requests": request_count,
            "visible_by_module": {mid: len(by_mod_repos[mid]["repo_keys"])
                                  for mid in ALL_MODULES},
            "by_module": by_mod_repos,
            "recent_days": DEMOTE_DAYS,
            "candidate_pool_counts": {mid: len((raw_mods.get(mid) or {}).get("candidates") or [])
                                      for mid in TRIAL_MODULES},
            "eligible_counts": {mid: (meta_by_module.get(mid) or {}).get("eligible_count", 0)
                                for mid in TRIAL_MODULES},
        }

    control_metrics = metrics_for(control_by_module, reasons_control, meta_control)
    treatment_metrics = metrics_for(treatment_by_module, reasons_treatment, meta_treatment)
    # 实际模式的最终展示集合，用于 R3 判断只在拓展出现过的项目上次何时出现。
    final_modules = {}
    for mid in ALL_MODULES:
        final_modules[mid] = _keys_of((mods.get(mid) or {}).get("items") or [])
    selected["selection"] = {
        "r2_enabled": bool(enabled), "r2_ok": True, "mode": "treatment" if enabled else "control",
        "recent_days": DEMOTE_DAYS,
        "final_modules": final_modules,
        "control": control_metrics,
        "treatment": treatment_metrics,
        # 两个组共用同一批候选和同一轮请求。
        "extra_requests": treatment_metrics["requests"] - control_metrics["requests"],
    }
    return selected, {"enabled": bool(enabled), "available": True,
                      "selected": selected["selection"], "watch_sources": actual_sources}


def record_publication(path, day, batch, mode_enabled, discover, now=None):
    """首次成功写出当日日报后记录；同日重绘/重跑不覆盖第一次发布集合。"""
    hist = load_exposure_history(path)
    if any(p.get("date") == day for p in hist["publications"] if isinstance(p, dict)):
        return False
    modules, external = {}, {}
    for mid in ALL_MODULES:
        items = ((discover.get("modules") or {}).get(mid) or {}).get("items") or []
        modules[mid] = _keys_of(items)
        external[mid] = [it.get("url") for it in items
                         if not it.get("key") and it.get("url")]
    selection = discover.get("selection") or {}
    record = {
        "date": day,
        "batch_id": batch,
        "published_at": now or datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "treatment" if mode_enabled else "control",
        "modules": modules,
        "external_links": external,
        "r2": {
            "control": {"metrics": selection.get("control") or {},
                        "display_repo_keys": sorted((selection.get("control") or {}).get("distinct_repo_keys") or [])},
            "treatment": {"metrics": selection.get("treatment") or {},
                          "display_repo_keys": sorted((selection.get("treatment") or {}).get("distinct_repo_keys") or [])},
            "extra_requests": selection.get("extra_requests", 0),
        },
    }
    hist["publications"].append(record)
    hist["publications"].sort(key=lambda p: p.get("date") or "")
    state_store.atomic_write_json(Path(path), hist)
    return True


def trial_summary(history, days=10):
    """本地看最近 N 个发布日：每组覆盖多少不同仓库、重复多少、请求是否增加。"""
    pubs = [p for p in (history or {}).get("publications", []) if isinstance(p, dict)]
    pubs = sorted(pubs, key=lambda p: p.get("date") or "")[-days:]
    out = {"days": len(pubs), "from": pubs[0]["date"] if pubs else None,
           "to": pubs[-1]["date"] if pubs else None}
    for mode in ("control", "treatment"):
        union, cards, recent_repeat, requests = set(), 0, 0, 0
        for p in pubs:
            group = ((p.get("r2") or {}).get(mode) or {})
            keys = group.get("display_repo_keys") or []
            m = group.get("metrics") or {}
            union.update(keys)
            cards += int(m.get("repo_cards") or 0)
            recent_repeat += int(m.get("recent_repeat_cards") or 0)
            requests += int(m.get("requests") or 0)
        out[mode] = {"distinct_repos_in_period": len(union), "repo_cards": cards,
                     "recent_repeat_cards": recent_repeat, "requests": requests}
    out["extra_requests"] = out["treatment"]["requests"] - out["control"]["requests"]
    return out
