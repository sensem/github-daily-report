#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R0–R3 的隔离自测：只使用临时目录和合成数据，不读写真实名单或凭证。

用法（建议 -X utf8 或设置 PYTHONIOENCODING=utf-8）:
    python -X utf8 github-daily/tests/selftest_r0123.py
"""
from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

REAL = Path(__file__).resolve().parents[1]
SCRIPTS = REAL / "scripts"
# 包括依赖本夹具的浏览器、可靠性和恢复测试，均不得继承运行中的个人数据目录。
os.environ.pop("GITHUB_DAILY_HOME", None)
sys.path.insert(0, str(SCRIPTS))
import state_store as lists  # noqa: E402
import candidate_trial as ct  # noqa: E402
import watch_tracking as wt  # noqa: E402
sys.path.insert(0, str(REAL / "render"))
import build_report as br  # noqa: E402

CHECKS = []


def check(name, ok, detail=""):
    CHECKS.append((name, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + name + (("  " + detail) if detail and not ok else ""))
    return bool(ok)


def repo(owner, name, stars=1000):
    return {"owner": owner, "name": name, "lang": "Python", "total_stars": stars,
            "period_stars": 10, "forks": 3,
            "url": "https://github.com/%s/%s" % (owner, name), "desc": "tool"}


def snap(date, names):
    return {"fetched_at": date + "T08:00:00+08:00", "periods": {
        "daily": {"label": "今日", "repos": [repo(*n) for n in names]},
        "weekly": {"label": "本周", "repos": [repo(*n) for n in names[:2]]},
        "monthly": {"label": "本月", "repos": [repo(*n) for n in names[:2]]},
    }}


def custom_snap(date, daily, weekly, monthly):
    def rr(names):
        return [repo(*n) for n in names]
    return {"fetched_at": date + "T08:00:00+08:00", "periods": {
        "daily": {"label": "今日", "repos": rr(daily)},
        "weekly": {"label": "本周", "repos": rr(weekly)},
        "monthly": {"label": "本月", "repos": rr(monthly)},
    }}


def raw_item(key, **extra):
    d = {"repo": key, "key": key, "url": "https://github.com/" + key,
         "stars": 100, "desc": "raw description", "lang": "Python"}
    d.update(extra)
    return d


def discover_doc(date, batch, new=None, help_=None, hg=None, extra_modules=None):
    mods = {}
    for mid, cands in (("new_repos", new or []), ("help_wanted", help_ or []),
                       ("hellogithub", hg or [])):
        mods[mid] = {"ok": True, "candidates": cands, "items": [], "filtered": 0,
                     "request_count": 1}
    for mid in ("pypi", "npm"):
        mods[mid] = {"ok": True, "items": [], "filtered": 0, "request_count": 1,
                     "py_repos": 0 if mid == "pypi" else None,
                     "js_repos": 0 if mid == "npm" else None}
    for mid in ("hn", "lobsters", "producthunt"):
        mods[mid] = {"ok": True, "items": [], "filtered": 0, "request_count": 1}
    for mid, value in (extra_modules or {}).items():
        mods[mid].update(value)
    return {"schema": 2, "ok": True, "date": date, "snap_fetched_at": batch,
            "fetched_at": date + "T08:01:00+08:00", "request_count": 8,
            "modules": mods}


def make_project():
    tmp = Path(tempfile.mkdtemp(prefix="gd-r0123-"))
    proj = tmp / "github-daily"
    proj.mkdir()
    shutil.copytree(REAL / "scripts", proj / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REAL / "render", proj / "render",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REAL / "vendor", proj / "vendor",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (proj / "data").mkdir()
    return tmp, proj


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def annotations_for(names, extra_keys=()):
    repos = {o + "/" + n: {"intro": "用于测试的离线工具。", "tags": ["测试", "工具"]}
             for o, n in names}
    for key in extra_keys:
        repos.setdefault(key, {"intro": "候选项目的测试说明。", "tags": ["候选", "工具"]})
    return {"summary": {"lead": "今日导读摘要。", "daily": "看今日新进。",
                        "weekly": "看本周变化。", "monthly": "看本月趋势。"},
            "repos": repos}


def init_data(proj, ann=None, bl=None, wl=None, discover=None, community=None):
    data = proj / "data"
    write_json(data / "annotations.json", ann or {"summary": {}, "repos": {}})
    write_json(data / "blacklist.json", bl or {"repos": {}})
    write_json(data / "watchlist.json", wl or {"repos": {}})
    write_json(data / "muted_links.json", {"links": []})
    write_json(data / "community_notes.json", {"items": community or {}})
    if discover is not None:
        write_json(data / "discover.json", discover)


def load_rd(proj):
    name = "rd_test_" + next(tempfile._get_candidate_names())
    spec = importlib.util.spec_from_file_location(name, proj / "scripts" / "run_daily.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def run_main(rd, proj, snaps=None, extra=None, fake_api=None):
    if snaps is not None:
        queue = [copy.deepcopy(s) for s in snaps]
        rd.fetch_snapshot = lambda: queue.pop(0)
    if fake_api is not None:
        rd._api_get = fake_api
    old_argv = sys.argv[:]
    sys.argv = [str(rd.ROOT / "scripts" / "run_daily.py")] + (extra or [])
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rd.main()
    finally:
        sys.argv = old_argv
    return rc, out.getvalue(), err.getvalue()


def generic_api(path, params=None, timeout=15):
    """纯本地 GitHub 事实替身；测试中绝不发网络请求。"""
    if path.endswith("/releases/latest"):
        return None
    if path.endswith("/commits"):
        return []
    if path.startswith("/repos/"):
        return {"pushed_at": "2026-12-24T01:00:00Z", "stargazers_count": 1200,
                "open_issues_count": 1, "archived": False, "description": "synthetic tool"}
    return {}


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_r0():
    print("\n== R0：原始榜校验、恢复与“有效但零卡片” ==")
    day = "2026-12-24"
    names = [("r0", "n%02d" % i) for i in range(15)]
    # 直接单测校验器
    tmp, proj = make_project()
    rd = load_rd(proj)
    a = snap(day, names)
    check("R0 合法三榜通过校验", rd.validate_snapshot(a) == [])
    bad = copy.deepcopy(a); bad["periods"]["weekly"]["repos"] = []
    check("R0 空周榜被明确报出", any("本周榜" in e and "为空" in e
                                      for e in rd.validate_snapshot(bad)))
    bad2 = copy.deepcopy(a); bad2["periods"]["daily"]["repos"][0]["owner"] = "bad/owner"
    check("R0 无效仓库标识被拒绝", any("标识无效" in e for e in rd.validate_snapshot(bad2)))
    bad3 = copy.deepcopy(a); del bad3["periods"]["monthly"]
    check("R0 缺榜被拒绝", any("本月榜缺失" in e for e in rd.validate_snapshot(bad3)))

    init_data(proj, annotations_for(names))
    disc = discover_doc(day, a["fetched_at"])
    write_json(proj / "data" / "discover.json", disc)
    rc, out, err = run_main(rd, proj, [a], ["--outdir", str(tmp / "out"), "--no-server"])
    check("R0 首份合法榜单成功作为基线", rc == 0, err[-300:])
    data = proj / "data"
    tracked = ["last_raw.json", "diff/latest.json", "stats.csv", "latest.html",
               "render_context.json", "discover.json"]
    before = {k: (data / k).read_bytes() for k in tracked}
    before_snaps = sorted((p.name, p.read_bytes()) for p in (data / "snapshots").glob("*.json"))
    before_status = json.loads((data / "run_status.json").read_text(encoding="utf-8"))
    rc, out, err = run_main(rd, proj, [bad], ["--outdir", str(tmp / "out"), "--no-server"])
    after = {k: (data / k).read_bytes() for k in tracked}
    after_snaps = sorted((p.name, p.read_bytes()) for p in (data / "snapshots").glob("*.json"))
    status = json.loads((data / "run_status.json").read_text(encoding="utf-8"))
    check("R0 空榜批次非零退出并说明周榜", rc != 0 and "本周榜" in err)
    check("R0 空榜不改 last_raw/差异/统计/成品", before == after)
    check("R0 空榜不新增或覆盖快照", before_snaps == after_snaps)
    check("R0 失败只更新交付状态且保留 last_success",
          status["last_attempt"]["result"] == "rejected"
          and status["last_attempt"]["stage"] == "raw_validation"
          and status["last_success"] == before_status["last_success"])
    time.sleep(1.05)
    recovered = snap("2026-12-24", names)
    recovered["fetched_at"] = "2026-12-24T08:15:00+08:00"
    write_json(data / "discover.json", discover_doc(day, recovered["fetched_at"]))
    rc, out, err = run_main(rd, proj, [recovered], ["--outdir", str(tmp / "out"), "--no-server"])
    state = json.loads((data / "diff" / "latest.json").read_text(encoding="utf-8"))
    check("R0 恢复 A 后成功发布", rc == 0, err[-300:])
    check("R0 恢复后新增与掉榜都为 0",
          all(not d.get("added") and not d.get("dropped") for d in state["diff"].values()))
    check("R0 恢复后无首次进榜误报", state.get("first_time") == [])
    status2 = json.loads((data / "run_status.json").read_text(encoding="utf-8"))
    check("R0 成功状态含展示去向和输出状态",
          status2["last_attempt"]["result"] == "success"
          and status2["last_success"]["display_counts"]["daily"]["remaining"] == 15
          and status2["last_success"]["outputs"]["outdir_ok"] is True)

    # 另一条路径：原榜完整，但名单过滤后全部为零，必须成功交付并解释数量。
    tmp2, proj2 = make_project()
    daily = [("fil", "a%02d" % i) for i in range(12)]
    weekly = [("other", "w1"), ("other", "w2")]
    monthly = [("other", "m1"), ("other", "m2")]
    s = custom_snap(day, daily, weekly, monthly)
    allnames = daily + weekly + monthly
    bl = {"repos": {"%s/%s" % n: {"since": day} for n in daily[:11]}}
    wl = {"repos": {"fil/a11": {"since": day, "note": "", "note_date": ""}}}
    init_data(proj2, annotations_for(allnames), bl=bl, wl=wl,
              discover=discover_doc(day, s["fetched_at"]))
    rd2 = load_rd(proj2)
    rc, out, err = run_main(rd2, proj2, [s], ["--outdir", str(tmp2 / "out"), "--no-server"],
                            fake_api=generic_api)
    ctx = json.loads((proj2 / "data" / "render_context.json").read_text(encoding="utf-8"))
    html = (proj2 / "data" / "latest.html").read_text(encoding="utf-8")
    c = ctx["display_counts"]["daily"]
    check("R0 原榜12=屏蔽11+关注1+剩余0 仍成功", rc == 0 and c == {
        "raw": 12, "blocked": 11, "watched": 1, "remaining": 0}, err[-300:])
    check("R0 有效全过滤页面明确说明去向",
          "今日已全部处理" in html and "原榜 12 个，已屏蔽 11 个，已关注 1 个，剩余 0 个" in html)
    check("R0 有效全过滤不算抓取失败（状态 success）",
          json.loads((proj2 / "data" / "run_status.json").read_text(encoding="utf-8"))["last_attempt"]["result"] == "success")
    # 原始历史仍记 12 项
    check("R0 历史统计保留全部 12 个被过滤仓库",
          all(k in (proj2 / "data" / "stats.csv").read_text(encoding="utf-8-sig") for k in
              ("fil/a00", "fil/a10", "fil/a11")))
    return [tmp, tmp2]


def test_state_store():
    print("\n== R1：唯一状态机、撤销、冲突与三方同步 ==")
    tmp = Path(tempfile.mkdtemp(prefix="gd-state-"))
    wl = {"repos": {"a/one": {"since": "2026-12-01", "note": "原始备注",
                              "note_date": "2026-12-20"}}}
    bl = {"repos": {"b/two": {"since": "2026-12-02"}}}
    write_json(tmp / "watchlist.json", wl)
    write_json(tmp / "blacklist.json", bl)
    r = lists.transition(tmp, "a/one", "block", op_id="op1", expected_from="watch")
    check("R1 关注→屏蔽保留备注并给出撤销标识",
          r["applied"] and "从关注转为屏蔽" in r["message"] and r["undo_op_id"] == "op1")
    canonical = json.loads((tmp / "list_state.json").read_text(encoding="utf-8"))
    check("R1 转屏蔽后备注仍在状态中",
          canonical["repos"]["a/one"]["watch_meta"]["note"] == "原始备注")
    r2 = lists.transition(tmp, "a/one", "undo", target_op="op1", op_id="op2")
    wl2 = json.loads((tmp / "watchlist.json").read_text(encoding="utf-8"))
    check("R1 撤销后恢复关注且原备注保留",
          r2["applied"] and wl2["repos"]["a/one"]["note"] == "原始备注"
          and "a/one" not in json.loads((tmp / "blacklist.json").read_text(encoding="utf-8"))["repos"])
    # 同一个 op_id 重试不重复推进
    rev_before = lists.load_snapshot(tmp)["revision"]
    replay = lists.transition(tmp, "a/one", "block", op_id="op3", expected_from="watch")
    replay2 = lists.transition(tmp, "a/one", "block", op_id="op3", expected_from="watch")
    check("R1 同 op_id 重试幂等", replay["applied"] and replay2["replayed"]
          and lists.load_snapshot(tmp)["revision"] == replay["revision"]
          and replay["revision"] == rev_before + 1)
    try:
        lists.transition(tmp, "a/one", "watch", op_id="stale1", expected_from="normal")
        stale_blocked = False
    except lists.StateError as exc:
        stale_blocked = exc.code == "stale_operation"
    check("R1 离线旧状态不覆盖较新选择", stale_blocked)
    lists.transition(tmp, "a/one", "undo", target_op="op3", op_id="op4")
    # DSH 直接写 watchlist 的新备注必须被合回权威状态
    wl_now = json.loads((tmp / "watchlist.json").read_text(encoding="utf-8"))
    wl_now["repos"]["a/one"]["note"] = "DSH 新备注"
    wl_now["repos"]["a/one"]["note_date"] = "2026-12-24"
    write_json(tmp / "watchlist.json", wl_now)
    _, wl_eff = lists.effective_lists(tmp)
    check("R1 外部助手写 watchlist 备注被合回", wl_eff["repos"]["a/one"]["note"] == "DSH 新备注")
    lists.transition(tmp, "c/third", "watch", op_id="u1")
    lists.transition(tmp, "c/third", "block", op_id="u2")
    try:
        lists.transition(tmp, "c/third", "undo", target_op="u1", op_id="u3")
        over_undo = False
    except lists.StateError as exc:
        over_undo = exc.code == "stale_undo"
    check("R1 后续已有新操作时禁止越级撤销覆盖", over_undo)
    # 旧冲突不自动清理，逐项选择
    conf = tmp / "conflict"
    d = {"repos": {"x/same": {"since": "2026-12-01", "note": "关注时备注"}}}
    write_json(conf / "watchlist.json", d)
    write_json(conf / "blacklist.json", {"repos": {"x/same": {"since": "2026-12-02"}}})
    snap0 = lists.load_snapshot(conf)
    try:
        lists.transition(conf, "x/same", "watch", op_id="c0")
        required = False
    except lists.StateError as exc:
        required = exc.code == "conflict_requires_resolution"
    check("R1 旧冲突先列出且拒绝隐式覆盖",
          snap0["conflicts"] == ["x/same"] and snap0["watch"] == [] and snap0["blacklist"] == []
          and required)
    rr = lists.transition(conf, "x/same", "resolve", choice="watch", op_id="c1")
    ww = json.loads((conf / "watchlist.json").read_text(encoding="utf-8"))
    check("R1 逐项裁决为关注后保留原备注且清掉冲突",
          rr["applied"] and lists.load_snapshot(conf)["conflicts"] == []
          and ww["repos"]["x/same"]["note"] == "关注时备注")

    # 三方同步：安全项应用，旧包和本机新选择冲突时不覆盖
    sync = tmp / "sync"; sync.mkdir()
    write_json(sync / "watchlist.json", {"repos": {"a/one": {"since": "2026-12-01"}}})
    write_json(sync / "blacklist.json", {"repos": {}})
    lists.transition(sync, "b/two", "watch", op_id="s1")  # 本机新选择，旧包不知道
    pkg = {
        "format": "github-daily-sync", "version": 2, "source_date": "2026-12-24",
        "base_revision": 0,
        "base": {"watch": ["a/one"], "block": []},
        "desired": {"watch": ["e/five"], "block": ["a/one", "b/two"]},
    }
    preview = lists.preview_sync(sync, pkg)
    safe = {(i["repo"], i["from"], i["to"]) for i in preview["safe"]}
    check("R1 同步预览正确分安全项与冲突",
          safe == {("a/one", "watch", "block"), ("e/five", "normal", "watch")}
          and len(preview["conflicts"]) == 1
          and preview["conflicts"][0]["repo"] == "b/two")
    applied = lists.apply_sync(sync, pkg)
    sn = applied["state"]
    check("R1 同步只应用安全项，冲突保留本机选择",
          sn["watch"] == ["b/two", "e/five"] and sn["blacklist"] == ["a/one"]
          and [c["repo"] for c in applied["conflicts"]] == ["b/two"])
    pkg_old = {"format": "github-daily-sync", "version": 2, "base_revision": 0,
               "base": {"watch": [], "block": []},
               "desired": {"watch": ["f/six"], "block": ["b/two"]}}
    pv2 = lists.preview_sync(sync, pkg_old)
    check("R1 旧同步包不能静默覆盖更新的关注", any(c["repo"] == "b/two" for c in pv2["conflicts"]))
    check("R1 同包重复应用无新改动", not lists.apply_sync(sync, pkg)["applied"])
    return [tmp]


def test_r2_unit():
    print("\n== R2：拓展候选补位与近期后置 ==")
    snap0 = {"periods": {"daily": {"repos": []}, "weekly": {"repos": []}, "monthly": {"repos": []}}}
    cands = [raw_item("x/c%d" % i) for i in range(1, 13)]
    doc = {"ok": True, "schema": 2, "modules": {
        mid: {"ok": True, "items": [], "request_count": 1}
        for mid in ("pypi", "npm", "hn", "lobsters", "producthunt")
    }}
    doc["modules"].update({
        "new_repos": {"ok": True, "items": [], "request_count": 1, "candidates": cands},
        "help_wanted": {"ok": True, "items": [], "request_count": 1, "candidates": []},
        "hellogithub": {"ok": True, "items": [], "request_count": 1, "candidates": []},
    })
    block = {"repos": {"x/c%d" % i: {"since": "2026-12-01"} for i in (1, 2, 3)}}
    watch = {"repos": {"x/c%d" % i: {"note": ""} for i in (4, 5)}}
    d_off, meta_off = ct.select_discover(doc, snap0, block, watch, [], {"publications": []},
                                          False, "2026-12-24")
    d_on, meta_on = ct.select_discover(doc, snap0, block, watch, [], {"publications": []},
                                        True, "2026-12-24")
    off_keys = [it["key"] for it in d_off["modules"]["new_repos"]["items"]]
    on_keys = [it["key"] for it in d_on["modules"]["new_repos"]["items"]]
    check("R2 对照组保持旧版：前5个采集名额后只剩3张", off_keys == ["x/c6", "x/c7", "x/c8"])
    check("R2 试验组从第6–10候选补足5张", on_keys == ["x/c6", "x/c7", "x/c8", "x/c9", "x/c10"])
    check("R2 被关注候选仍保留正确来源",
          d_off["watch_sources"] == {"x/c4": ["新项目速报"], "x/c5": ["新项目速报"]}
          and meta_on["watch_sources"] == {"x/c4": ["新项目速报"], "x/c5": ["新项目速报"]})
    sel = d_on["selection"]
    check("R2 两组共用同批候选且额外请求为 0",
          sel["extra_requests"] == 0 and sel["control"]["requests"] == sel["treatment"]["requests"]
          and sel["treatment"]["candidate_pool_counts"]["new_repos"] == 12)
    check("R2 A/B 计数包含过滤原因与重复",
          sel["control"]["repo_cards"] == 3 and sel["treatment"]["repo_cards"] == 5
          and sel["treatment"]["duplicates_within_extension"] == 0
          and sel["control"]["filter_reasons"].get("blocked") == 3
          and sel["control"]["filter_reasons"].get("watched") == 2)
    # 最近五个成功发布日：c6 频繁展示应被后置；c11 只在更早前展示，不应被后置
    recent = [raw_item("x/c%d" % i) for i in range(6, 13)]
    doc2 = copy.deepcopy(doc)
    doc2["modules"]["new_repos"]["candidates"] = recent
    pubs = ([{"date": "2026-12-10", "modules": {"new_repos": ["x/c11"]}}]
            + [{"date": "2026-12-16", "modules": {"new_repos": ["x/c6"]}},
               {"date": "2026-12-17", "modules": {"new_repos": ["x/c6"]}},
               {"date": "2026-12-18", "modules": {"new_repos": ["x/c6"]}},
               {"date": "2026-12-19", "modules": {"new_repos": ["x/c6"]}},
               {"date": "2026-12-20", "modules": {"new_repos": ["x/c6"]}}])
    hist = {"publications": pubs}
    d_dem, _ = ct.select_discover(doc2, snap0, {"repos": {}}, {"repos": {}}, [], hist,
                                   True, "2026-12-24")
    keys = [it["key"] for it in d_dem["modules"]["new_repos"]["items"]]
    check("R2 最近5个发布日内展示过的候选后置，超出5日不后置",
          keys == ["x/c7", "x/c8", "x/c9", "x/c10", "x/c11"] and "x/c6" not in keys,
          str(keys))
    # 屏蔽/关注/三榜重复/已有拓展/同批已选 都不进补位
    doc3 = copy.deepcopy(doc)
    doc3["modules"]["new_repos"]["candidates"] = [
        raw_item("on/board"), raw_item("in/hn"), raw_item("x/c1"), raw_item("w/one")] + recent
    doc3["modules"]["hn"]["items"] = [{"key": "in/hn", "url": "https://github.com/in/hn", "title": "hn"}]
    snapb = {"periods": {"daily": {"repos": [repo("on", "board")]}, "weekly": {"repos": []}, "monthly": {"repos": [repo("on", "board")]}}}
    d3, _ = ct.select_discover(doc3, snapb, {"repos": {"x/c1": {"since": "x"}}},
                               {"repos": {"w/one": {"note": ""}}}, [], {"publications": []},
                               True, "2026-12-24")
    k3 = [it["key"] for it in d3["modules"]["new_repos"]["items"]]
    reasons = d3["selection"]["treatment"]["filter_reasons"]
    check("R2 三榜重复、已有拓展、屏蔽、关注均被排除",
          all(k not in k3 for k in ("on/board", "in/hn", "x/c1", "w/one"))
          and reasons.get("duplicate_board") == 1 and reasons.get("duplicate_extension") == 1
          and reasons.get("blocked") == 1 and reasons.get("watched") == 1, str(reasons))
    # 首次发布只记录一次，实际模式才进入 modules；全失败是错误不是“全过滤”
    tp = Path(tempfile.mkdtemp(prefix="gd-r2-hist-")) / "exposure_history.json"
    first = ct.record_publication(tp, "2026-12-24", "b1", True, d_on)
    h1 = tp.read_bytes()
    second = ct.record_publication(tp, "2026-12-24", "b2", False, d_off)
    check("R2 首次发布记录一次，同日重绘/重跑不覆盖", first and not second and tp.read_bytes() == h1)
    history = json.loads(h1.decode("utf-8"))
    check("R2 发布记录只含最终展示项目且保存A/B匿名计数",
          history["publications"][0]["modules"]["new_repos"] == on_keys
          and "candidates" not in history["publications"][0]["modules"]
          and history["publications"][0]["r2"]["extra_requests"] == 0)
    s = ct.trial_summary(history, days=10)
    check("R2 本地汇总区分两组", s["days"] == 1 and "control" in s and "treatment" in s
          and s["extra_requests"] == 0)
    # 默认关闭，可本地切换
    sd = Path(tempfile.mkdtemp(prefix="gd-r2-set-"))
    os.environ.pop("GITHUB_DAILY_R2_REFILL", None)
    check("R2 默认关闭", ct.r2_enabled(sd) is False)
    ct.set_r2_enabled(sd, True)
    check("R2 本地设置可开启", ct.r2_enabled(sd) is True)
    ct.set_r2_enabled(sd, False)
    # HelloGitHub 旧版是“先截前5，再过滤”，不能把对照也修成补位，否则 A/B 不诚实。
    hc = [raw_item("h/h%d" % i) for i in range(1, 11)]
    doc_h = copy.deepcopy(doc)
    doc_h["modules"]["new_repos"]["candidates"] = []
    doc_h["modules"]["help_wanted"]["candidates"] = []
    doc_h["modules"]["hellogithub"]["candidates"] = hc
    hb = {"repos": {"h/h1": {"since": "x"}, "h/h2": {"since": "x"}}}
    hw = {"repos": {"h/h3": {"note": ""}}}
    ho, _ = ct.select_discover(doc_h, snap0, hb, hw, [], {"publications": []}, False, "2026-12-24")
    hn, _ = ct.select_discover(doc_h, snap0, hb, hw, [], {"publications": []}, True, "2026-12-24")
    hok = ([x["key"] for x in ho["modules"]["hellogithub"]["items"]] == ["h/h4", "h/h5"]
           and [x["key"] for x in hn["modules"]["hellogithub"]["items"]] == ["h/h4", "h/h5", "h/h6", "h/h7", "h/h8"])
    check("R2 HelloGitHub 对照保真：旧版前5被过滤后不补位，试验组才补位", hok)
    check("R2 filtered 按模块归属，空模块不误报全部过滤",
          ho["modules"]["hellogithub"].get("filtered") == 3
          and ho["modules"]["help_wanted"].get("filtered") == 0)
    return [tp.parent, sd]


def test_r3_unit():
    print("\n== R3：证据分级、旧说明过期与待复核 ==")
    tmp, proj = make_project()
    rd = load_rd(proj)
    ev = {"verified": True, "release_new": True, "first_baseline": False, "has_changes": True}
    fact = {"evidence": ev, "check_verified": True,
            "release": {"id": 1, "tag": "v2.0", "at": "2026-12-24T02:00:00Z", "body":
                        "# Installation\n- npm install demo-package\n- pip install demo\n"
                        "# What's changed\n- Added batch import for local trace files\n"
                        "- Fixed cleanup of old storage records\n"
                        "# Thanks\n- Thanks to all contributors for their help here"}}
    ex = br._release_excerpt(fact)
    check("R3 版本说明只取更新要点，跳过安装/致谢",
          ex == ["Added batch import for local trace files",
                 "Fixed cleanup of old storage records"], str(ex))
    old = copy.deepcopy(fact); old["evidence"]["release_new"] = False
    check("R3 非新版本不拿旧说明兜底", br._release_excerpt(old) == [])
    unver = copy.deepcopy(fact); unver["evidence"]["verified"] = False
    check("R3 未核实不拿说明兜底", br._release_excerpt(unver) == [])
    inst_only = copy.deepcopy(fact)
    inst_only["release"]["body"] = "# Installation\n- npm install demo\n- docker run demo\n"
    check("R3 只有安装步骤不冒充更新内容", br._release_excerpt(inst_only) == [])

    meta = {"_ok": True, "pushed_at": "2026-12-24T01:00:00Z", "stargazers_count": 1234}
    commits = [{"commit": {"message": "feat: one\nbody"}}, {"commit": {"message": "fix: two"}}]
    evid = rd._watch_evidence({}, meta, "ok", {"id": 200, "tag_name": "v2", "published_at": "2026-12-24T02:00:00Z"},
                              "ok", commits, "2026-12-20T00:00:00Z", 100, False)
    check("R3 核实到新版本和提交才算有变化证据",
          evid["verified"] and evid["has_changes"] and evid["release_new"])
    same = rd._watch_evidence({}, meta, "ok", {"id": 100, "tag_name": "v1", "published_at": "2026-12-24T02:00:00Z"},
                              "ok", [], "2026-12-20T00:00:00Z", 100, False)
    check("R3 同一 release.id 反复出现不当新版本",
          same["verified"] and not same["release_new"] and not same["has_changes"]
          and same["same_release_as_last_verified"])
    stars_only = rd._watch_evidence({}, meta, "no_release", None, "ok", [], "2026-12-20T00:00:00Z", None, False)
    check("R3 只涨星、无新提交/版本不算更新", stars_only["verified"] and not stars_only["has_changes"]
          and "星数变化本身不算" in stars_only["summary"])
    failed = rd._watch_evidence({}, meta, "failed", None, "ok", [], "2026-12-20T00:00:00Z", None, False)
    check("R3 版本查询失败标未核实，不声称无变化",
          not failed["verified"] and "未核实" in failed["summary"])
    first = rd._watch_evidence({}, meta, "ok", {"id": 5, "tag_name": "v1", "published_at": "2026-12-24T02:00:00Z"},
                               "ok", commits, "2026-12-24T00:00:00Z", None, True)
    check("R3 首次基线不据当天事实声称“上次以后”变化",
          first["verified"] and first["first_baseline"] and not first["has_changes"])

    # 只讲有证据的变化，旧 changes/未核实的不参加置前
    today = "2026-12-24"
    ann = {"repos": {"a/one": {"intro": "用途说明。"}, "b/two": {"intro": "用途说明二。"}}}
    watchlist = {"repos": {
        "a/one": {"note": "旧建议", "note_date": "2026-12-01", "changes": "旧的更新文字不能展示。", "changes_date": "2026-12-01"},
        "b/two": {"note": "本期建议", "note_date": today, "changes": "本期有证据的更新说明。", "changes_date": today},
    }}
    facts = {
        "a/one": {"last_seen": None, "last_appeared": "2026-12-10", "check_verified": True,
                  "check_status": "verified", "evidence": {"verified": True, "has_changes": True,
                                                             "summary": "核实到新提交 1 次。", "first_baseline": False}},
        "b/two": {"last_seen": "2026-12-23", "gap": 1, "check_verified": True,
                  "check_status": "verified", "evidence": {"verified": True, "has_changes": True,
                                                              "summary": "新版本 v2。", "first_baseline": False}},
    }
    apps = {"a/one": ["新项目速报"], "b/two": ["日榜"]}
    sec = br.build_watch_section(facts, watchlist, today, ann, apps)
    check("R3 旧 changes 不渲染、本期有证据说明才渲染",
          "旧的更新文字不能展示" not in sec and "本期有证据的更新说明" in sec)
    check("R3 旧 changes 项目不再排在当前更新前",
          sec.find("b/two</a>") < sec.find("a/one</a>") and "非本期核实" in sec)
    check("R3 仅拓展出现过的项目显示准确上次出现时间",
          "上次出现 2026-12-10" in sec and "还没上过三榜" in sec)
    un_facts = {"a/one": {"last_seen": None, "check_verified": False,
                          "evidence": {"verified": False, "has_changes": False,
                                       "summary": "本次更新事实未核实，不能判断有没有变化。"}}}
    un_wl = {"repos": {"a/one": {"note": "本期建议", "note_date": today,
                                   "changes": "未核实时不应展示的更新说明", "changes_date": today}}}
    un_sec = br.build_watch_section(un_facts, un_wl, today, ann, {"a/one": ["新项目速报"]})
    check("R3 未核实时不展示 changes 且明确写出未核实",
          "未核实时不应展示的更新说明" not in un_sec and "本次未核实" in un_sec
          and "不能判断有没有变化" in un_sec)

    # 纯拓展项目在任一展示历史中的比较基线
    hist = {"publications": [{"date": "2026-12-10", "modules": {"new_repos": ["ext/only"]}}]}
    ctx = wt.prior_context("ext/only", {"since": "2026-12-01", "note": ""}, {}, hist, {}, today)
    check("R3 仅拓展出现也有“上次出现”基线",
          ctx["last_appeared"] == "2026-12-10" and ctx["baseline_source"] == "prior_appearance")
    st = {"repos": {"ext/only": {"last_success_check_at": "2026-12-11T01:02:03Z",
                                  "last_success_check_date": "2026-12-11"}}}
    ctx2 = wt.prior_context("ext/only", {}, {}, hist, st, today)
    check("R3 上次成功核实时间优先于旧展示日期",
          ctx2["baseline_at"] == "2026-12-11T01:02:03Z" and ctx2["baseline_source"] == "last_success_check")
    ctx3 = wt.prior_context("new/one", {"since": today, "note": ""}, {}, {}, {}, today)
    check("R3 新关注首次只建基线", ctx3["first_baseline"] and ctx3["baseline_source"] == "first_baseline")

    statep = tmp / "watch_state.json"
    wlcfg = {"repos": {"a/one": {"note": "", "note_date": ""}}}
    f_ok = {"checked_at": "2026-12-24T02:00:00Z", "check_verified": True, "baseline_date": "2026-12-10",
            "evidence": {"verified": True, "has_changes": False}}
    st1 = wt.update_after_publication(statep, wlcfg, {"a/one": f_ok}, {"a/one": ["日榜"]}, today, "b1")
    check("R3 日报成功后推进上次成功核实和上次出现",
          st1["repos"]["a/one"]["last_success_check_at"] == "2026-12-24T02:00:00Z"
          and st1["repos"]["a/one"]["last_board_seen"] == today)
    check("R3 缺本期建议进入待复核", "a/one" in st1["pending_review"])
    f_bad = {"checked_at": "2026-12-25T02:00:00Z", "check_verified": False, "baseline_date": "2026-12-10",
             "evidence": {"verified": False, "has_changes": False}}
    wlcfg["repos"]["a/one"].update({"note": "现成建议", "note_date": "2026-12-25"})
    st2 = wt.update_after_publication(statep, wlcfg, {"a/one": f_bad}, {"a/one": ["日榜"]},
                                       "2026-12-25", "b2")
    check("R3 核实失败不推进成功时间且列待复核",
          st2["repos"]["a/one"]["last_success_check_at"] == "2026-12-24T02:00:00Z"
          and "本次更新事实未核实" in st2["pending_review"]["a/one"]["reasons"])
    f_recover = {"checked_at": "2026-12-26T02:00:00Z", "check_verified": True, "baseline_date": "2026-12-24",
                 "evidence": {"verified": True, "has_changes": True}}
    wlcfg["repos"]["a/one"].update({"note": "现成建议", "note_date": "2026-12-26",
                                     "changes": "补写的更新说明。", "changes_date": "2026-12-26"})
    st3 = wt.update_after_publication(statep, wlcfg, {"a/one": f_recover}, {"a/one": ["日榜"]},
                                       "2026-12-26", "b3")
    check("R3 恢复后推进基线并清除已补写待办",
          st3["repos"]["a/one"]["last_success_check_at"] == "2026-12-26T02:00:00Z"
          and "a/one" not in st3["pending_review"])
    return [tmp]


def test_main_integration_r23():
    print("\n== 主流程集成：R2 默认关闭/本地开关、R3 真实加载与补写闭环 ==")
    tmp, proj = make_project()
    day = datetime.now().astimezone().strftime("%Y-%m-%d")
    names = [("acme", "alpha"), ("acme", "beta")]
    extra = [raw_item("cand/%s" % c) for c in ("omega", "zeta", "eta", "theta", "iota")]
    s = snap(day, names)
    ann = annotations_for(names, [it["key"] for it in extra] + ["x/c%d" % i for i in range(1, 13)])
    disc = discover_doc(day, s["fetched_at"], new=extra)
    init_data(proj, ann, discover=disc)
    rd = load_rd(proj)
    os.environ.pop("GITHUB_DAILY_R2_REFILL", None)
    rc, out, err = run_main(rd, proj, [s], ["--outdir", str(tmp / "out"), "--no-server"],
                            fake_api=generic_api)
    ctx = json.loads((proj / "data" / "render_context.json").read_text(encoding="utf-8"))
    check("主流程默认走 R2 对照组", rc == 0 and ctx["r2"]["r2_enabled"] is False
          and ctx["r2"]["mode"] == "control", err[-500:])
    rc_on, out_on, err_on = run_main(rd, proj, None,
                                      ["--outdir", str(tmp / "out"), "--no-server", "--no-fetch",
                                       "--r2-refill", "on"], fake_api=generic_api)
    ctx_on = json.loads((proj / "data" / "render_context.json").read_text(encoding="utf-8"))
    expo = json.loads((proj / "data" / "exposure_history.json").read_text(encoding="utf-8"))
    check("主流程 --r2-refill on 重绘真正切到试验组",
          rc_on == 0 and ctx_on["r2"]["r2_enabled"] is True
          and ctx_on["r2"]["mode"] == "treatment", err_on[-500:])
    check("R2 首次曝光不被同日切换模式覆盖",
          len(expo["publications"]) == 1 and expo["publications"][0]["mode"] == "control")
    check("R2 开关默认关闭可写入本地设置",
          json.loads((proj / "data" / "settings.json").read_text(encoding="utf-8"))["r2_refill"] is True)
    rc_off, _, _ = run_main(rd, proj, None,
                             ["--outdir", str(tmp / "out"), "--no-server", "--no-fetch",
                              "--r2-refill", "off"], fake_api=generic_api)
    check("R2 可一键关闭试验回到对照", rc_off == 0 and ct.r2_enabled(proj / "data") is False)

    # R3 两日快照：昨日上榜打开时写过旧 changes；今日有真实新版本与提交
    tmp3, p3 = make_project()
    d2 = day
    d1 = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    s1, s2 = snap(d1, names), snap(d2, names)
    init_data(p3, annotations_for(names), discover=discover_doc(d1, s1["fetched_at"]))
    rd3 = load_rd(p3)
    rc1, out1, err1 = run_main(rd3, p3, [s1], ["--outdir", str(tmp3 / "out"), "--no-server"])
    # 给模拟的昨日快照一个不会被今天同名时间戳覆盖的固定存档名
    snaps_dir = p3 / "data" / "snapshots"
    original = sorted(snaps_dir.glob("*.json"))[-1]
    shutil.copyfile(original, snaps_dir / "2026-12-23-prev-reliable.json")
    wl = {"repos": {"acme/alpha": {"since": "2026-12-20", "note": "旧建议：有重大更新。",
                                   "note_date": "2026-12-20", "changes": "旧版本说明不应再展示。",
                                   "changes_date": "2026-12-20"}}}
    write_json(p3 / "data" / "watchlist.json", wl)
    write_json(p3 / "data" / "discover.json", discover_doc(d2, s2["fetched_at"]))

    def rich_api(path, params=None, timeout=15):
        if path == "/repos/acme/alpha":
            return {"pushed_at": "2026-12-24T01:00:00Z", "stargazers_count": 1234,
                    "open_issues_count": 2, "archived": False, "description": "A test tool"}
        if path.endswith("/releases/latest"):
            return {"id": 200, "tag_name": "v2.0.0", "published_at": d2 + "T02:00:00Z",
                    "body": "# Installation\n- npm install acme-alpha\n# Changes\n- Added batch import for local trace files\n- Fixed storage cleanup",
                    "html_url": "https://github.com/acme/alpha/releases/tag/v2.0.0"}
        if path.endswith("/commits"):
            return [{"sha": "a1", "commit": {"message": "feat: add batch import\n\ndetails"}},
                    {"sha": "a2", "commit": {"message": "fix: cleanup"}}]
        return {}

    rc2, out2, err2 = run_main(rd3, p3, [s2], ["--outdir", str(tmp3 / "out"), "--no-server"],
                               fake_api=rich_api)
    h2 = (p3 / "data" / "latest.html").read_text(encoding="utf-8")
    facts2 = json.loads((p3 / "data" / "watch_facts.json").read_text(encoding="utf-8"))["repos"]
    wstate = json.loads((p3 / "data" / "watch_state.json").read_text(encoding="utf-8"))
    f_ev = facts2["acme/alpha"]["evidence"]
    check("R3 主流程记录新版本/提交证据并标已有变化", rc2 == 0 and f_ev["verified"]
          and f_ev["has_changes"] and f_ev["release_new"]
          and f_ev["commits_in_window"] == 2, err2[-500:])
    check("R3 主流程旧 changes 不显示，安装步骤不被当更新",
          "旧版本说明不应再展示" not in h2 and "npm install acme-alpha" not in h2
          and "Added batch import for local trace files" in h2)
    check("R3 主流程成功后推进 last_success_check，缺失新说明列入待办",
          wstate["repos"]["acme/alpha"]["last_success_check_at"] == facts2["acme/alpha"]["checked_at"]
          and "有可核实变化但更新说明待补" in wstate["pending_review"]["acme/alpha"]["reasons"])
    wl2 = json.loads((p3 / "data" / "watchlist.json").read_text(encoding="utf-8"))
    wl2["repos"]["acme/alpha"].update({"note": "新建议：需要批量导入的人值得看。", "note_date": d2,
                                        "changes": "新增本地跟踪文件批量导入，并修正清理逻辑。", "changes_date": d2})
    write_json(p3 / "data" / "watchlist.json", wl2)
    rc3, out3, err3 = run_main(rd3, p3, None, ["--outdir", str(tmp3 / "out"), "--no-server", "--no-fetch"])
    h3 = (p3 / "data" / "latest.html").read_text(encoding="utf-8")
    ws3 = json.loads((p3 / "data" / "watch_state.json").read_text(encoding="utf-8"))
    check("R3 补写本期说明后重绘显示新说明并清掉待办",
          rc3 == 0 and "新增本地跟踪文件批量导入" in h3
          and "acme/alpha" not in ws3["pending_review"], err3[-300:])
    return [tmp, tmp3]


def test_server_and_browser_assets():
    print("\n== R1 HTTP：真实并发写入、重绘合并、离线补同步与失败状态 ==")
    import requests
    tmp, proj = make_project()
    day = datetime.now().astimezone().strftime("%Y-%m-%d")
    names = [("acme", "alpha"), ("acme", "beta"), ("acme", "gamma"), ("other", "delta")]
    s = snap(day, names)
    ann = annotations_for(names, ["cand/omega", "cand/zeta"])
    cands = [raw_item("acme/alpha"), raw_item("cand/omega"), raw_item("cand/zeta")]
    init_data(proj, ann, discover=discover_doc(day, s["fetched_at"], new=cands))
    rd = load_rd(proj)
    rc, out, err = run_main(rd, proj, [s], ["--outdir", str(tmp / "out"), "--no-server"])
    assert rc == 0, err
    html0 = (proj / "data" / "latest.html").read_text(encoding="utf-8")
    # 两处同仓卡片：日榜和拓展新项目速报（R2关闭时旧行为不去重）
    board_start = html0.find('<section class="sec" id="daily">')
    board_end = html0.find("</section>", board_start)
    board0 = html0[board_start:board_end]
    disc_start = html0.find('<section class="sec" id="discover">')
    disc0 = html0[disc_start:html0.find("</section>", disc_start)]
    check("R1 同仓确实同时存在于三榜和拓展卡片（前置条件）",
          "acme/alpha" in board0 and "acme/alpha" in disc0)

    def fact(key):
        return {"schema": 3, "date": day, "batch_id": s["fetched_at"], "repo": key,
                "checked_at": day + "T09:00:00Z", "last_seen": None, "last_board_seen": None,
                "last_appeared": None, "last_success_check_at": None,
                "last_success_check_date": None, "baseline_date": day,
                "baseline_at": day + "T00:00:00Z", "baseline_source": "first_baseline",
                "first_baseline": True, "commits_since": day, "commits_since_at": day + "T00:00:00Z",
                "stars": 1000, "description": "tool", "commits": 0, "check_verified": True,
                "check_status": "verified", "evidence": {
                    "schema": 1, "verified": True, "meta_status": "ok", "release_status": "no_release",
                    "commits_status": "ok", "commits_in_window": 0, "release_in_window": False,
                    "release_new": False, "same_release_as_last_verified": False,
                    "baseline_at": day + "T00:00:00Z", "baseline_date": day,
                    "baseline_source": "first_baseline", "first_baseline": True,
                    "has_changes": False, "latest_release_id": None, "latest_release_tag": None,
                    "latest_release_published_at": None,
                    "summary": "本次首次完整核实并建立基线，不据此声称自上次以后有变化。"}}
    cache = {"schema": 3, "date": day, "batch_id": s["fetched_at"],
             "snap_fetched_at": s["fetched_at"], "repos": {o + "/" + n: fact(o + "/" + n) for o, n in names}}
    write_json(proj / "data" / "watch_facts.json", cache)

    port = free_port()
    env = dict(os.environ); env["PYTHONIOENCODING"] = "utf-8"
    env["GITHUB_DAILY_SERVER_PORT"] = str(port)
    # 隔离：临时服务点按钮后重绘会跑 run_daily --no-fetch（不带 --outdir），
    # 不设这个变量就会把合成数据发布到真实的对外输出目录（桌面日报）。
    env["GITHUB_DAILY_OUTDIR"] = str(tmp / "out")
    logf = open(tmp / "server.log", "wb")
    proc = subprocess.Popen([sys.executable, str(proj / "scripts" / "local_server.py"),
                             "--port", str(port)], cwd=str(proj), env=env, stdout=logf, stderr=logf)
    base = "http://127.0.0.1:%d" % port
    try:
        for _ in range(80):
            try:
                if requests.get(base + "/ping", timeout=1).ok:
                    break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("本地服务未启动")
        def headers():
            auth = {"Origin": base, "X-GD-Instance": rd.INSTANCE}
            session = requests.get(base + "/session", headers=auth, timeout=5)
            session.raise_for_status()
            return {**auth, "X-GD-Token": session.json()["token"]}

        def post(path, obj, timeout=60):
            return requests.post(base + path, json=obj, headers=headers(), timeout=timeout)
        r = post("/action", {"action": "watch", "repo": "acme/alpha", "op_id": "a1",
                             "expected_from": "normal"})
        j = r.json()
        h = (proj / "data" / "latest.html").read_text(encoding="utf-8")
        check("R1 点关注：落盘、同仓多卡片一起更新、关注区仅一条",
              r.status_code == 200 and j["applied"] and j["rebuild"] == "ok"
              and j["state"]["watch"] == ["acme/alpha"]
              and h.count('<div class="watch-title">') == 1
              and h.count('data-repo="acme/alpha"') == 1)
        r = post("/action", {"action": "block", "repo": "acme/alpha", "op_id": "a2",
                             "expected_from": "watch"})
        j = r.json(); h = (proj / "data" / "latest.html").read_text(encoding="utf-8")
        check("R1 关注→屏蔽明确反馈“从关注转为屏蔽、原备注保留、可撤销”",
              j["applied"] and "从关注转为屏蔽" in j["message"] and "原备注已保留" in j["message"]
              and "可撤销" in j["message"] and j["state"]["blacklist"] == ["acme/alpha"]
              and 'data-action="unblock" data-repo="acme/alpha"' in h)
        r = post("/action", {"action": "undo", "repo": "", "target_op": "a2", "op_id": "a3"})
        j = r.json(); h = (proj / "data" / "latest.html").read_text(encoding="utf-8")
        check("R1 撤销恢复关注与页面", j["applied"] and j["state"]["watch"] == ["acme/alpha"]
              and h.count('<div class="watch-title">') == 1)
        # 并发点两个仓库：每次落盘、重绘合并后最终页面包含两项
        def one(payload):
            return post("/action", payload, timeout=90).json()
        with ThreadPoolExecutor(max_workers=2) as ex:
            futs = [ex.submit(one, {"action": "watch", "repo": "acme/beta", "op_id": "p1", "expected_from": "normal"}),
                    ex.submit(one, {"action": "block", "repo": "other/delta", "op_id": "p2", "expected_from": "normal"})]
            res = [f.result(timeout=90) for f in futs]
        st = requests.get(base + "/state", headers=headers(), timeout=5).json()
        h = (proj / "data" / "latest.html").read_text(encoding="utf-8")
        check("R1 连点两仓：都落盘、最终重绘包含两者",
              all(x.get("applied") and x.get("rebuild") == "ok" for x in res)
              and set(st["watch"]) == {"acme/alpha", "acme/beta"}
              and st["blacklist"] == ["other/delta"]
              and h.count('<div class="watch-title">') == 2
              and 'data-action="unblock" data-repo="other/delta"' in h)
        # 离线队列恢复：一项可写、一项基于旧状态 -> 部分应用并返回冲突，不覆盖新选择
        r = post("/batch", {"ops": [
            {"action": "watch", "repo": "acme/gamma", "op_id": "b1", "expected_from": "normal"},
            {"action": "block", "repo": "acme/alpha", "op_id": "b2", "expected_from": "normal"}]})
        j = r.json(); st2 = requests.get(base + "/state", headers=headers(), timeout=5).json()
        check("R1 整批补同步逐项反馈，冲突不覆盖本机较新选择",
              j["ok"] and j["applied_count"] == 1 and len(j["results"]) == 2
              and j["results"][0]["applied"] and not j["results"][1]["ok"]
              and j["results"][1]["code"] == "stale_operation"
              and "acme/gamma" in st2["watch"] and "acme/alpha" in st2["watch"]
              and not st2["blacklist"] == ["acme/alpha"])
        # 写盘成功、重绘失败必须分别报告；状态不因失败丢失，恢复后可撤销
        run_file = proj / "scripts" / "run_daily.py"
        hold = proj / "scripts" / "run_daily.py.hold"
        os.replace(run_file, hold)
        try:
            r = post("/action", {"action": "block", "repo": "acme/gamma", "op_id": "f1",
                                 "expected_from": "watch"}, timeout=40)
            jf = r.json(); stf = requests.get(base + "/state", headers=headers(), timeout=5).json()
            check("R1 写入成功但重绘失败分别报告，磁盘状态已保存",
                  r.status_code == 200 and jf.get("saved") and jf.get("applied")
                  and jf.get("rebuild") == "failed" and "acme/gamma" in jf["state"]["blacklist"]
                  and "acme/gamma" in stf["blacklist"])
        finally:
            os.replace(hold, run_file)
        r = post("/action", {"action": "undo", "repo": "", "target_op": "f1", "op_id": "f2"}, timeout=60)
        ju = r.json()
        check("R1 重绘恢复后可撤销并把页面补回最新状态",
              ju.get("applied") and ju.get("rebuild") == "ok" and "acme/gamma" in ju["state"]["watch"])
        # 预览旧同步包：只读
        before = requests.get(base + "/state", headers=headers(), timeout=5).json()
        r = post("/sync-preview", {"format": "github-daily-sync", "version": 2, "base_revision": 0,
                                    "base": {"watch": [], "block": []},
                                    "desired": {"watch": ["new/one"], "block": ["acme/alpha"]}})
        after = requests.get(base + "/state", headers=headers(), timeout=5).json()
        check("R1 HTTP 同步预览只读并列出冲突/安全项",
              r.status_code == 200 and r.json()["safe"] == [{"repo": "new/one", "from": "normal", "to": "watch"}]
              and any(c["repo"] == "acme/alpha" for c in r.json()["conflicts"])
              and before["revision"] == after["revision"])
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        logf.close()

    # 页面脚本：嵌入基线、端口和离线队列状态契约
    tpl = (REAL / "render" / "assets" / "report_template.html").read_text(encoding="utf-8")
    js = tpl[tpl.index('<script id="daily-ext-js">') + 27:tpl.rindex("</script>")]
    node = shutil.which("node")
    if node:
        jp = tmp / "template.js"
        jp.write_text(js, encoding="utf-8")
        p = subprocess.run([node, "--check", str(jp)], capture_output=True, text=True)
        check("R1 页面脚本通过 Node 语法检查", p.returncode == 0, p.stderr[-300:])
    check("R1 页面使用配置端口、携带基线并区分待同步状态",
          "server_port" in js and "github-daily-pending-v3" in js
          and "尚未写入日报名单" in js and "action:'undo'" in js
          and "gd-sync-btn" in js and "X-GD-Instance" in js and "X-GD-Token" in js)
    return [tmp]


def test_existing_selftests():
    print("\n== 回归：现有差异测试 + 合成交付 selftest_output ==")
    env = dict(os.environ); env["PYTHONIOENCODING"] = "utf-8"
    p = subprocess.run([sys.executable, str(REAL / "tests" / "selftest_diff.py")],
                       capture_output=True, text=True, encoding="utf-8", env=env)
    check("现有 selftest_diff.py 全部通过", p.returncode == 0, p.stdout[-500:] + p.stderr[-300:])
    # 合成完整交付：昨天有基线、今天有新增/外链/完整注解，再跑原来的交付自检
    tmp, proj = make_project()
    day = datetime.now().astimezone().strftime("%Y-%m-%d")
    prev_day = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    old_names = [("prev", "a"), ("prev", "b")]
    names = [("acme", "alpha"), ("acme", "beta"), ("acme", "gamma")]
    s_old = snap(prev_day, old_names)
    s_new = custom_snap(day, names, names[:2], names[:2])
    ext = "https://example.com/a-community-story"
    extra = [raw_item("cand/omega"), raw_item("cand/zeta")]
    ann = annotations_for(names + old_names, [it["key"] for it in extra])
    ann["summary"]["lead"] = "合成交付，用于验证完整自检。"
    init_data(proj, ann, discover=discover_doc(prev_day, s_old["fetched_at"]),
              community={ext: "社区条目的中文说明。"})
    rd = load_rd(proj)
    rc1, out1, err1 = run_main(rd, proj, [s_old], ["--outdir", str(tmp / "out"), "--no-server"])
    assert rc1 == 0, err1
    shutil.copyfile(sorted((proj / "data" / "snapshots").glob("*.json"))[-1],
                    proj / "data" / "snapshots" / "prev-reliable.json")
    disc = discover_doc(day, s_new["fetched_at"], new=extra, extra_modules={
        "hn": {"items": [{"title": "A community story", "url": ext, "points": 80, "comments": 5,
                          "key": ""}]}})
    write_json(proj / "data" / "discover.json", disc)
    rc2, out2, err2 = run_main(rd, proj, [s_new], ["--outdir", str(tmp / "out"), "--no-server"])
    check("合成两日交付主流程成功", rc2 == 0, err2[-500:])
    p = subprocess.run([sys.executable, str(REAL / "tests" / "selftest_output.py"), "--project", str(proj)],
                       cwd=str(tmp), capture_output=True, text=True, encoding="utf-8", env=env)
    check("原有交付自检 selftest_output.py 在合成副本通过", p.returncode == 0,
          (p.stdout[-1600:] + "\n" + p.stderr[-500:]))
    return [tmp]


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    os.environ.pop("GITHUB_DAILY_R2_REFILL", None)
    temps = []
    try:
        temps += test_r0()
        temps += test_state_store()
        temps += test_r2_unit()
        temps += test_r3_unit()
        temps += test_main_integration_r23()
        temps += test_server_and_browser_assets()
        temps += test_existing_selftests()
    finally:
        # 失败时保留现场便于查看（路径会留在终端）；全部通过则清掉临时副本。
        failed = sum(1 for _n, ok, _d in CHECKS if not ok)
        if failed == 0:
            for t in temps:
                shutil.rmtree(t, ignore_errors=True)
    failed = sum(1 for _n, ok, _d in CHECKS if not ok)
    print("\n" + "-" * 64)
    print("全部通过（%d 项）" % len(CHECKS) if failed == 0 else "%d 项失败 / 共 %d 项" % (failed, len(CHECKS)))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
