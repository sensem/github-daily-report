"""P0/P1 回归。只使用临时副本、合成数据及回环端口，不读写个人目录。"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

import selftest_r0123 as t
import discover
import fetch_trending
import state_store as lists


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and not p.name.endswith(".lock") and p.name != "run_status.json"}


class Project(unittest.TestCase):
    day = "2026-11-01"

    def setUp(self):
        env = patch.dict(os.environ, {"PYTHONDONTWRITEBYTECODE": "1", "NO_PROXY": "127.0.0.1,localhost"})
        env.start()
        self.addCleanup(env.stop)
        for key in ("GITHUB_DAILY_HOME", "GITHUB_DAILY_OUTDIR", "GITHUB_DAILY_SERVER_PORT", "GITHUB_DAILY_R2_REFILL",
                    "GITHUB_TOKEN", "GH_TOKEN"):
            os.environ.pop(key, None)
        self.temp, self.project = t.make_project()
        self.addCleanup(shutil.rmtree, self.temp)
        self.data = self.project / "data"
        self.out = self.temp / "out"
        self.rd = t.load_rd(self.project)
        self.snap = t.snap(self.day, [("demo", "x"), ("demo", "y")])
        t.init_data(self.project, t.annotations_for([("demo", k) for k in "xyz"]))
        self.args = ["--no-server", "--outdir", str(self.out)]
        self.cache(self.snap)

    def cache(self, snap):
        t.write_json(self.data / "discover.json",
                     t.discover_doc(snap["fetched_at"][:10], snap["fetched_at"]))

    def generate(self, snap=None, *args):
        return t.run_main(self.rd, self.project, [snap or self.snap], self.args + list(args), t.generic_api)

    def ok(self, snap=None, *args):
        code, _, err = self.generate(snap, *args)
        self.assertEqual(code, 0, err)

    def other_project(self):
        other = self.temp / "other"
        for name in ("scripts", "render", "vendor"):
            shutil.copytree(self.project / name, other / name)
        (other / "data").mkdir()
        t.init_data(other)
        return other


class Publishing(Project):
    def test_split_home_routes_redraw_and_rejects_unsafe_paths(self):
        self.ok()
        original = files(self.data)
        home = self.temp / "private home"
        shutil.copytree(self.data, home / "data")

        def run(*args, root=home):
            env = dict(os.environ)
            if root is not None:
                env["GITHUB_DAILY_HOME"] = str(root)
            return subprocess.run([sys.executable, "-B", str(self.project / "scripts/run_daily.py"),
                                   "--require-home", *args], cwd=self.temp, env=env, capture_output=True)

        checked = run("--check-home")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(Path(json.loads(checked.stdout)["data"]), (home / "data").resolve())
        for bad in (None, "relative", home / "missing", self.project):
            self.assertNotEqual(run("--watch", "demo/z", root=bad).returncode, 0)
        self.assertNotEqual(run("--block", "demo/x", "--outdir", str(self.project / "out")).returncode, 0)
        self.assertEqual(files(home / "data"), original)
        self.assertEqual(run("--offline", "--block", "demo/x", "--outdir", str(self.temp / "external")).returncode, 0)
        ctx = read(home / "data/render_context.json")
        self.assertEqual(ctx["blacklist"], ["demo/x"])
        self.assertEqual(ctx["instance"], self.rd.publication.identity(home))
        self.assertEqual(files(self.data), original)

    def test_no_effective_sync_base_without_export(self):
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", "scripts/run_daily.py",
                               "--sync-base", "invalid.json", "--no-server"],
                              cwd=self.project, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse((self.data / "last_raw.json").exists())

    def test_failed_discovery_temp_file_cannot_poison_next_run(self):
        self.ok()
        saved = (self.data / "discover.json").read_bytes()
        b = t.snap("2026-11-02", [("demo", "z")])
        run = subprocess.run
        def abort(cmd, *a, **kw):
            if any(str(arg).endswith("discover.py") for arg in cmd):
                output = Path(cmd[cmd.index("--out") + 1])
                output.write_text("{", encoding="utf-8")
                raise subprocess.TimeoutExpired(cmd, 180)
            return run(cmd, *a, **kw)
        with patch.object(subprocess, "run", side_effect=abort):
            self.ok(b)
        self.assertEqual((self.data / "discover.json").read_bytes(), saved)
        self.assertFalse(read(self.data / "render_context.json")["discover"]["ok"])

    def test_corrupt_optional_cache_is_ignored(self):
        self.ok()
        (self.data / "discover.json").write_text("{", encoding="utf-8")
        self.ok(None, "--offline")
        self.assertFalse(read(self.data / "render_context.json")["discover"]["ok"])

    def test_unusable_discovery_structure_is_not_an_empty_success(self):
        self.ok()
        for bad in ([], ["hn"], {"hn": {}}, {"hn": {"ok": True, "items": [None]}}):
            cache = t.discover_doc(self.day, self.snap["fetched_at"])
            cache["modules"] = bad
            t.write_json(self.data / "discover.json", cache)
            with self.subTest(modules=bad):
                self.ok(None, "--offline")
                self.assertFalse(read(self.data / "render_context.json")["discover"]["ok"])

    def test_port_output_ownership_survives_mirror_error(self):
        self.ok()
        previous = files(self.out)
        b = t.snap("2026-11-02", [("demo", "z")])
        self.cache(b)
        original = os.replace
        def deny_one(src, dst):
            if Path(dst) == self.out / "进榜统计.csv":
                raise PermissionError("表格占用")
            original(src, dst)
        with patch.object(os, "replace", side_effect=deny_one):
            self.ok(b)
        self.assertEqual(files(self.out), previous)
        success = read(self.data / "run_status.json")["last_success"]
        self.assertEqual(success["stage"], "workspace_only")
        self.assertEqual(success["data_at"], b["fetched_at"])

    def test_failed_render_does_not_hide_next_change(self):
        self.ok()
        b = t.snap("2026-11-02", [("demo", "x"), ("demo", "z")])
        self.cache(b)
        before = files(self.data)
        status = read(self.data / "run_status.json")
        template = self.project / "render/assets/report_template.html"
        template.rename(self.temp / "hold.html")
        try:
            try:
                rc = self.generate(b)[0]
            except RuntimeError:
                rc = -1
            self.assertNotEqual(rc, 0)
            self.assertEqual([k for k in before if files(self.data).get(k) != before[k]], [])
            self.assertEqual(files(self.data).keys(), before.keys())
            failure = read(self.data / "run_status.json")
            self.assertEqual(failure["last_attempt"]["stage"], "render")
            self.assertEqual(failure["last_success"], status["last_success"])
        finally:
            (self.temp / "hold.html").rename(template)
        c = t.snap("2026-11-03", [("demo", "x"), ("demo", "z")])
        self.cache(c)
        self.ok(c)
        diff = read(self.data / "diff/latest.json")
        self.assertEqual(diff["prev_at"], self.snap["fetched_at"])
        self.assertEqual(diff["diff"]["daily"]["added"], ["demo/z"])
        self.assertEqual(diff["diff"]["daily"]["dropped"], ["demo/y"])

    def test_commit_failure_restores_prior_files(self):
        self.ok()
        b = t.snap("2026-11-02", [("demo", "z")])
        self.cache(b)
        before = files(self.data)
        original = os.replace
        def deny_stats(src, dst):
            if Path(dst) == self.data / "stats.csv":
                raise PermissionError("统计表被占用")
            original(src, dst)
        with patch.object(os, "replace", side_effect=deny_stats):
            try:
                rc = self.generate(b)[0]
            except OSError:
                rc = -1
        self.assertNotEqual(rc, 0)
        self.assertEqual(files(self.data), before)
        self.assertNotEqual(read(self.data / "run_status.json")["last_attempt"]["result"], "success")

    def test_redraw_uses_snapshot_date_and_does_not_claim_today(self):
        self.ok()
        self.ok(None, "--no-fetch")
        self.assertEqual([f.name for f in (self.data / "reports").glob("*.html")], [self.day + ".html"])
        self.assertEqual(read(self.data / "render_context.json")["date"], self.day)
        self.assertEqual([i["date"] for i in read(self.data / "exposure_history.json")["publications"]], [self.day])
        self.assertTrue((self.out / (self.day + ".html")).is_file())
        self.assertTrue((self.data / "diff" / (self.day + ".md")).is_file())

    def test_replay_rejects_stale_failed_legacy_batch(self):
        self.ok()
        b = t.snap("2026-11-02", [("demo", "z")])
        t.write_json(self.data / "last_raw.json", b)
        t.write_json(self.data / "snapshots" / "legacy-b.json", b)
        t.write_json(self.data / "diff/latest.json", {"cur_at": b["fetched_at"], "diff": {}})
        before = (self.data / "latest.html").read_bytes()
        self.assertNotEqual(self.generate(None, "--offline")[0], 0)
        self.assertEqual((self.data / "latest.html").read_bytes(), before)
        c = t.snap("2026-11-03", [("demo", "z")])
        self.cache(c)
        self.ok(c)
        diff = read(self.data / "diff/latest.json")
        self.assertEqual(diff["prev_at"], self.snap["fetched_at"])
        self.assertEqual(diff["diff"]["daily"]["added"], ["demo/z"])
        self.assertNotIn("2026-11-02", self.rd.load_history())
        self.ok(None, "--offline")
        self.assertNotIn("2026-11-02", self.rd.load_history())

    def test_noop_never_fetches(self):
        self.ok(None, "--unblock", "demo/unknown")
        self.assertFalse((self.data / "last_raw.json").exists())

    def test_mismatched_batch_cannot_be_replayed(self):
        self.ok()
        state = read(self.data / "diff/latest.json")
        state["cur_at"] = "2026-10-31T00:00:00+08:00"
        t.write_json(self.data / "diff/latest.json", state)
        self.assertNotEqual(self.generate(None, "--no-fetch")[0], 0)

    def test_mutation_during_render_never_publishes_stale_list(self):
        original = self.rd.build_report
        done = False
        def interleave(*a, **kw):
            nonlocal done
            result = original(*a, **kw)
            if not done:
                done = True
                lists.transition(self.data, "demo/y", "block")
            return result
        with patch.object(self.rd, "build_report", side_effect=interleave):
            self.ok()
        self.assertEqual(read(self.data / "render_context.json")["list_revision"], 1)
        self.assertEqual(read(self.data / "run_status.json")["last_success"]["list_revision"], 1)
        self.assertIn('data-action="unblock" data-repo="demo/y"', (self.data / "latest.html").read_text(encoding="utf-8"))

    def test_two_instances_have_separate_defaults(self):
        other = t.load_rd(self.other_project())
        self.assertNotEqual(other.DEFAULT_OUTDIR, self.rd.DEFAULT_OUTDIR)
        self.assertNotEqual(other.SERVER_PORT, self.rd.SERVER_PORT)

    def test_explicit_shared_output_cannot_overwrite_another_instance(self):
        self.ok()
        before = files(self.out)
        other = self.other_project()
        b = t.snap(self.day, [("other", "repo")])
        t.write_json(other / "data/discover.json", t.discover_doc(self.day, b["fetched_at"]))
        t.run_main(t.load_rd(other), other, [b], self.args, t.generic_api)
        self.assertEqual(files(self.out), before)
        self.assertEqual(read(other / "data/run_status.json")["last_success"]["stage"], "workspace_only")

    def test_offline_cache_miss_never_spawns_collectors(self):
        self.ok()
        (self.data / "discover.json").unlink()
        lists.transition(self.data, "demo/x", "watch")
        calls = []
        run = subprocess.run
        def no_collect(cmd, *a, **kw):
            if any(str(arg).endswith(("discover.py", "fetch_trending.py")) for arg in cmd):
                calls.append(cmd)
                raise AssertionError("offline")
            return run(cmd, *a, **kw)
        def no_api(*a, **kw):
            calls.append(a)
            raise AssertionError("offline")
        with patch.object(subprocess, "run", side_effect=no_collect):
            rc, _, err = t.run_main(self.rd, self.project, None, self.args + ["--offline"], no_api)
        self.assertEqual(rc, 0, err)
        self.assertEqual(calls, [])
        self.assertFalse(read(self.data / "watch_facts.json")["repos"]["demo/x"]["check_verified"])

    def test_private_page_and_clean_share(self):
        t.write_json(self.data / "watchlist.json", {"repos": {
            "demo/y": {"note": "私有意见"}, "private/hidden": {}}})
        t.write_json(self.data / "blacklist.json", {"repos": {"private/blocked": {}}})
        self.ok()
        html = (self.data / "latest.html").read_text(encoding="utf-8")
        self.assertIn("私有意见", html)
        self.assertNotIn("private/hidden", html)
        self.assertNotIn("private/blocked", html)
        self.assertNotIn('<script src="https:', html)
        self.assertIn("6 个榜位", html)
        self.assertIn("2 个仓库", html)
        share = (self.out / (self.day + ".share.html")).read_text(encoding="utf-8")
        for term in ("私有意见", "private/", "已关注", "<script", "<button", "127.0.0.1", "今日导读摘要"):
            self.assertNotIn(term, share)
        self.assertIn("demo/y", share)
        self.assertIn("demo/x", share)


class Acquisition(unittest.TestCase):
    def test_changed_row_style_is_not_silently_skipped(self):
        doc = ('<article class="Box-row"><h2><a href="/demo/x">x</a></h2></article>'
               '<article class="Box-new"><h2><a href="/demo/y">y</a></h2></article>')
        with self.assertRaises(ValueError):
            fetch_trending.parse_period(doc, "daily")

    def test_partial_rows_are_rejected(self):
        x = '<article class="Box-row"><h2><a href="/demo/x">x</a></h2></article>'
        self.assertEqual(len(fetch_trending.parse_period(x, "daily")), 1)
        for row in ('<article class="Box-row"><h3>y</h3></article>',
                    '<article class="Box-row"><h2><a href="/broken">y</a></h2></article>'):
            with self.subTest(row=row), self.assertRaises(ValueError):
                fetch_trending.parse_period(x + row, "daily")

    def collect(self, status, body):
        snap = t.snap("2026-12-23", [("demo", "x"), ("demo", "y")])
        for p in snap["periods"].values():
            p["repos"][1]["lang"] = "TypeScript"
        response = requests.Response()
        response.status_code = status
        response._content = body
        with patch.object(requests, "get", return_value=response):
            return discover.collect(snap, set())

    def test_discovery_follows_snapshot_day_and_batch(self):
        doc = self.collect(200, b'{"hits":[],"data":[],"items":[]}')
        self.assertEqual(doc["date"], doc["snap_fetched_at"][:10])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = t.snap(doc["date"], [("demo", "y")])
            target = root / "discover.json"
            t.write_json(root / "last_raw.json", raw)
            t.write_json(target, {**doc, "snap_fetched_at": "another-batch"})
            argv = ["discover.py", "--out", str(target), "--snap", str(root / "last_raw.json"),
                    "--blocked", str(root / "no-file")]
            with patch.object(sys, "argv", argv), patch.object(discover, "collect", return_value=doc) as collect:
                discover.main()
                discover.main()
            self.assertEqual(collect.call_count, 1)
            self.assertEqual(collect.call_args.args[0], raw)

    def test_failed_sources_do_not_report_success(self):
        for status in (503, 200):
            with self.subTest(status=status):
                doc = self.collect(status, b'{"error":"unavailable"}')
                self.assertEqual(len(doc["modules"]), 8)
                self.assertEqual([k for k, v in doc["modules"].items() if v["ok"]], [])
                self.assertEqual(t.br.build_discover(doc).count("暂时取不到"), 8)

    def test_valid_empty_sources_and_missing_packages_are_not_outages(self):
        doc = self.collect(200, b'{"hits":[],"data":[],"items":[]}')
        for name in ("hn", "hellogithub", "new_repos", "help_wanted"):
            self.assertTrue(doc["modules"][name]["ok"])
        doc = self.collect(404, b'{"error":"not_found"}')
        for name in ("npm", "pypi"):
            self.assertTrue(doc["modules"][name]["ok"])
        self.assertTrue(self.collect(200, b'<feed xmlns="http://www.w3.org/2005/Atom"/>')["modules"]["producthunt"]["ok"])

    def test_filtered_package_is_not_an_ownership_failure(self):
        doc = t.discover_doc("2026-11-01", "batch", extra_modules={
            "pypi": {"items": [], "_had_items": True, "py_repos": 1}})
        self.assertIn("已屏蔽或已关注", t.br.build_discover(doc))


class Tracking(Project):
    def facts(self, count, fail_page=None, missing_meta=False):
        def api(path, params=None, timeout=15):
            if path.endswith("/commits"):
                page = params.get("page", 1)
                if page == fail_page:
                    raise TimeoutError("超时")
                offset = (page - 1) * 100
                return [{"sha": str(i), "commit": {"message": str(i)}} for i in range(offset, min(count, offset+100))]
            if missing_meta and path == "/repos/demo/x":
                return None
            return t.generic_api(path, params)
        watch = {"repos": {"demo/x": {"since": "2026-10-01"}}}
        with patch.object(self.rd, "_api_get", side_effect=api):
            return self.rd.collect_watch_facts(watch, self.snap, {}, self.day)["demo/x"]

    def test_commit_count_on_page_boundary(self):
        for count in (99, 100, 101):
            with self.subTest(count=count):
                self.rd.WATCH_FACTS_FILE.unlink(missing_ok=True)
                fact = self.facts(count)
                self.assertTrue(fact["check_verified"])
                self.assertEqual(fact["commits"], count)
                self.assertEqual(len(fact["commit_titles"]), 15)
                rendered = t.br._watch_html({"demo/x": fact}, {"repos": {"demo/x": {}}}, self.day, {})
                self.assertIn("提交 %d 次" % count, rendered)

    def test_page_budget_is_not_a_precise_total(self):
        f = self.facts(620)
        self.assertEqual(f["commits"], 500)
        self.assertFalse(f["check_verified"])
        self.assertIn("至少 500", f["evidence"]["summary"])

    def test_partial_count_is_a_lower_bound_and_is_retried(self):
        f = self.facts(123, fail_page=2)
        self.assertFalse(f["check_verified"])
        self.assertIn("至少 100", f["evidence"]["summary"])
        watch = {"repos": {"demo/x": {"since": "2026-10-01"}}}
        state = t.wt.update_after_publication(self.rd.WATCH_STATE_FILE, watch, {"demo/x": f},
                                              {"demo/x": ["日榜"]}, self.day, self.snap["fetched_at"])
        self.assertNotIn("last_success_check_at", state["repos"]["demo/x"])
        recovered = self.facts(123)
        self.assertEqual(recovered["commits"], 123)
        self.assertTrue(recovered["check_verified"])

    def test_first_page_failure_is_retried_in_same_batch(self):
        f = self.facts(2, fail_page=1)
        self.assertFalse(f["check_verified"])
        self.assertTrue(self.facts(2)["check_verified"])

    def test_broken_watch_cache_does_not_mark_a_check_verified(self):
        lists.transition(self.data, "demo/x", "watch")
        self.ok()
        before = read(self.rd.WATCH_STATE_FILE)["repos"]["demo/x"]["last_success_check_at"]
        self.rd.WATCH_FACTS_FILE.write_text("{", encoding="utf-8")
        self.ok(None, "--offline")
        self.assertFalse(read(self.rd.WATCH_FACTS_FILE)["repos"]["demo/x"]["check_verified"])
        self.assertEqual(read(self.rd.WATCH_STATE_FILE)["repos"]["demo/x"]["last_success_check_at"], before)

    def test_real_link_header_distinguishes_exact_page_from_another_page(self):
        def response(n, more, offset=0):
            res = requests.Response()
            res.status_code = 200
            res._content = json.dumps([{"sha": str(i + offset), "commit": {"message": "test"}}
                                       for i in range(n)]).encode()
            if more:
                res.headers["Link"] = '<https://api.github.com/repos/demo/x/commits?page=2>; rel="next"'
            return res
        for more in (False, True):
            with patch.object(requests, "get", side_effect=[response(100, more), response(1, False, 100)]) as get:
                rows, status, error = self.rd._commit_window("demo/x", "2026-01-01", "2026-01-02")
            self.assertEqual((status, error, len(rows), get.call_count),
                             ("ok", "", 101 if more else 100, 2 if more else 1))

    def test_legacy_page_limit_is_rechecked_after_a_day_off_the_board(self):
        # 旧版已把满 100 条的第一页记为成功。缺席一批后，仍须补查原时间窗口。
        lists.transition(self.data, "demo/x", "watch")
        self.ok()
        old = read(self.rd.WATCH_FACTS_FILE)
        fact = old["repos"]["demo/x"]
        start = "2026-10-21T00:00:00Z"
        fact.update(commits=100, baseline_at=start, baseline_date=start[:10])
        fact["evidence"].pop("commits_complete", None)
        t.write_json(self.rd.WATCH_FACTS_FILE, old)
        absent = t.snap("2026-11-02", [("demo", "y")])
        self.cache(absent)
        self.ok(absent)
        starts = []
        def api(path, params=None, timeout=15):
            if path.endswith("/commits"):
                starts.append(params["since"])
            return t.generic_api(path, params)
        for day in ("2026-11-03", "2026-11-04"):
            current = t.snap(day, [("demo", "x")])
            self.cache(current)
            rc, _, err = t.run_main(self.rd, self.project, [current], self.args, api)
            self.assertEqual(rc, 0, err)
        self.assertEqual(starts[0], start)
        self.assertNotEqual(starts[1], start)

    def test_missing_metadata_cannot_be_verified(self):
        self.assertFalse(self.facts(2, missing_meta=True)["check_verified"])


class UndoNotes(Project):
    def edit(self, repo="demo/x", **changes):
        path = self.data / "watchlist.json"
        doc = read(path)
        doc["repos"][repo].update(changes)
        t.write_json(path, doc)

    def assert_protected(self, target=None):
        # 主状态文件包含版本和操作日志。拒绝撤销时三份文件均须逐字节不变。
        before = files(self.data)
        with self.assertRaises(lists.StateError) as error:
            if target:
                lists.transition(self.data, "", "undo", target_op=target, source="http")
            else:
                lists.undo_latest(self.data)
        self.assertEqual(error.exception.code, "stale_undo")
        self.assertEqual(error.exception.http_status, 409)
        self.assertIn("备注", error.exception.message)
        self.assertEqual(files(self.data), before)

    def test_first_watch_followed_by_manual_note_rejects_undo(self):
        lists.transition(self.data, "demo/x", "watch")
        self.edit(note="手工补写")
        self.assert_protected()

    def test_rewatch_does_not_revert_changes_dates_or_an_intentional_clear(self):
        for field, value in (("note", ""), ("changes", "新的更新说明"),
                             ("note_date", "2026-11-02"), ("changes_date", "2026-11-02")):
            with self.subTest(field=field):
                repo = "demo/" + field
                lists.transition(self.data, repo, "watch")
                self.edit(repo, note="旧备注", changes="旧说明", note_date=self.day, changes_date=self.day)
                lists.transition(self.data, repo, "block")
                op = lists.transition(self.data, repo, "watch")
                self.edit(repo, **{field: value})
                self.assert_protected(op["undo_op_id"])

    def test_resolved_watch_with_edited_description_cannot_restore_old_conflict(self):
        t.write_json(self.data / "watchlist.json", {"repos": {"demo/x": {"note": "旧备注"}}})
        t.write_json(self.data / "blacklist.json", {"repos": {"demo/x": {}}})
        lists.transition(self.data, "demo/x", "resolve", choice="watch")
        self.edit(changes="手工补写")
        self.assert_protected()

    def test_undo_of_undo_cannot_remove_note_in_restored_conflict(self):
        t.write_json(self.data / "watchlist.json", {"repos": {"demo/x": {"note": "旧备注"}}})
        t.write_json(self.data / "blacklist.json", {"repos": {"demo/x": {}}})
        lists.transition(self.data, "demo/x", "resolve", choice="block")
        self.assertTrue(lists.undo_latest(self.data)["applied"])
        self.edit(note="新的备注")
        self.assert_protected()

    def test_unedited_target_still_allows_undo_without_losing_another_note(self):
        lists.transition(self.data, "demo/x", "watch")
        self.edit(note="保留我", changes="原说明")
        lists.transition(self.data, "demo/x", "block")
        op = lists.transition(self.data, "demo/x", "watch")
        lists.transition(self.data, "demo/y", "watch")
        self.edit("demo/y", note="另一条备注")
        result = lists.transition(self.data, "", "undo", target_op=op["undo_op_id"])
        self.assertTrue(result["applied"])
        self.assertEqual(result["state"]["blacklist"], ["demo/x"])
        lists.transition(self.data, "demo/x", "watch")
        entries = read(self.data / "watchlist.json")["repos"]
        self.assertEqual((entries["demo/x"]["note"], entries["demo/x"]["changes"]), ("保留我", "原说明"))
        self.assertEqual(entries["demo/y"]["note"], "另一条备注")


class ConcurrentNotes(Project):
    @staticmethod
    def outside_edit(data):
        path = data / "watchlist.json"
        doc = read(path)
        doc["repos"]["demo/x"].update(note="并发写入", changes="新说明", changes_date="2026-11-01")
        t.write_json(data / "manual.json", doc)
        os.replace(data / "manual.json", path)

    def test_editor_between_load_and_commit_does_not_lose_notes(self):
        for undo in (False, True):
            with self.subTest(undo=undo):
                data = self.temp / str(undo)
                lists.transition(data, "demo/x", "watch")
                persist = lists._persist_unlocked
                def interleave(*args, **kwargs):
                    self.outside_edit(data)
                    return persist(*args, **kwargs)
                with patch.object(lists, "_persist_unlocked", side_effect=interleave):
                    with self.assertRaises(lists.StateError) as error:
                        if undo:
                            lists.undo_latest(data)
                        else:
                            lists.transition(data, "demo/y", "block")
                self.assertEqual(error.exception.code, "changed_file")
                self.assertEqual(read(data / "list_state.json")["revision"], 1)
                item = read(data / "watchlist.json")["repos"]["demo/x"]
                self.assertEqual((item["note"], item["changes"]), ("并发写入", "新说明"))
                self.assertFalse((data / lists.LIST_JOURNAL).exists())
                self.assertTrue(lists.transition(data, "demo/y", "block")["applied"])
                self.assertEqual(read(data / "watchlist.json")["repos"]["demo/x"], item)

    def test_last_write_check_preserves_external_edit_and_recovery_journal(self):
        lists.transition(self.data, "demo/x", "watch")
        save = lists.atomic_write_text
        def interleave(path, *args, **kwargs):
            if Path(path).name == "watchlist.json":
                self.outside_edit(self.data)
            return save(path, *args, **kwargs)
        with patch.object(lists, "atomic_write_text", side_effect=interleave):
            with self.assertRaises(lists.StateError) as error:
                lists.transition(self.data, "demo/x", "block")
        self.assertEqual(error.exception.code, "changed_file")
        self.assertEqual(read(self.data / "watchlist.json")["repos"]["demo/x"]["note"], "并发写入")
        self.assertTrue((self.data / lists.LIST_JOURNAL).is_file())
        with self.assertRaises(lists.StateError):
            lists.load_snapshot(self.data)

    def test_old_watch_mirror_cannot_erase_notes_on_an_unrelated_edit(self):
        lists.transition(self.data, "demo/x", "watch")
        mirror = self.data / "watchlist.json"
        old = mirror.read_bytes()
        lists.update_watch_notes(self.data, "demo/x", {"note": "保留", "changes": "新说明"})
        mirror.write_bytes(old)
        before = files(self.data)
        with self.assertRaises(lists.StateError):
            lists.transition(self.data, "demo/y", "block")
        self.assertEqual(files(self.data), before)
        mirror.unlink()  # 确认缺失时仍能从主记录重建
        lists.transition(self.data, "demo/y", "block")
        self.assertEqual(read(mirror)["repos"]["demo/x"]["changes"], "新说明")

    def test_note_update_is_partial_idempotent_and_guards_undo(self):
        lists.transition(self.data, "demo/x", "watch")
        info = {"note": "新备注", "note_date": self.day, "changes": "更新内容", "changes_date": self.day}
        result = lists.update_watch_notes(self.data, "DEMO/X", info)
        self.assertTrue(result["applied"])
        self.assertEqual(result["revision"], 2)
        self.assertNotIn("新备注", json.dumps(result, ensure_ascii=False))
        state = read(self.data / "list_state.json")
        self.assertNotIn("新备注", json.dumps(state["ops"], ensure_ascii=False))
        self.assertEqual(state["repos"]["demo/x"]["changes_date"], self.day)
        before = files(self.data)
        self.assertFalse(lists.update_watch_notes(self.data, "demo/x", info)["applied"])
        with self.assertRaises(lists.StateError) as error:
            lists.undo_latest(self.data)
        self.assertEqual(error.exception.code, "stale_undo")
        self.assertEqual(files(self.data), before)
        lists.update_watch_notes(self.data, "demo/x", {"changes": "", "changes_date": ""})
        entry = read(self.data / "watchlist.json")["repos"]["demo/x"]
        self.assertEqual((entry["note"], entry["note_date"], entry["changes"]), ("新备注", self.day, ""))

    def test_invalid_note_update_does_not_change_membership_or_files(self):
        lists.transition(self.data, "demo/x", "watch")
        lists.transition(self.data, "demo/y", "block")
        before = files(self.data)
        for repo, update in (("demo/y", {"note": "x"}), ("demo/z", {"note": "x"}),
                             ("demo/x", {"changes_date": "2026-02-30"}), ("demo/x", {"note": None}),
                             ("demo/x", {"state": "block"}), ("demo/x", {})):
            with self.subTest(repo=repo, update=update), self.assertRaises(lists.StateError):
                lists.update_watch_notes(self.data, repo, update)
        self.assertEqual(before, files(self.data))


class RepoIdentity(Project):
    def test_cli_rejects_url_and_its_export_passes_validation(self):
        before = files(self.data)
        rc, _, err = self.generate(None, "--watch", "https://github.com/demo/beta", "--offline")
        self.assertEqual(rc, 2)
        self.assertIn("owner/name", err)
        self.assertEqual(files(self.data), before)
        self.ok(None, "--watch", "demo/Beta", "--offline")
        path = self.temp / "packet.json"
        self.ok(None, "--sync-export", str(path))
        self.assertEqual(read(path)["desired"]["watch"], ["demo/Beta"])
        self.ok(None, "--sync-preview", str(path))

    def test_mixed_case_actions_preserve_notes_display_and_stale_guards(self):
        lists.transition(self.data, "demo/Alpha", "watch")
        wl = self.data / "watchlist.json"
        doc = read(wl)
        doc["repos"]["demo/Alpha"]["note"] = "旧备注"
        t.write_json(wl, doc)
        result = lists.transition(self.data, "Demo/alpha", "block")
        self.assertEqual(result["state"]["watch"], [])
        self.assertEqual(result["state"]["blacklist"], ["demo/Alpha"])
        lists.transition(self.data, "DEMO/ALPHA", "watch")
        self.assertEqual(read(wl)["repos"]["demo/Alpha"]["note"], "旧备注")
        with self.assertRaises(lists.StateError):
            lists.transition(self.data, "DEMO/alpha", "block", expected_revision=1)
        lists.transition(self.data, "Demo/Alpha", "unwatch")
        with self.assertRaises(lists.StateError):
            lists.transition(self.data, "demo/alpha", "watch", expected_revision=2)

    def test_mixed_case_duplicates_or_invalid_legacy_items_never_silently_merge(self):
        wl = self.data / "watchlist.json"
        for items in ({"demo/X": {"note": "甲"}, "demo/x": {"note": "乙"}},
                      {"https://github.com/demo/beta": {"note": "旧备注"}}):
            t.write_json(wl, {"repos": items})
            before = files(self.data)
            with self.assertRaises(lists.StateError):
                lists.export_sync(self.data)
            with self.assertRaises(lists.StateError):
                lists.transition(self.data, "demo/y", "watch")
            self.assertEqual(before, files(self.data))

    def test_duplicate_sync_identities_are_rejected_and_aliases_match_local_names(self):
        lists.transition(self.data, "demo/X", "watch")
        packet = lists.export_sync(self.data)
        packet["desired"]["block"].append("Demo/x")
        with self.assertRaises(lists.StateError):
            lists.apply_sync(self.data, packet)
        packet["desired"] = {"watch": ["DEMO/x"], "block": []}
        preview = lists.preview_sync(self.data, packet)
        self.assertEqual(preview["already"], [{"repo": "demo/X", "state": "watch"}])
        self.assertFalse(preview["safe"])


class DeltaOrder(Project):
    def test_unverifiable_local_baseline_is_rejected_before_applying_any_item(self):
        lists.transition(self.data, "demo/x", "watch")
        delta = lists.export_sync(self.temp / "peer", lists.export_sync(self.data))
        before = files(self.data)
        for missing in ("base_revision", "source_id", "revision"):
            damaged = {k: v for k, v in delta.items() if k != missing}
            with self.subTest(missing=missing):
                with self.assertRaises(lists.StateError) as error:
                    lists.apply_sync(self.data, damaged)
                self.assertEqual(error.exception.code, "bad_sync")
                self.assertEqual(files(self.data), before)

    def test_damaged_receipt_history_stops_changes_and_read_only_inspection(self):
        lists.transition(self.data, "demo/x", "watch")
        path = self.data / "list_state.json"
        state = read(path)
        sender = "1" * 32
        for history in ([], {"demo/x": []}, {"demo/x": {sender: {"remote": 3}}},
                        {"demo/x": {sender: {"remote": True, "local": 1}}},
                        {"demo/x": {sender: {"remote": 1, "local": 2}}}):
            t.write_json(path, {**state, "sync_seen": history})
            before = files(self.data)
            with self.subTest(history=history):
                with self.assertRaises(lists.StateError) as error:
                    lists.transition(self.data, "demo/y", "block")
                self.assertEqual(error.exception.code, "bad_state")
                with self.assertRaises(lists.StateError):
                    lists.inspect_lists(self.data)
                self.assertEqual(files(self.data), before)

    def test_return_to_nonempty_baseline_needs_a_verified_common_ancestor(self):
        peer = self.temp / "peer"
        lists.transition(peer, "demo/x", "watch")
        baseline = lists.export_sync(peer)
        lists.transition(peer, "demo/x", "unwatch")
        delayed = lists.export_sync(peer, baseline)
        for action in ("watch", "block", "watch"):
            lists.transition(self.data, "Demo/X", action)
        before = files(self.data)
        result = lists.apply_sync(self.data, delayed)
        self.assertEqual([item["repo"] for item in result["conflicts"]], ["Demo/X"])
        self.assertEqual(files(self.data), before)
        # 重新确认本机基线后，来自另一台设备的有效删除仍可应用。
        fresh = lists.export_sync(peer, lists.export_sync(self.data))
        self.assertEqual(lists.apply_sync(self.data, fresh)["state"]["watch"], [])

    def test_successive_agreed_deltas_and_remote_history_stay_per_repo(self):
        peer = self.temp / "peer"
        lists.transition(self.data, "demo/x", "watch")
        agreed = lists.export_sync(self.data)
        lists.apply_sync(peer, agreed)
        lists.transition(peer, "demo/y", "watch")
        lists.transition(self.data, "demo/x", "unwatch")
        removed = lists.export_sync(self.data, agreed)
        self.assertEqual(lists.apply_sync(peer, removed)["state"]["watch"], ["demo/y"])
        lists.transition(self.data, "Demo/X", "watch")
        restored = lists.export_sync(self.data, removed)
        self.assertTrue(lists.apply_sync(peer, restored)["applied"])
        self.assertFalse(lists.apply_sync(peer, restored)["applied"])
        # 旧删除包的基线再次吻合，仍不能移除刚刚从新版恢复的仓库。
        before = files(peer)
        self.assertTrue(lists.apply_sync(peer, removed)["conflicts"])
        self.assertEqual(files(peer), before)

    def test_invalid_origin_versions_are_not_accepted_as_a_common_baseline(self):
        packet = lists.export_sync(self.data)
        for field, bad in (("revision", -1), ("base_revision", True), ("source_id", {}),
                           ("repo_revisions", {"demo/x": 999})):
            with self.subTest(field=field), self.assertRaises(lists.StateError):
                lists.validate_sync_package({**packet, field: bad})

    def test_delayed_delta_and_replay_cannot_restore_a_local_removal(self):
        peer = self.temp / "peer"
        agreed = lists.export_sync(self.data)
        lists.transition(self.data, "demo/x", "watch")
        early = lists.export_sync(self.data, agreed)
        lists.transition(self.data, "demo/y", "watch")
        current = lists.export_sync(self.data, agreed)
        lists.apply_sync(peer, current)
        lists.transition(peer, "demo/x", "unwatch")
        before = files(peer)
        for packet in (early, current, lists.export_sync(self.data, agreed)):
            with self.subTest(revision=packet["revision"]):
                preview = lists.preview_sync(peer, packet)
                self.assertFalse(preview["safe"])
                self.assertEqual([i["repo"] for i in preview["conflicts"]], ["demo/x"])
                result = lists.apply_sync(peer, packet)
                self.assertFalse(result["applied"])
                self.assertEqual(result["state"]["watch"], ["demo/y"])
                self.assertEqual(files(peer), before)

    def test_explicit_local_baseline_allows_newer_delta_from_lower_revision_peer(self):
        peer = self.temp / "peer"
        for _ in range(3):
            lists.transition(self.data, "demo/X", "watch")
            lists.transition(self.data, "demo/X", "unwatch")
        agreed = lists.export_sync(self.data)
        lists.transition(peer, "DEMO/x", "watch")
        delta = lists.export_sync(peer, agreed)
        self.assertLess(delta["revision"], agreed["revision"])
        self.assertNotEqual(delta["source_id"], agreed["source_id"])
        self.assertEqual(delta["base_source_id"], agreed["source_id"])
        self.assertTrue(lists.apply_sync(self.data, delta)["applied"])
        lists.transition(self.data, "demo/X", "unwatch")
        self.assertTrue(lists.preview_sync(self.data, delta)["conflicts"])

    def test_legacy_delta_cannot_readd_removed_item_but_other_items_are_safe(self):
        lists.transition(self.data, "demo/X", "block")
        lists.transition(self.data, "demo/X", "unblock")
        packet = {"format": "github-daily-sync", "version": 3, "mode": "delta",
                  "base": {"block": [], "watch": []}, "desired": {"block": ["DEMO/X"], "watch": ["demo/y"]}}
        result = lists.apply_sync(self.data, packet)
        self.assertEqual(result["state"]["blacklist"], [])
        self.assertEqual(result["state"]["watch"], ["demo/y"])
        self.assertEqual(len(result["conflicts"]), 1)


class SyncHistory(Project):
    repo = "demo/x"

    def test_omitted_choice_and_restored_sender_cannot_replay_delayed_changes(self):
        for case in ("delta", "snapshot", "restore"):
            with self.subTest(case=case):
                a, b = self.temp / (case + "-a"), self.temp / (case + "-b")
                restore = case == "restore"
                lists.transition(a, self.repo if restore else "demo/y", "watch")
                base = lists.export_sync(a)
                lists.apply_sync(b, base)
                backup = files(a)
                if restore:
                    lists.transition(a, "demo/y", "watch")
                    lists.transition(a, "demo/y", "unwatch")
                lists.transition(a, self.repo, "unwatch" if restore else "watch")
                late = lists.export_sync(a, base)
                if restore:
                    for name, data in backup.items():
                        (a / name).write_bytes(data)
                    lists.transition(a, self.repo, "unwatch")
                lists.transition(a, self.repo, "watch" if restore else "unwatch")
                latest = lists.export_sync(a, base if case == "delta" else None)
                lists.apply_sync(b, latest)
                before = files(b)
                self.assertTrue(lists.preview_sync(b, late)["conflicts"])
                self.assertTrue(lists.apply_sync(b, late)["conflicts"])
                self.assertEqual(files(b), before)
                lists.transition(a, "demo/z", "block")
                self.assertTrue(lists.apply_sync(b, lists.export_sync(a, latest))["applied"])

    def packets(self):
        lists.transition(self.data, self.repo, "watch")
        first = lists.export_sync(self.data)
        lists.transition(self.data, self.repo, "unwatch")
        old = lists.export_sync(self.data, first)
        lists.transition(self.data, "DEMO/X", "watch")
        return first, old

    def test_preview_cannot_initialize_a_target_or_replay_a_pending_transaction(self):
        first, _ = self.packets()
        peer = self.temp / "new_peer"
        self.assertTrue(lists.preview_sync(peer, first)["safe"])
        self.assertFalse(peer.exists())
        lists.apply_sync(peer, first)
        previous = {name: (peer / name).read_text(encoding="utf8") for name in lists.LIST_FILES}
        after = {name: lists._digest(text) for name, text in previous.items()}
        journal = peer / lists.LIST_JOURNAL
        t.write_json(journal, {"schema": 1, "before": previous, "after": after,
                               "checksum": lists._digest(lists._json_text([previous, after]))})
        before = files(peer)
        with self.assertRaises(lists.StateError) as error:
            lists.preview_sync(peer, first)
        self.assertEqual(error.exception.code, "pending_lists")
        self.assertEqual(files(peer), before)
        self.assertFalse(lists.apply_sync(peer, first)["applied"])
        self.assertFalse(journal.exists())

    def test_rejected_receipt_write_rolls_back_and_can_retry(self):
        first, old = self.packets()
        peer = self.temp / "peer"
        lists.apply_sync(peer, first)
        before = files(peer)
        latest = lists.export_sync(self.data)
        replace = os.replace
        def interrupt(src, dst):
            if Path(dst) == peer / lists.STATE_FILE:
                raise PermissionError("模拟接收记录保存失败")
            return replace(src, dst)
        with patch.object(os, "replace", side_effect=interrupt):
            with self.assertRaises((lists.StateError, PermissionError)):
                lists.apply_sync(peer, latest)
        self.assertEqual(files(peer), before)
        lists.apply_sync(peer, latest)
        self.assertTrue(lists.preview_sync(peer, old)["conflicts"])

    def test_expired_baseline_requires_reconfirmation_without_exposing_removed_names(self):
        peer = self.temp / "peer"
        with patch.object(lists, "MAX_OPS", 3):
            lists.transition(self.data, self.repo, "watch")
            agreed = lists.export_sync(self.data)
            lists.apply_sync(peer, agreed)
            lists.transition(peer, self.repo, "unwatch")
            old = lists.export_sync(peer, agreed)
            for action in ("watch", "block", "unblock"):
                lists.transition(self.data, "private/hidden", action)
            self.assertTrue(lists.apply_sync(self.data, old)["conflicts"])
            recent = lists.export_sync(self.data)
            fresh = lists.export_sync(peer, recent)
            text = json.dumps([recent, fresh])
            for private in ("private/hidden", "history_ids", "sync_seen", "watch_meta"):
                self.assertNotIn(private, text)
            self.assertEqual(lists.apply_sync(self.data, fresh)["state"]["watch"], [])

    def test_malformed_history_stops_without_writing(self):
        first, old = self.packets()
        peer = self.temp / "peer"
        lists.apply_sync(peer, first)
        for field, value in (("history_id", []), ("base_history_id", "forged")):
            before = files(peer)
            with self.assertRaises(lists.StateError):
                lists.apply_sync(peer, {**old, field: value})
            self.assertEqual(files(peer), before)
        path = peer / lists.STATE_FILE
        doc = read(path)
        for history in ("bad", ["invalid"], ["a" * 32, "b" * 32]):
            t.write_json(path, {**doc, "history_ids": history})
            before = files(peer)
            with self.assertRaises(lists.StateError):
                lists.apply_sync(peer, old)
            self.assertEqual(files(peer), before)

    def test_same_choice_advances_only_the_receipt_and_rejects_late_removal(self):
        first, old = self.packets()
        for name, agreed in (("snapshot", None), ("unchanged", first), ("already", old)):
            with self.subTest(mode=name):
                peer = self.temp / name
                lists.apply_sync(peer, first)
                latest = lists.export_sync(self.data, agreed)
                before = files(peer)
                state = read(peer / lists.STATE_FILE)
                self.assertFalse(lists.preview_sync(peer, latest)["safe"])
                self.assertEqual(files(peer), before)
                self.assertFalse(lists.apply_sync(peer, latest)["applied"])
                after = read(peer / lists.STATE_FILE)
                receipt = after["sync_seen"][self.repo][latest["source_id"]]
                self.assertEqual(receipt, {"local": 1, "remote": 3})
                for field in ("revision", "last_change", "ops", "repos"):
                    self.assertEqual(after[field], state[field])
                before = files(peer)
                for packet in (old, first, latest, old):
                    result = lists.apply_sync(peer, packet)
                    self.assertEqual(result["state"]["watch"], [self.repo])
                    self.assertEqual(bool(result["conflicts"]), packet is old)
                    self.assertEqual(files(peer), before)

    def test_unchanged_and_changed_items_advance_independently(self):
        first, old = self.packets()
        peer = self.temp / "peer"
        lists.apply_sync(peer, first)
        lists.transition(self.data, "demo/y", "block")
        newest = lists.export_sync(self.data, first)
        self.assertEqual([i["repo"] for i in lists.apply_sync(peer, newest)["applied"]], ["demo/y"])
        self.assertTrue(lists.apply_sync(peer, old)["conflicts"])
        lists.transition(self.data, self.repo, "unwatch")
        removal = lists.export_sync(self.data, newest)
        state = lists.apply_sync(peer, removal)["state"]
        self.assertEqual((state["watch"], state["blacklist"]), ([], ["demo/y"]))

    def test_interleaved_receipt_invalidates_preview_without_bumping_user_revision(self):
        first, old = self.packets()
        peer = self.temp / "peer"
        lists.apply_sync(peer, first)
        latest = lists.export_sync(self.data)
        preview = lists.preview_sync
        def interleave(data, packet):
            decision = preview(data, packet)
            if packet is old:
                lists.apply_sync(peer, latest)
            return decision
        with patch.object(lists, "preview_sync", side_effect=interleave):
            result = lists.apply_sync(peer, old)
        self.assertTrue(result["conflicts"])
        self.assertEqual(result["state"]["watch"], [self.repo])
        self.assertEqual(result["state"]["revision"], 1)

    def test_seen_is_not_permission_to_discard_local_notes_or_a_new_choice(self):
        first, old = self.packets()
        newest = lists.export_sync(self.data)
        lists.transition(self.data, self.repo, "unwatch")
        deletion = lists.export_sync(self.data, newest)
        for mode in ("notes", "reselected", "independent"):
            with self.subTest(mode=mode):
                peer = self.temp / mode
                if mode != "independent":
                    lists.apply_sync(peer, first)
                if mode == "notes":
                    lists.update_watch_notes(peer, self.repo, {"note": "保留此说明"})
                else:
                    lists.transition(peer, self.repo, "block")
                    lists.transition(peer, self.repo, "watch")
                lists.apply_sync(peer, newest)
                for packet in (old, deletion):
                    result = lists.apply_sync(peer, packet)
                    self.assertTrue(result["conflicts"])
                    self.assertEqual(result["state"]["watch"], [self.repo])
                if mode == "notes":
                    self.assertEqual(read(peer / lists.WATCHLIST_FILE)["repos"][self.repo]["note"], "保留此说明")

    def test_same_path_restore_cannot_validate_a_different_history_at_any_revision(self):
        for extra in (0, 1, 2):
            with self.subTest(extra=extra):
                peer, sender = self.temp / ("b%d" % extra), self.temp / ("a%d" % extra)
                lists.transition(peer, self.repo, "watch")
                backup = files(peer)
                lists.transition(peer, "demo/y", "block")
                lists.transition(peer, "demo/y", "unblock")
                agreed = lists.export_sync(peer)
                lists.apply_sync(sender, agreed)
                lists.transition(sender, self.repo, "unwatch")
                removal = lists.export_sync(sender, agreed)
                for name, content in backup.items():
                    (peer / name).write_bytes(content)
                lists.update_watch_notes(peer, self.repo, {"note": "新备注"})
                for i in range(extra):
                    lists.transition(peer, "demo/extra%d" % i, "block")
                before = files(peer)
                self.assertTrue(lists.preview_sync(peer, removal)["conflicts"])
                self.assertTrue(lists.apply_sync(peer, removal)["conflicts"])
                self.assertEqual(files(peer), before)
                self.assertEqual(read(peer / lists.WATCHLIST_FILE)["repos"][self.repo]["note"], "新备注")

    def test_same_revision_different_edit_and_legacy_package_cannot_authorize_deletion(self):
        sender = self.temp / "sender"
        lists.transition(self.data, self.repo, "watch")
        backup = files(self.data)
        lists.update_watch_notes(self.data, self.repo, {"note": "旧备注"})
        agreed = lists.export_sync(self.data)
        lists.apply_sync(sender, agreed)
        lists.transition(sender, self.repo, "unwatch")
        old = lists.export_sync(sender, agreed)
        legacy = {k: v for k, v in old.items() if k not in ("history_id", "base_history_id")}
        for name in lists.LIST_FILES:
            (self.data / name).write_bytes(backup[name])
        lists.update_watch_notes(self.data, self.repo, {"note": "恢复后新写"})
        self.assertEqual(lists.load_snapshot(self.data)["revision"], agreed["revision"])
        before = files(self.data)
        for packet in (old, legacy):
            self.assertTrue(lists.apply_sync(self.data, packet)["conflicts"])
            self.assertEqual(files(self.data), before)

    def test_restore_after_preview_rechecks_baseline_inside_the_commit_lock(self):
        sender = self.temp / "sender"
        lists.transition(self.data, self.repo, "watch")
        backup = files(self.data)
        lists.update_watch_notes(self.data, self.repo, {"note": "原内容"})
        agreed = lists.export_sync(self.data)
        lists.apply_sync(sender, agreed)
        lists.transition(sender, self.repo, "unwatch")
        removal = lists.export_sync(sender, agreed)
        preview = lists.preview_sync
        def interleave(data, packet):
            decision = preview(data, packet)
            self.assertTrue(decision["safe"])
            for name in lists.LIST_FILES:
                (data / name).write_bytes(backup[name])
            lists.update_watch_notes(data, self.repo, {"note": "新内容"})
            return decision
        with patch.object(lists, "preview_sync", side_effect=interleave):
            result = lists.apply_sync(self.data, removal)
        self.assertTrue(result["conflicts"])
        self.assertEqual(read(self.data / lists.WATCHLIST_FILE)["repos"][self.repo]["note"], "新内容")

    def test_verified_local_baseline_accepts_other_changes_but_not_a_later_note(self):
        sender = self.temp / "sender"
        lists.transition(self.data, self.repo, "watch")
        lists.transition(self.data, "demo/y", "watch")
        lists.update_watch_notes(self.data, self.repo, {"note": "私人说明"})
        agreed = lists.export_sync(self.data)
        lists.apply_sync(sender, agreed)
        for repo in (self.repo, "demo/y"):
            lists.transition(sender, repo, "unwatch")
        removal = lists.export_sync(sender, agreed)
        self.assertNotIn("私人说明", json.dumps([agreed, removal], ensure_ascii=False))
        self.assertEqual(agreed["history_id"], removal["base_history_id"])
        lists.update_watch_notes(self.data, self.repo, {"changes": "今日更新"})
        lists.transition(self.data, "demo/z", "block")
        result = lists.apply_sync(self.data, removal)
        self.assertEqual([i["repo"] for i in result["conflicts"]], [self.repo])
        self.assertEqual([i["repo"] for i in result["applied"]], ["demo/y"])
        self.assertEqual(result["state"]["watch"], [self.repo])


class Sync(Project):
    def test_import_into_device_without_a_report_does_not_fail_after_saving(self):
        packet = {"format": "github-daily-sync", "version": 3, "mode": "snapshot",
                  "base": {"watch": [], "block": []}, "desired": {"watch": ["demo/x"], "block": []}}
        path = self.temp / "fresh.json"
        t.write_json(path, packet)
        self.ok(None, "--sync-apply", str(path))
        self.assertEqual(lists.load_snapshot(self.data)["watch"], ["demo/x"])
        self.assertFalse((self.data / "last_raw.json").exists())

    def test_interleaved_choice_wins_over_old_preview(self):
        packet = {"format": "github-daily-sync", "version": 2, "base_revision": 0,
                  "base": {"watch": [], "block": []}, "desired": {"watch": ["demo/x"], "block": []}}
        preview = lists.preview_sync
        def interleave(directory, pkg):
            decision = preview(directory, pkg)
            lists.transition(directory, "demo/x", "block")
            return decision
        with patch.object(lists, "preview_sync", side_effect=interleave):
            result = lists.apply_sync(self.data, packet)
        self.assertEqual(result["state"]["blacklist"], ["demo/x"])
        self.assertEqual([c["repo"] for c in result["conflicts"]], ["demo/x"])

    def test_saved_choices_export_and_explicit_delta(self):
        target = self.temp / "peer"
        lists.transition(self.data, "demo/x", "watch")
        lists.transition(self.data, "demo/y", "block")
        path = self.temp / "base.json"
        self.ok(None, "--sync-export", str(path))
        base = read(path)
        other = lists.apply_sync(target, base)
        self.assertEqual(other["state"]["watch"], ["demo/x"])
        self.assertEqual(other["state"]["blacklist"], ["demo/y"])
        lists.transition(self.data, "demo/x", "unwatch")
        lists.transition(target, "demo/y", "unblock")
        delta = self.temp / "delta.json"
        self.ok(None, "--sync-export", str(delta), "--sync-base", str(path))
        updated = lists.apply_sync(target, read(delta))
        self.assertEqual(updated["state"]["watch"], [])
        self.assertEqual(updated["state"]["blacklist"], [])
        self.assertEqual(lists.apply_sync(target, base)["state"]["watch"], [])
        self.assertEqual(lists.apply_sync(target, base)["state"]["blacklist"], [])



class Recovery(Project):
    def test_abrupt_exit_mid_publish_is_rolled_back_on_next_run(self):
        self.ok()
        b = t.snap("2026-11-02", [("demo", "z")])
        self.cache(b)
        before = files(self.data)
        script = """
import sys, os, json
from pathlib import Path
sys.path.insert(0,'scripts')
import run_daily as rd
rd.fetch_snapshot = lambda: json.loads(sys.stdin.read())
replace = os.replace
def crash(src,dst):
    replace(src,dst)
    if Path(dst) == rd.DATA / 'latest.html':
        os._exit(83)
os.replace = crash
sys.argv = ['run_daily.py','--no-server','--outdir','../out']
sys.exit(rd.main())
"""
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script],
                              cwd=self.project, input=json.dumps(b), text=True, capture_output=True)
        self.assertEqual(proc.returncode, 83, proc.stderr)
        self.ok(None, "--only-diff")
        self.assertEqual(files(self.data), before)
        self.assertEqual(read(self.data / "run_status.json")["last_attempt"]["stage"], "interrupted")

    def test_lock_serializes_full_generation(self):
        self.ok()
        probe = self.temp / "lock-seen"
        signal = self.temp / "release"
        proc = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-c", """
import sys,time
from pathlib import Path
sys.path.insert(0,'scripts')
import run_daily as rd
original = rd.build_report
def slow(*args,**kw):
    Path('../lock-seen').touch()
    for _ in range(200):
        if Path('../release').exists(): break
        time.sleep(.05)
    return original(*args,**kw)
rd.build_report=slow
sys.argv=['run_daily.py','--no-server','--outdir','../out','--no-fetch']
sys.exit(rd.main())
"""], cwd=self.project, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for _ in range(100):
                if probe.exists() or proc.poll() is not None:
                    break
                time.sleep(.05)
            self.assertTrue(probe.exists())
            b = t.snap("2026-11-02", [("demo", "z")])
            from threading import Timer
            timer = Timer(1.5, signal.touch)
            timer.start()
            try:
                self.cache(b)
                self.ok(b)
                self.assertTrue(signal.exists(), "另一个进程渲染未完成，新批次已先提交")
            finally:
                timer.cancel()
        finally:
            signal.touch()
            _, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(read(self.data / "last_raw.json")["fetched_at"], b["fetched_at"])
        self.assertEqual(read(self.data / "diff/latest.json")["cur_at"], b["fetched_at"])


class LocalFixture(Project):
    def setUp(self):
        super().setUp()
        self.port = t.free_port()
        os.environ["GITHUB_DAILY_SERVER_PORT"] = str(self.port)
        self.rd = t.load_rd(self.project)
        self.ok()
        self.base = "http://127.0.0.1:%d" % self.port
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-X", "utf8", "scripts/local_server.py", "--port", str(self.port)],
            env={**os.environ, "GITHUB_DAILY_OUTDIR": str(self.out)}, cwd=self.project,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop)
        for _ in range(80):
            try:
                self.ping = requests.get(self.base + "/ping", timeout=1).json()
                break
            except requests.RequestException:
                time.sleep(.08)
        else:
            self.fail("服务未就绪")

    def stop(self):
        self.proc.terminate()
        self.proc.wait(timeout=10)


class LocalAPI(LocalFixture):
    def test_anonymous_requests_cannot_read_or_write(self):
        for path in ("/state", "/session", "/action", "/batch", "/sync-preview", "/add"):
            with self.subTest(path=path):
                method = "GET" if path in ("/state", "/session") else "POST"
                resp = requests.request(method, self.base + path, json={} if method == "POST" else None, timeout=5)
                self.assertEqual(resp.status_code, 403)
                self.assertNotIn("Access-Control-Allow-Origin", resp.headers)
        self.assertFalse((self.data / "list_state.json").exists())

    def test_offline_batch_respects_stale_and_chained_choices(self):
        lists.transition(self.data, "demo/y", "watch")
        lists.transition(self.data, "demo/y", "unwatch")
        head = {"X-GD-Instance": self.ping["instance"], "Origin": self.base}
        head["X-GD-Token"] = requests.get(self.base + "/session", headers=head, timeout=3).json()["token"]
        ops = [{"repo": "demo/" + repo, "action": action, "expected_from": prev,
                "expected_revision": 0, "op_id": "ordered-" + str(i)}
               for i, (repo, action, prev) in enumerate([
                   ("y", "block", "normal"), ("x", "watch", "normal"), ("x", "block", "watch")])]
        reply = requests.post(self.base + "/batch", json={"ops": ops}, headers=head, timeout=12)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual([op["ok"] for op in reply.json()["results"]], [False, True, True])
        self.assertEqual(lists.load_snapshot(self.data)["blacklist"], ["demo/x"])

    def test_session_token_cannot_be_replayed(self):
        self.assertIn("instance", self.ping)
        head = {"X-GD-Instance": self.ping["instance"]}
        head["X-GD-Token"] = requests.get(self.base + "/session", headers=head, timeout=3).json()["token"]
        self.assertEqual(requests.get(self.base + "/state", headers=head, timeout=3).status_code, 200)
        self.assertEqual(requests.get(self.base + "/state", headers=head, timeout=3).status_code, 403)

    def test_wrong_origin_host_session_or_instance_refused(self):
        self.assertIn("instance", self.ping)
        instance = self.ping["instance"]
        head = {"Origin": self.base, "X-GD-Instance": instance}
        session = requests.get(self.base + "/session", headers=head, timeout=3).json()
        head["X-GD-Token"] = session["token"]
        self.assertNotIn(head["X-GD-Token"], (self.data / "latest.html").read_text(encoding="utf-8"))
        for wrong in ({"Origin": "null"}, {"Origin": "https://example.org"}, {"Host": "example.org"},
                      {"X-GD-Instance": "other"}, {"X-GD-Token": "expired"}):
            with self.subTest(fields=list(wrong)):
                r = requests.post(self.base + "/batch", headers={**head, **wrong},
                                  json={"ops": []}, timeout=3)
                self.assertEqual(r.status_code, 403)
        r = requests.get(self.base + "/state", headers=head, timeout=3)
        self.assertEqual(r.json()["watch"], [])
        self.assertEqual(requests.get(self.base + "/report/wrong", timeout=3).status_code, 404)
        page = requests.get(self.base + "/report/" + instance, timeout=3)
        self.assertEqual(page.status_code, 200)
        self.assertIn("no-store", page.headers["Cache-Control"])

    def test_unfinished_commit_is_never_served(self):
        work = self.data / (".daily-publish-" + "a" * 32 + ".tmp")
        work.mkdir()
        t.write_json(work / "pending.json", [])
        self.assertEqual(requests.get(self.base + "/report/" + self.ping["instance"], timeout=3).status_code, 503)

    def test_foreign_ping_is_not_accepted(self):
        other = t.load_rd(self.other_project())
        self.assertFalse(other._server_ping(self.port))
        self.assertTrue(self.rd._server_ping(self.port))
        self.assertEqual(other.ensure_local_server(self.port), "port-busy")


if __name__ == "__main__":
    unittest.main()
