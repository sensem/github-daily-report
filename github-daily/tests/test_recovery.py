"""补充回归。仅使用合成数据、临时项目和替代响应。"""
import builtins
import csv
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import test_reliability as rt
from test_reliability import Project, lists, read, t


def material(data):
    return {name: (data / name).read_bytes() if (data / name).is_file() else None
            for name in ("blacklist.json", "watchlist.json", "list_state.json")}


def seed(data, existing):
    t.write_json(data / "blacklist.json", {"repos": {"demo/b": {"since": "2026-01-01"}}})
    t.write_json(data / "watchlist.json", {"repos": {"demo/x": {"note": "人工备注", "changes": "历史说明"}}})
    if existing:
        lists.transition(data, "demo/y", "watch")


class ListCommit(unittest.TestCase):
    def check_recovery(self, data, original):
        state = lists.load_snapshot(data)
        self.assertEqual(material(data), original)
        self.assertIn("demo/x", state["watch"])
        self.assertEqual(state["conflicts"], [])
        self.assertTrue(lists.transition(data, "demo/x", "block", op_id="same-id")["applied"])
        self.assertTrue(lists.transition(data, "demo/x", "block", op_id="same-id")["replayed"])
        doc = read(data / "list_state.json")
        self.assertEqual(sum(op["id"] == "same-id" for op in doc["ops"]), 1)
        self.assertEqual(doc["repos"]["demo/x"]["watch_meta"]["note"], "人工备注")
        lists.undo_latest(data)
        self.assertEqual(read(data / "watchlist.json")["repos"]["demo/x"]["changes"], "历史说明")

    def test_failed_replace_restores_original_bytes(self):
        replace = os.replace
        for existing in (False, True):
            for name in ("blacklist.json", "watchlist.json", "list_state.json"):
                with self.subTest(existing=existing, failed=name), tempfile.TemporaryDirectory() as tmp:
                    data = Path(tmp)
                    seed(data, existing)
                    original = material(data)

                    def interrupt(src, dst):
                        if Path(dst) == data / name:
                            raise PermissionError("模拟文件被占用")
                        return replace(src, dst)

                    with patch.object(os, "replace", side_effect=interrupt):
                        with self.assertRaises((OSError, lists.StateError)):
                            lists.transition(data, "demo/x", "block", op_id="same-id")
                    self.assertEqual(material(data), original)
                    self.check_recovery(data, original)

    def test_process_exit_at_each_file_switch(self):
        code = """
import os, sys
from pathlib import Path
import state_store as lists
data, stop = Path(sys.argv[1]), sys.argv[2]
replace = os.replace
def interrupt(src, dst):
    replace(src, dst)
    if Path(dst) == data / stop:
        os._exit(72)
os.replace = interrupt
lists.transition(data, 'demo/x', 'block', op_id='same-id')
"""
        for existing in (False, True):
            for name in ("blacklist.json", "watchlist.json", "list_state.json"):
                with self.subTest(existing=existing, failed=name), tempfile.TemporaryDirectory() as tmp:
                    data = Path(tmp)
                    seed(data, existing)
                    original = material(data)
                    proc = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code, tmp, name],
                                          cwd=t.SCRIPTS, timeout=15, capture_output=True)
                    self.assertEqual(proc.returncode, 72, proc.stderr)
                    self.check_recovery(data, original)

    def leave_rollback_pending(self, data):
        seed(data, False)
        path = data / "watchlist.json"
        path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes().replace(b"\n", b"\r\n"))
        original = material(data)
        replace = os.replace
        def fail(src, dst):
            if Path(dst) == data / "list_state.json":
                raise OSError("模拟主状态写入中断")
            return replace(src, dst)
        with patch.object(os, "replace", side_effect=fail), \
                patch.object(lists, "_recover_lists", side_effect=[None, OSError("模拟恢复中断")]):
            with self.assertRaises(OSError):
                lists.transition(data, "demo/x", "block", op_id="same-id")
        self.assertTrue((data / lists.LIST_JOURNAL).exists())
        return original

    def test_interrupted_recovery_restores_exact_old_encoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            original = self.leave_rollback_pending(data)
            with self.assertRaises(lists.StateError):
                lists.inspect_lists(data)
            with patch.object(lists, "atomic_write_text", side_effect=PermissionError("仍然被占用")):
                with self.assertRaises(OSError):
                    lists.load_snapshot(data)
            self.assertTrue((data / lists.LIST_JOURNAL).exists())
            self.check_recovery(data, original)
            self.assertFalse((data / lists.LIST_JOURNAL).exists())

    def test_conflicting_external_edit_or_damaged_journal_stops_recovery(self):
        for kind in ("external", "journal"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp)
                self.leave_rollback_pending(data)
                journal = data / lists.LIST_JOURNAL
                if kind == "external":
                    t.write_json(data / "watchlist.json", {"repos": {"demo/e": {"note": "后来改的"}}})
                else:
                    j = read(journal)
                    j["before"]["watchlist.json"] = "{}"
                    t.write_json(journal, j)
                before = material(data)
                with self.assertRaises(lists.StateError):
                    lists.load_snapshot(data)
                self.assertEqual(before, material(data))
                self.assertTrue(journal.is_file())

    def test_invalid_mirror_is_never_silently_reset(self):
        for existing in (False, True):
            for name in ("blacklist.json", "watchlist.json"):
                with self.subTest(existing=existing, bad=name), tempfile.TemporaryDirectory() as tmp:
                    data = Path(tmp)
                    seed(data, existing)
                    t.write_json(data / name, {"repos": ["unexpected"]})
                    before = material(data)
                    with self.assertRaises(lists.StateError):
                        lists.transition(data, "demo/z", "watch")
                    self.assertEqual(material(data), before)


@contextmanager
def one_read_error(filename, *, staged=False):
    original = builtins.open
    faults = []

    def guarded(path, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "r")
        if ("r" in mode and isinstance(path, (str, os.PathLike)) and Path(path).name == filename
                and (not staged or Path(path).parent.name == "new") and not faults):
            faults.append(path)
            raise PermissionError("模拟一次读取失败")
        return original(path, *args, **kwargs)

    with patch("builtins.open", side_effect=guarded):
        yield faults


class GuardedState(Project):
    def server(self):
        spec = importlib.util.spec_from_file_location("local_fixture", self.project / "scripts/local_server.py")
        server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)
        self.assertEqual(server.DATA, self.data)
        return server

    def test_unreadable_muted_links_keep_all_previous_entries(self):
        server = self.server()
        path = self.data / "muted_links.json"
        old = ["https://example.org/%d" % i for i in range(145)]
        t.write_json(path, {"links": old})
        before = path.read_bytes()
        with one_read_error(path.name), self.assertRaises(lists.StateError):
            server.mute_url("https://example.org/new")
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(server.mute_url("https://example.org/new"))
        self.assertEqual(read(path)["links"], old + ["https://example.org/new"])

    def test_invalid_persistent_files_block_writes(self):
        server = self.server()
        groups = [
            ("muted_links.json", lambda: server.mute_url("https://example.org/new"), '{"links":{}}'),
            ("watch_state.json", lambda: t.wt.update_after_publication(
                self.rd.WATCH_STATE_FILE, {"repos": {}}, {}, {}, self.day, "batch"), '{"repos":[]}'),
            ("exposure_history.json", lambda: t.ct.record_publication(
                self.data / "exposure_history.json", self.day, "batch", False, {}), '{"publications":[1]}'),
            ("settings.json", lambda: t.ct.set_r2_enabled(self.data, False), '[]'),
        ]
        for name, call, wrong in groups:
            for value in ('{', wrong, 'null'):
                with self.subTest(name=name, value=value):
                    path = self.data / name
                    path.write_text(value, encoding="utf-8")
                    with self.assertRaises(lists.StateError):
                        call()
                    self.assertEqual(path.read_text(encoding="utf-8"), value)

    def check_read_failure(self, name):
        for repo in ("demo/x", "demo/y"):
            lists.transition(self.data, repo, "watch")
        self.ok()
        b = t.snap("2026-11-02", [("demo", "y")])
        self.cache(b)
        before = rt.files(self.data)
        with one_read_error(name, staged=name == "exposure_history.json") as faults:
            code, _, err = self.generate(b)
        self.assertEqual(len(faults), 1)
        self.assertNotEqual(code, 0)
        self.assertIn(name, err)
        self.assertEqual(rt.files(self.data), before)
        self.assertEqual(read(self.rd.RUN_STATUS_FILE)["last_success"]["data_at"], self.snap["fetched_at"])
        self.ok(b)
        self.assertEqual(len(read(self.rd.WATCH_STATE_FILE)["repos"]), 2)
        self.assertEqual(len(read(self.rd.WATCH_STATE_FILE)["pending_review"]), 2)
        self.assertEqual(len(read(self.data / "exposure_history.json")["publications"]), 2)

    def test_backup_result_determines_rollback_even_when_exists_is_unreliable(self):
        target = self.data / "exposure_history.json"
        t.write_json(target, {"publications": []})
        old = target.read_bytes()
        replace, exists = os.replace, Path.exists
        calls = []

        def last_switch_fails(src, dst):
            if Path(dst) == self.data / "run_status.json":
                raise PermissionError("模拟最后一步写入失败")
            return replace(src, dst)

        def transient_missing(path):
            if path == target:
                calls.append(path)
                if len(calls) == 2:
                    return False
            return exists(path)

        with self.rd.publication.batch(self.data) as tx:
            t.write_json(tx.new / target.name, {"publications": [{"date": self.day}]})
            t.write_json(tx.new / "run_status.json", {})
            with patch.object(Path, "exists", transient_missing), \
                    patch.object(os, "replace", side_effect=last_switch_fails), self.assertRaises(OSError):
                tx.commit()
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), old)

    def test_failed_publication_and_failed_rollback_leave_a_retryable_backup(self):
        target = self.data / "exposure_history.json"
        t.write_json(target, {"publications": []})
        before = target.read_bytes()
        pub = self.rd.publication
        replace = os.replace

        def fail_twice(src, dst):
            if Path(dst) == self.data / "run_status.json" or Path(src).name == "restore.tmp":
                raise PermissionError("模拟提交与回滚连续失败")
            return replace(src, dst)

        with self.assertRaises(PermissionError), pub.batch(self.data) as tx:
            t.write_json(tx.new / target.name, {"publications": [{"date": self.day}]})
            t.write_json(tx.new / "run_status.json", {})
            with patch.object(os, "replace", side_effect=fail_twice):
                tx.commit()
        self.assertTrue((tx.work / "pending.json").is_file())
        self.assertEqual((tx.work / "old" / target.name).read_bytes(), before)
        self.assertTrue(pub.recover(self.data))
        self.assertEqual(target.read_bytes(), before)
        self.assertFalse(pub.recover(self.data))
        self.assertFalse(tx.work.exists())

    def test_hidden_pending_journal_cannot_be_discarded_as_an_empty_workspace(self):
        target = self.data / "exposure_history.json"
        tx = self.rd.publication.Batch(self.data, False)
        t.write_json(tx.work / "old" / target.name, {"publications": []})
        t.write_json(tx.work / "pending.json", [[target.name, True]])
        t.write_json(target, {"publications": [{"date": self.day}]})
        exists = Path.exists

        def transient_missing(path):
            return False if path == tx.work / "pending.json" else exists(path)

        with patch.object(Path, "exists", transient_missing):
            self.assertTrue(self.rd.publication.recover(self.data))
        self.assertEqual(read(target), {"publications": []})

    def test_transient_missing_metadata_must_not_erase_exposure_history(self):
        self.ok()
        second = t.snap("2026-11-02", [("demo", "y")])
        self.cache(second)
        path = self.data / "exposure_history.json"
        first = read(path)["publications"][0]
        stat = Path.stat
        faults = []

        def transient_missing(source, *args, **kwargs):
            if source == path and not faults:
                faults.append(source)
                raise FileNotFoundError("模拟一次文件元数据查询失败")
            return stat(source, *args, **kwargs)

        with patch.object(Path, "stat", transient_missing):
            code, _, _ = self.generate(second)
        self.assertEqual(read(path)["publications"][0], first)
        if code:
            self.ok(second)
        self.assertEqual([p["date"] for p in read(path)["publications"]], [self.day, "2026-11-02"])

    def test_transient_open_missing_is_not_an_empty_list(self):
        path = self.data / "muted_links.json"
        t.write_json(path, {"links": ["https://example.org/old"]})
        before = path.read_bytes()
        server = self.server()
        real_open = builtins.open

        def false_missing(name, *args, **kwargs):
            if name == path:
                raise FileNotFoundError("模拟文件存在但本次无法打开")
            return real_open(name, *args, **kwargs)

        with patch("builtins.open", side_effect=false_missing), self.assertRaises(lists.StateError):
            server.mute_url("https://example.org/new")
        self.assertEqual(path.read_bytes(), before)

    def test_latest_valid_read_error_cannot_discard_earlier_days(self):
        self.ok()
        self.ok(None, "--offline")
        path = self.data / "exposure_latest.json"
        before = rt.files(self.data)
        with one_read_error(path.name, staged=True) as faults:
            code, _, err = self.generate(None, "--offline")
        self.assertEqual(len(faults), 1)
        self.assertNotEqual(code, 0)
        self.assertIn(path.name, err)
        self.assertEqual(rt.files(self.data), before)
        self.ok(None, "--offline")
        self.assertEqual(len(read(path)["publications"]), 1)

    def test_reject_corrupt_nested_personal_records(self):
        bad = [
            ("settings.json", {"r2_refill": "false"},
             lambda: t.ct.set_r2_enabled(self.data, True)),
            ("watch_state.json", {"repos": {"demo/x": {"last_success_check_at": []}}},
             lambda: t.wt.update_after_publication(self.rd.WATCH_STATE_FILE, {"repos": {}}, {}, {}, self.day, "B")),
            ("exposure_history.json", {"publications": [{"date": self.day, "modules": {"hn": [42]}}]},
             lambda: t.ct.record_publication(self.data / "exposure_history.json", "2026-11-02", "B", False, {})),
            ("exposure_latest.json", {"publications": [{"date": self.day, "modules": {}, "valid": "true"}]},
             lambda: t.ct.load_exposure_history(self.data / "exposure_history.json")),
        ]
        for name, doc, call in bad:
            with self.subTest(name=name):
                path = self.data / name
                t.write_json(path, doc)
                try:
                    with self.assertRaises(lists.StateError):
                        call()
                    self.assertEqual(read(path), doc)
                finally:
                    path.unlink(missing_ok=True)

    def test_tracking_read_error_aborts_publish_and_retries(self):
        self.check_read_failure("watch_state.json")

    def test_exposure_read_error_aborts_publish_and_retries(self):
        self.check_read_failure("exposure_history.json")


class CommitResume(Project):
    start = "2026-10-01T00:00:00Z"
    end = "2026-11-01T01:02:03Z"

    def setUp(self):
        super().setUp()
        self.watch = {"repos": {"demo/x": {"since": self.start}}}
        t.write_json(self.data / "watchlist.json", self.watch)
        self.now = self.end
        clock = t.wt.utc_now_iso
        mocked = patch.object(t.wt, "utc_now_iso", side_effect=lambda now=None: self.now if now is None else clock(now))
        mocked.start()
        self.addCleanup(mocked.stop)
        self.calls = []
        self.count = 620
        self.fail_page = None
        self.repeat = False

    def api(self, path, params=None, timeout=15):
        if not path.endswith("/commits"):
            return t.generic_api(path, params)
        page = params["page"]
        self.calls.append((page, params["since"], params["until"]))
        if page == self.fail_page:
            raise TimeoutError("模拟中断")
        # 截止时间之后又发生一笔，不能混入补查结果。
        total = self.count if params["until"] == self.end else 1
        offset = (page - 1) * 100
        ids = list(range(offset, min(total, offset + 100)))
        if self.repeat and page == 6:
            ids[0] = 499
        result = self.rd._CommitPage([{"sha": str(i), "commit": {"message": "message %d" % i}}
                                      for i in ids])
        result.more = offset + len(ids) < total
        return result

    def publish(self, day, present=True):
        self.rd = t.load_rd(self.project)
        self.calls.clear()
        snap = t.snap(day, [("demo", "x" if present else "y")])
        self.cache(snap)
        code, _, error = t.run_main(self.rd, self.project, [snap], self.args, self.api)
        self.assertEqual(code, 0, error)
        return read(self.rd.WATCH_FACTS_FILE)["repos"].get("demo/x")

    def test_501_and_620_resume_without_advancing_past_the_window(self):
        for count in (501, 620):
            with self.subTest(total=count):
                path = self.temp / ("facts-%d.json" % count)
                self.count, self.now = count, self.end
                with patch.object(self.rd, "_api_get", side_effect=self.api):
                    first = self.rd.collect_watch_facts(self.watch, self.snap, {}, self.day, output=path)["demo/x"]
                    self.assertEqual((first["commits"], first["check_verified"]), (500, False))
                    self.now = "2026-11-02T00:00:00Z"
                    self.calls.clear()
                    second = self.rd.collect_watch_facts(self.watch, self.snap, {}, self.day, output=path)["demo/x"]
                self.assertEqual(self.calls, [(p, self.start, self.end) for p in range(6, 7 if count == 501 else 8)])
                self.assertEqual((second["commits"], second["check_verified"]), (count, True))
                self.assertEqual(second["commit_titles"], first["commit_titles"])

    def test_saved_progress_survives_absence_restart_and_missing_cache(self):
        first = self.publish(self.day)
        self.assertEqual(len(self.calls), 5)
        self.assertFalse(first["check_verified"])
        self.assertNotIn("last_success_check_at", read(self.rd.WATCH_STATE_FILE)["repos"]["demo/x"])
        self.publish("2026-11-02", present=False)
        self.rd.WATCH_FACTS_FILE.unlink()
        self.now = "2026-11-03T03:00:00Z"
        second = self.publish("2026-11-03")
        self.assertEqual(self.calls, [(6, self.start, self.end), (7, self.start, self.end)])
        self.assertTrue(second["check_verified"])
        self.assertEqual(second["commits"], 620)
        self.assertEqual(read(self.rd.WATCH_STATE_FILE)["repos"]["demo/x"]["last_success_check_at"], self.end)
        self.assertIn("提交核实至 " + self.end, (self.data / "latest.html").read_text(encoding="utf-8"))
        self.now = "2026-11-04T03:00:00Z"
        third = self.publish("2026-11-04")
        self.assertEqual(self.calls, [(1, self.end, self.now)])
        self.assertEqual(third["commits"], 1)

    def test_malformed_page_cannot_advance_or_invent_commit_ids(self):
        def broken(path, params=None, timeout=15):
            if path.endswith("/commits") and params["page"] == 2:
                return [{"sha": "100", "commit": {"message": "ok"}}, {"commit": {"message": "no id"}}]
            return self.api(path, params)
        with patch.object(self.rd, "_api_get", side_effect=broken):
            fact = self.rd.collect_watch_facts(self.watch, self.snap, {}, self.day)["demo/x"]
        self.assertFalse(fact["check_verified"])
        self.assertEqual(fact["commits"], 100)
        self.assertEqual(fact["commit_cursor"]["next_page"], 2)
        self.calls.clear()
        with patch.object(self.rd, "_api_get", side_effect=self.api):
            next_fact = self.rd.collect_watch_facts(self.watch, self.snap, {}, self.day)["demo/x"]
        self.assertEqual([v[0] for v in self.calls], [2, 3, 4, 5, 6])
        self.assertEqual(next_fact["commits"], 600)

    def test_first_check_before_utc_midnight_has_a_resumable_window(self):
        self.end = self.now = "2026-10-31T17:30:00Z"
        self.snap["fetched_at"] = self.day + "T01:20:00+08:00"
        watch = {"repos": {"demo/x": {"since": self.day}}}
        with patch.object(self.rd, "_api_get", side_effect=self.api):
            fact = self.rd.collect_watch_facts(watch, self.snap, {}, self.day)["demo/x"]
            self.assertTrue(t.wt.valid_cursor(fact["commit_cursor"]))
            self.assertEqual(self.calls[0][1], "2026-10-31T16:00:00Z")
            self.now = "2026-11-01T01:00:00Z"
            self.calls.clear()
            verified = self.rd.collect_watch_facts(watch, self.snap, {}, self.day)["demo/x"]
        self.assertEqual([v[0] for v in self.calls], [6, 7])
        self.assertTrue(verified["check_verified"])
        self.assertFalse(verified["evidence"]["has_changes"])
        self.assertEqual(verified["baseline_date"], self.day)

    def test_corrupt_fact_cache_cannot_block_resume_from_published_state(self):
        first = self.publish(self.day)
        self.assertFalse(first["check_verified"])
        cache = read(self.rd.WATCH_FACTS_FILE)
        cache["repos"]["demo/x"]["commit_cursor"] = {"not_a_cursor": True}
        t.write_json(self.rd.WATCH_FACTS_FILE, cache)
        self.ok(None, "--offline")
        html = (self.data / "latest.html").read_text(encoding="utf-8")
        self.assertIn("待续查第 6 页", html)
        self.assertIn("至少 500", html)
        self.now = "2026-11-02T00:00:00Z"
        self.assertEqual(self.publish("2026-11-02")["commits"], 620)
        self.assertEqual([v[0] for v in self.calls], [6, 7])

    def test_commit_progress_survives_release_and_metadata_fetch_failures(self):
        self.publish(self.day)
        self.calls.clear()
        def no_release(path, params=None, timeout=15):
            if path.endswith("/releases/latest"):
                raise TimeoutError("版本超时")
            return self.api(path, params)
        def collect(api):
            with patch.object(self.rd, "_api_get", side_effect=api):
                return self.rd.collect_watch_facts(self.watch, self.snap, {}, self.day)["demo/x"]
        unavailable = collect(lambda *args, **kwargs: None)
        self.assertFalse(unavailable["check_verified"])
        self.assertEqual(unavailable["commits"], 500)
        self.assertIn("至少 500", unavailable["evidence"]["summary"])
        waiting = collect(no_release)
        self.assertFalse(waiting["check_verified"])
        self.assertTrue(waiting["commit_cursor"]["complete"])
        self.assertEqual(waiting["commits"], 620)
        self.assertEqual([v[0] for v in self.calls], [6, 7])
        t.wt.update_after_publication(self.rd.WATCH_STATE_FILE, self.watch, {"demo/x": waiting},
                                      {"demo/x": ["日榜"]}, self.day, self.snap["fetched_at"])
        self.calls.clear()
        self.assertTrue(collect(self.api)["check_verified"])
        self.assertEqual(self.calls, [])

    def test_page_error_keeps_ids_and_does_not_double_count_overlaps(self):
        self.fail_page = 3
        first = self.publish(self.day)
        self.assertEqual(first["commits"], 200)
        self.fail_page, self.repeat = None, True
        self.now = "2026-11-02T03:00:00Z"
        second = self.publish("2026-11-02")
        self.assertEqual([v[0] for v in self.calls], [3, 4, 5, 6, 7])
        self.assertEqual(second["commits"], 619)
        self.assertTrue(second["check_verified"])

    def test_budget_is_per_run_and_failed_publication_does_not_skip_pages(self):
        self.count = 1220
        self.publish(self.day)
        previous = self.rd.WATCH_STATE_FILE.read_bytes()
        b = t.snap("2026-11-02", [("demo", "x")])
        self.cache(b)
        with patch.object(self.rd, "build_report", side_effect=OSError("模拟失败")):
            code, _, _ = t.run_main(self.rd, self.project, [b], self.args, self.api)
        self.assertNotEqual(code, 0)
        self.assertEqual(previous, self.rd.WATCH_STATE_FILE.read_bytes())
        second = self.publish("2026-11-02")
        self.assertEqual([p[0] for p in self.calls], [6, 7, 8, 9, 10])
        self.assertEqual((second["commits"], second["check_verified"]), (1000, False))
        third = self.publish("2026-11-03")
        self.assertEqual([p[0] for p in self.calls], [11, 12, 13])
        self.assertEqual((third["commits"], third["check_verified"]), (1220, True))


class ReleaseResume(Project):
    """跨日补查只能核实冻结终点以内的版本。"""

    def setUp(self):
        super().setUp()
        self.watch = {"repos": {"demo/x": {"since": self.day}}}
        t.write_json(self.data / "watchlist.json", self.watch)
        self.end = "2026-11-01T08:00:00Z"
        self.latest = None
        self.requests = []

    def api(self, path, params=None, timeout=15):
        self.requests.append(path)
        if path.endswith("/releases/latest"):
            return self.latest
        if path.endswith("/commits"):
            count = 620 if params["until"] == self.end else 0
            start = (params["page"] - 1) * 100
            rows = self.rd._CommitPage([{"sha": str(i), "commit": {"message": str(i)}}
                                        for i in range(start, min(count, start + 100))])
            rows.more = start + len(rows) < count
            return rows
        return t.generic_api(path, params)

    def publish(self, day, *, offline=False):
        self.rd = t.load_rd(self.project)
        self.requests.clear()
        snap = t.snap(day, [("demo", "x")])
        if not offline:
            self.cache(snap)
        clock = t.wt.utc_now_iso
        with patch.object(t.wt, "utc_now_iso", side_effect=lambda now=None: (
                day + "T08:00:00Z" if now is None else clock(now))):
            args = self.args + (["--offline"] if offline else [])
            code, _, err = t.run_main(self.rd, self.project, [snap], args, self.api)
        self.assertEqual(code, 0, err)
        return read(self.rd.WATCH_FACTS_FILE)["repos"]["demo/x"]

    def initial_resume(self):
        first = self.publish(self.day)
        self.assertEqual((first["commits"], first["check_verified"]), (500, False))
        self.latest = {"id": 2, "tag_name": "v2", "published_at": "2026-11-02T00:00:00Z"}
        second = self.publish("2026-11-03")
        self.assertEqual((second["commits"], second["commits_until_at"]), (620, self.end))
        self.assertTrue(second["check_verified"])
        return second

    def test_release_after_first_window_is_reported_once_after_redraw(self):
        baseline = self.initial_resume()
        self.assertFalse(baseline["evidence"]["release_new"])
        self.assertFalse(baseline["evidence"]["has_changes"])
        self.assertEqual(self.publish("2026-11-03", offline=True), baseline)
        self.assertFalse(self.requests)
        next_fact = self.publish("2026-11-04")
        self.assertTrue(next_fact["evidence"]["release_new"])
        self.assertTrue(next_fact["evidence"]["has_changes"])
        self.assertEqual(next_fact["commits"], 0)
        self.assertIn("新版本 v2", (self.data / "latest.html").read_text("utf-8"))
        self.assertEqual(self.publish("2026-11-04"), next_fact)
        self.assertFalse(self.requests)
        self.assertFalse(self.publish("2026-11-05")["evidence"]["has_changes"])

    def test_newer_latest_cannot_hide_observed_release_when_cache_missing(self):
        self.initial_resume()
        self.rd.WATCH_FACTS_FILE.unlink()
        self.latest = {"id": 3, "tag_name": "v3", "published_at": "2026-11-04T02:00:00Z"}
        current = self.publish("2026-11-04")
        summary = current["evidence"]["summary"]
        self.assertIn("v2", summary)
        self.assertIn("v3", summary)
        self.assertEqual(current["release"]["tag"], "v3")
        self.assertEqual(self.requests.count("/repos/demo/x/releases/latest"), 1)
        self.assertFalse(self.publish("2026-11-05")["evidence"]["has_changes"])

    def test_existing_baseline_does_not_announce_future_release_in_old_window(self):
        self.watch["repos"]["demo/x"]["since"] = "2026-10-01"
        t.write_json(self.data / "watchlist.json", self.watch)
        previous = self.initial_resume()
        self.assertFalse(previous["evidence"]["release_in_window"])
        self.assertFalse(previous["evidence"]["release_new"])
        self.assertNotIn("v2", previous["evidence"]["summary"])
        self.assertTrue(self.publish("2026-11-04")["evidence"]["release_new"])

    def test_release_without_a_verifiable_time_cannot_advance_the_window(self):
        facts = {"checked_at": self.end}
        ev = self.rd._watch_evidence(facts, {"_ok": True}, "ok", {"id": 2, "tag_name": "v2"},
                                     "ok", [], "2026-10-01T00:00:00Z", None, False)
        self.assertFalse(ev["verified"])
        self.assertFalse(ev["release_new"])
        self.assertEqual(ev["release_status"], "failed")

    def test_release_failure_cannot_consume_pending_versions(self):
        self.initial_resume()
        self.latest = {"id": 3, "tag_name": "v3", "published_at": "not-a-time"}
        failure = self.publish("2026-11-04")
        self.assertFalse(failure["check_verified"])
        self.assertFalse(failure["evidence"]["release_new"])
        self.latest["published_at"] = "2026-11-04T02:00:00Z"
        retry = self.publish("2026-11-05")
        self.assertTrue(retry["check_verified"])
        self.assertIn("v2", retry["evidence"]["summary"])
        self.assertIn("v3", retry["evidence"]["summary"])
        self.assertFalse(self.publish("2026-11-06")["evidence"]["release_new"])

    def test_contradictory_old_cache_cannot_reclassify_an_existing_release(self):
        day = "2026-11-03T08:00:00Z"
        published = "2026-11-02T00:00:00Z"
        state = {"repos": {"demo/x": {"last_success_check_batch": day, "last_success_check_at": self.end,
                                     "last_release_id": 2, "last_release_tag": "v2",
                                     "last_release_published_at": published}}}
        fact = {"schema": 3, "batch_id": day, "commits_until_at": self.end, "checked_at": day,
                "check_verified": True, "first_baseline": False, "evidence": {
                    "verified": True, "first_baseline": True, "release_new": False, "has_changes": False,
                    "commits_complete": True, "release_status": "ok", "latest_release_id": 2,
                    "latest_release_tag": "v2", "latest_release_published_at": published}}
        t.wt.retain_incomplete_windows(state, {"schema": 3, "batch_id": day, "repos": {"demo/x": fact}})
        self.assertEqual(state["repos"]["demo/x"].get("last_release_id"), 2)
        self.assertNotIn("pending_releases", state["repos"]["demo/x"])

    def test_release_exactly_at_upper_bound_is_included_in_first_baseline(self):
        self.latest = {"id": 1, "tag_name": "v1", "published_at": self.end}
        self.publish(self.day)
        self.latest = {"id": 2, "tag_name": "v2", "published_at": "2026-11-02T00:00:00Z"}
        second = self.publish("2026-11-03")
        self.assertEqual(second["evidence"]["latest_release_id"], 1)
        self.assertFalse(second["evidence"]["release_new"])
        current = self.publish("2026-11-04")
        self.assertNotIn("v1", current["evidence"]["summary"])
        self.assertIn("v2", current["evidence"]["summary"])

    def test_legacy_first_baseline_can_recover_proven_overrun(self):
        self.initial_resume()
        # 上一版已把未落入首个窗口的 v2 写成“看过”。移除所有新字段，重建旧格式。
        state = read(self.rd.WATCH_STATE_FILE)
        rec = state["repos"]["demo/x"]
        rec.pop("pending_releases", None)
        rec.update(last_release_id=2, last_release_tag="v2",
                   last_release_published_at=self.latest["published_at"])
        t.write_json(self.rd.WATCH_STATE_FILE, state)
        facts = read(self.rd.WATCH_FACTS_FILE)
        old = facts["repos"]["demo/x"]
        old.pop("pending_releases", None)
        old["release"] = {"id": 2, "tag": "v2", "published_at": self.latest["published_at"]}
        old["evidence"].update(latest_release_id=2, latest_release_tag="v2",
                               latest_release_published_at=self.latest["published_at"])
        t.write_json(self.rd.WATCH_FACTS_FILE, facts)
        redrawn = self.publish("2026-11-03", offline=True)
        self.assertFalse(redrawn["evidence"]["has_changes"])
        self.assertFalse(self.requests)
        self.assertTrue(self.publish("2026-11-04")["evidence"]["release_new"])
        self.assertFalse(self.publish("2026-11-05")["evidence"]["release_new"])


class WatchBoundaries(Project):
    """关注起点按原始快照时区计算，缓存不能越过实际查到的页码。"""
    key = "demo/x"
    early = "2026-11-01T01:00:00+08:00"
    midnight = "2026-10-31T16:00:00Z"
    first_end = "2026-11-01T04:00:00Z"
    early_utc = "2026-10-31T17:00:00Z"

    def setUp(self):
        super().setUp()
        self.event = "2026-10-31T21:00:00Z"  # 北京时间 11/1 05:00
        self.total = 1
        self.pages = []
        self.meta_failed = False
        self.commits_failed = False
        self.withdrawn = False

    def api(self, path, params=None, timeout=15):
        if self.meta_failed:
            raise TimeoutError("模拟首次元数据查询失败")
        if path.endswith("/releases/latest"):
            if self.withdrawn:
                return None
            return {"id": 7, "tag_name": "v7", "published_at": self.event} if self.now >= self.event else None
        if not path.endswith("/commits"):
            return t.generic_api(path, params)
        self.pages.append((params["page"], params["since"], params["until"]))
        if self.commits_failed:
            raise TimeoutError("模拟查询提交时超时")
        count = self.total if params["since"] < self.event <= params["until"] else 0
        start = (params["page"] - 1) * 100
        page = self.rd._CommitPage([{"sha": str(j), "commit": {"message": "change"}}
                                    for j in range(start, min(count, start + 100))])
        page.more = start + len(page) < count
        return page

    def publish(self, n, *, early=False, offline=False, present=True, afternoon=None, stars=1000):
        self.rd = t.load_rd(self.project)
        self.pages.clear()
        self.now = self.early_utc if early else "2026-11-%02dT04:00:00Z" % n
        stamp = self.early if early else "2026-11-%02dT12:00:00+08:00" % n
        args = self.args + (["--offline"] if offline else [])
        if afternoon:
            self.now = self.day + "T08:00:00Z"
            if afternoon == "retry":
                class Frozen(self.rd.datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return cls(2026, 11, 1, 16, tzinfo=tz)
                self.rd.datetime = Frozen
                args += ["--no-fetch"]
            else:
                stamp = self.day + "T16:00:00+08:00"
        snap = t.snap(stamp[:10], [("demo", "x" if present else "y", stars)])
        snap["fetched_at"] = stamp
        if not offline:
            self.cache(snap)
        clock = t.wt.utc_now_iso
        with patch.object(t.wt, "utc_now_iso", side_effect=lambda dt=None: (
                self.now if dt is None else clock(dt))):
            rc, _, err = t.run_main(self.rd, self.project, [snap], args, self.api)
        self.assertEqual(rc, 0, err)
        return tuple(read(path)["repos"].get(self.key, {}) for path in
                     (self.rd.WATCH_FACTS_FILE, self.rd.WATCH_STATE_FILE))

    def test_first_offline_watch_keeps_local_midnight_and_reports_early_update_once(self):
        self.publish(1, early=True)
        lists.transition(self.data, self.key, "watch", now=self.early)
        first, state = self.publish(1, early=True, offline=True)
        self.assertFalse(first["check_verified"])
        self.assertEqual(first["baseline_at"], self.midnight)
        self.assertEqual(state.get("tracking_since_at"), self.midnight)
        self.publish(1, early=True, offline=True)
        current, _ = self.publish(2)
        self.assertEqual(self.pages[0][1], self.early_utc)
        self.assertEqual(current["commits"], 1)
        self.assertTrue(current["evidence"]["release_new"])
        repeated, _ = self.publish(3)
        self.assertFalse(repeated["evidence"]["has_changes"])

    def test_missing_metadata_and_absent_day_cannot_move_or_reset_first_start(self):
        lists.transition(self.data, self.key, "watch", now=self.early)
        self.meta_failed = True
        previous, _ = self.publish(1, early=True)
        self.assertFalse(previous["check_verified"])
        self.meta_failed = False
        self.publish(2, present=False)
        current, _ = self.publish(3)
        self.assertEqual(current["baseline_at"], self.early_utc)
        self.assertEqual((current["commits"], current["evidence"]["release_new"]), (1, True))

    def test_old_day_only_start_uses_original_snapshot_offset(self):
        lists.transition(self.data, self.key, "watch", now=self.early)
        self.meta_failed = True
        self.publish(1, early=True)
        self.meta_failed = False
        old = read(self.rd.WATCH_STATE_FILE)
        old["repos"][self.key].pop("tracking_since_at", None)
        old["repos"][self.key].pop("first_observed_at", None)
        t.write_json(self.rd.WATCH_STATE_FILE, old)
        self.rd.WATCH_FACTS_FILE.unlink()
        current, _ = self.publish(2)
        self.assertEqual(current["baseline_at"], self.midnight)
        self.assertEqual(current["commits"], 1)
        self.assertIn("精确", current["evidence"]["summary"])

    def check_retry(self, mode, *, before=False, meta_failed=False):
        self.publish(1)
        lists.transition(self.data, self.key, "watch", now=self.day + "T12:00:00+08:00")
        self.meta_failed = meta_failed
        first, _ = self.publish(1, offline=not meta_failed)
        self.assertFalse(first["check_verified"])
        self.meta_failed = False
        self.event = self.day + ("T02:00:00Z" if before else "T06:00:00Z")
        current, state = self.publish(1, afternoon=mode)
        self.assertEqual(current["commits"], int(not before))
        self.assertTrue(current["check_verified"])
        self.assertEqual(current["evidence"]["release_new"], not before)
        self.assertEqual(current["evidence"]["has_changes"], not before)
        self.assertEqual(self.pages, [(1, self.first_end, self.day + "T08:00:00Z")])
        self.assertEqual(state.get("first_observed_at"), self.first_end)
        self.assertEqual(state["tracking_since_at"], self.midnight)
        self.assertEqual(state["last_success_check_at"], self.day + "T08:00:00Z")
        self.assertEqual(self.publish(1, offline=True, afternoon=mode)[0], current)
        self.assertFalse(self.pages)
        following, _ = self.publish(2)
        self.assertFalse(following["evidence"]["has_changes"])

    def test_same_batch_online_retry_reports_only_changes_after_first_observation(self):
        self.check_retry("retry")

    def test_fresh_batch_reports_only_changes_after_first_observation(self):
        self.check_retry("fresh")

    def test_same_batch_metadata_retry_excludes_pre_watch_changes(self):
        self.check_retry("retry", before=True, meta_failed=True)

    def test_fresh_batch_excludes_pre_watch_changes(self):
        self.check_retry("fresh", before=True)

    def test_prior_board_appearance_is_not_the_start_of_a_new_watch(self):
        old = t.snap("2026-10-31", [("demo", "x")])
        self.cache(old)
        self.ok(old)
        self.check_retry("retry", before=True)

    def test_intraday_release_replaces_evidence_but_not_the_authored_text(self):
        lists.transition(self.data, self.key, "watch", now=self.day)
        self.publish(1, early=True, stars=100)
        self.publish(1, stars=250)
        lists.update_watch_notes(self.data, self.key, {"changes": "只更新到 v7。", "changes_date": self.day})
        self.publish(1, offline=True)
        page = self.data / "latest.html"
        self.assertIn("只更新到 v7。", page.read_text("utf8"))
        original = self.api
        self.api = lambda path, params=None, timeout=15: (
            {"id": 8, "tag_name": "v8", "published_at": self.day + "T06:00:00Z"}
            if path.endswith("/releases/latest") else original(path, params, timeout))
        fact, _ = self.publish(1, afternoon="fresh", stars=240)
        self.assertEqual((fact["last_board_seen"], fact["gap"], fact["star_delta"]), (self.day, 0, -10))
        self.assertIn("新版本 v8", page.read_text("utf8"))
        self.assertNotIn("只更新到 v7。", page.read_text("utf8"))
        self.assertIn("有可核实变化但更新说明待补", read(self.rd.WATCH_STATE_FILE)["pending_review"][self.key]["reasons"])
        self.assertEqual(read(self.data / "watchlist.json")["repos"][self.key]["changes"], "只更新到 v7。")

    def test_old_unverified_first_fact_recovers_checked_at_even_on_same_batch(self):
        self.publish(1)
        lists.transition(self.data, self.key, "watch", now=self.day)
        self.publish(1, offline=True)
        old = read(self.rd.WATCH_STATE_FILE)
        old["repos"][self.key].pop("first_observed_at", None)
        t.write_json(self.rd.WATCH_STATE_FILE, old)
        self.event = self.day + "T06:00:00Z"
        current, state = self.publish(1, afternoon="retry")
        self.assertEqual(current["baseline_at"], self.first_end)
        self.assertEqual(state["first_observed_at"], self.first_end)
        self.assertTrue(current["evidence"]["release_new"])

    def test_first_observation_survives_retry_incomplete_pages_absence_and_lost_cache(self):
        self.publish(1)
        lists.transition(self.data, self.key, "watch", now=self.day)
        self.meta_failed = True
        self.publish(1)
        self.meta_failed = False
        self.event = self.day + "T06:00:00Z"
        self.total = 620
        partial, state = self.publish(1, afternoon="retry")
        self.assertFalse(partial["check_verified"])
        self.assertEqual(state["commit_cursor"]["since"], self.first_end)
        self.assertEqual(partial["commits"], 500)
        self.publish(2, present=False)
        self.rd.WATCH_FACTS_FILE.unlink()
        current, state = self.publish(3)
        self.assertEqual([p[0] for p in self.pages], [6, 7])
        self.assertEqual(current["commits"], 620)
        self.assertTrue(current["evidence"]["release_new"])
        self.assertEqual(state["last_success_check_at"], self.day + "T08:00:00Z")
        self.assertFalse(self.publish(4)[0]["evidence"]["has_changes"])

    def test_withdrawn_release_is_only_historical_after_failed_commits(self):
        lists.transition(self.data, self.key, "watch", now=self.day)
        self.publish(1)
        self.commits_failed = True
        self.publish(2)
        self.withdrawn = True
        self.commits_failed = False
        current, state = self.publish(3)
        self.assertTrue(current["check_verified"])
        self.assertEqual(current["evidence"]["release_status"], "no_release")
        self.assertNotIn("release", current)
        self.assertIsNone(current["evidence"]["latest_release_id"])
        self.assertIsNone(state.get("last_release_id"))
        self.assertEqual(self.publish(3, offline=True)[0], current)
        html = (self.data / "latest.html").read_text("utf-8")
        self.assertNotIn("最新版本 v7", html)
        self.assertIn("曾见 v7", html)
        self.assertIn("当前无正式版本", html)

    def test_pending_withdrawal_preserves_commits_from_post_observation_retry(self):
        self.publish(1)
        lists.transition(self.data, self.key, "watch", now=self.day)
        self.publish(1, offline=True)
        self.event = self.day + "T06:00:00Z"
        self.total = 620
        partial, _ = self.publish(1, afternoon="retry")
        self.assertEqual(partial["commits"], 500)
        self.withdrawn = True
        current, state = self.publish(2)
        self.assertEqual([page[0] for page in self.pages], [6, 7])
        self.assertTrue(current["evidence"]["has_changes"])
        self.assertFalse(current["evidence"]["release_new"])
        self.assertIn("620 次提交", current["evidence"]["summary"])
        self.assertIn("曾见 v7", current["evidence"]["summary"])
        self.assertIsNone(state["last_release_id"])
        self.assertFalse(self.publish(3)[0]["evidence"]["has_changes"])

    def test_old_verified_no_release_cache_does_not_republish_a_withdrawn_version(self):
        lists.transition(self.data, self.key, "watch", now=self.day)
        self.withdrawn = True
        self.publish(1)
        self.publish(2)
        doc = read(self.rd.WATCH_FACTS_FILE)
        row = doc["repos"][self.key]
        published = self.day + "T06:00:00Z"
        row["release"] = {"id": 7, "tag": "v7", "published_at": published, "at": published}
        row["evidence"].update(latest_release_id=7, latest_release_tag="v7",
                               latest_release_published_at=published,
                               release_new=True, release_in_window=True, has_changes=True,
                               summary="自上次成功核实起核实到：新版本 v7。")
        old = read(self.rd.WATCH_STATE_FILE)
        old["repos"][self.key].update(last_release_id=7, last_release_tag="v7",
                                     last_release_published_at=published)
        t.write_json(self.rd.WATCH_STATE_FILE, old)
        t.write_json(self.rd.WATCH_FACTS_FILE, doc)
        current, state = self.publish(2, offline=True)
        self.assertTrue(current["check_verified"])
        self.assertIsNone(state["last_release_id"])
        self.assertFalse(current["evidence"]["has_changes"])
        self.assertIn("曾见 v7", current["evidence"]["summary"])
        self.assertNotIn("新版本 v7", (self.data / "latest.html").read_text("utf-8"))
        self.assertEqual(self.publish(2, offline=True)[0], current)

    def test_withdrawn_pending_release_cannot_be_announced_as_current(self):
        self.event = "2026-11-02T01:00:00Z"
        lists.transition(self.data, self.key, "watch", now=self.day)
        self.publish(1)
        self.total = 0
        self.commits_failed = True
        self.publish(2)
        self.withdrawn = True
        self.commits_failed = False
        current, state = self.publish(3)
        self.assertFalse(current["evidence"]["release_new"])
        self.assertFalse(current["evidence"]["has_changes"])
        self.assertNotIn("pending_releases", state)
        self.assertIn("曾见 v7", current["evidence"]["summary"])
        self.assertNotIn("新版本 v7", (self.data / "latest.html").read_text("utf-8"))

    def test_last_observed_release_cannot_replace_current_rollback_target(self):
        lists.transition(self.data, self.key, "watch", now=self.day)
        self.publish(1)
        self.commits_failed = True
        self.publish(2)
        self.commits_failed = False
        api = self.api
        self.api = lambda path, *a, **kw: (
            {"id": 6, "tag_name": "v6", "published_at": "2026-10-30T00:00:00Z"}
            if path.endswith("/releases/latest") else api(path, *a, **kw))
        current, state = self.publish(3)
        self.assertEqual(current["release"]["tag"], "v6")
        self.assertEqual(state["last_release_id"], 6)
        self.assertNotIn("最新版本 v7", (self.data / "latest.html").read_text("utf-8"))

    def test_date_only_watch_and_prior_appearance_use_snapshot_timezone(self):
        watch = {"repos": {self.key: {"since": self.day}}}
        later = t.snap("2026-11-02", [("demo", "x")])
        self.now = "2026-11-02T05:00:00Z"
        old = t.snap(self.day, [("demo", "x")])
        old["fetched_at"] = self.day + "T01:00:00+05:30"
        for history, expected in (({}, self.midnight), ({self.day: old}, "2026-10-31T18:30:00Z")):
            with self.subTest(start=expected), patch.object(self.rd, "_api_get", side_effect=self.api):
                current = self.rd.collect_watch_facts(watch, later, history, "2026-11-02",
                                                      output=self.temp / ("facts-%d.json" % len(history)))[self.key]
                self.assertEqual(current["baseline_at"], expected)
                self.assertEqual(current["commits"], 1)

    def test_watch_history_and_current_keys_preserve_watchlist_capitalization(self):
        key = "Demo/X"
        watch = {"repos": {key: {"since": self.day}}}
        history = {self.day: t.snap(self.day, [("demo", "x")])}
        exposure = {"publications": [{"date": "2026-11-02", "modules": {"hot": ["DEMO/x"]}}]}
        self.now = "2026-11-03T05:00:00Z"
        for on_board in (True, False):
            with self.subTest(on_board=on_board), patch.object(self.rd, "_api_get", side_effect=self.api), \
                    patch.object(self.rd.candidate_trial, "load_exposure_history", return_value=exposure):
                current = t.snap("2026-11-03", [("demo", "x" if on_board else "y")])
                facts = self.rd.collect_watch_facts(watch, current, history, "2026-11-03",
                                                    extra_keys=[] if on_board else ["demo/X"],
                                                    output=self.temp / ("mixed-%s.json" % on_board))
                self.assertEqual(list(facts), [key])
                self.assertEqual(facts[key]["repo"], key)
                self.assertEqual(facts[key]["last_board_seen"], self.day)
                self.assertEqual(facts[key]["last_appeared"], "2026-11-02")

    def partial(self):
        lists.transition(self.data, self.key, "watch", now=self.day)
        self.event = "2026-11-01T06:00:00Z"
        self.total = 620
        first, _ = self.publish(1)
        partial, state = self.publish(2)
        self.assertEqual(partial["commits"], 500)
        self.assertEqual(state["commit_cursor"]["next_page"], 6)
        return first, partial, state

    def test_contradictory_flags_never_advance_500_to_complete_or_lose_next_page(self):
        _, partial, state = self.partial()
        cache = read(self.rd.WATCH_FACTS_FILE)
        cache["repos"][self.key]["check_verified"] = True
        t.write_json(self.rd.WATCH_FACTS_FILE, cache)
        redraw, after = self.publish(2, offline=True)
        self.assertFalse(redraw["check_verified"])
        self.assertFalse(redraw["evidence"]["verified"])
        self.assertEqual(after["last_success_check_at"], self.first_end)
        self.assertEqual(after["commit_cursor"], state["commit_cursor"])
        current, after = self.publish(3)
        self.assertEqual([p[0] for p in self.pages], [6, 7])
        self.assertEqual((current["commits"], current["check_verified"]), (620, True))
        self.assertEqual(after["last_success_check_at"], partial["commits_until_at"])

    def test_offline_redraw_rejects_stale_identity_evidence_or_cursor_per_repo(self):
        first, partial, state = self.partial()
        cache = read(self.rd.WATCH_FACTS_FILE)
        def drift(fact):
            return {**fact, "commit_cursor": {**fact["commit_cursor"], "next_page": 9}}
        cases = {"old_batch": first, "wrong_repo": {**partial, "repo": "demo/y"},
                 "wrong_date": {**partial, "date": self.day}, "cursor": drift(partial),
                 "verified": {**partial, "evidence": {**partial["evidence"], "verified": True}},
                 "both_true": {**partial, "check_verified": True, "check_status": "verified",
                               "evidence": {**partial["evidence"], "verified": True}}}
        for name, row in cases.items():
            with self.subTest(kind=name):
                t.write_json(self.rd.WATCH_FACTS_FILE, {**cache, "repos": {self.key: row}})
                current, after = self.publish(2, offline=True)
                self.assertEqual((current["repo"], current["date"]), (self.key, "2026-11-02"))
                self.assertFalse(current["check_verified"])
                self.assertFalse(current["evidence"]["verified"])
                self.assertEqual(after["last_success_check_at"], self.first_end)
                self.assertEqual(after["commit_cursor"], state["commit_cursor"])
                self.assertEqual(current["commits"], 500)

    def test_complete_fact_from_another_window_cannot_clear_an_active_cursor(self):
        first, partial, state = self.partial()
        watch = read(self.data / "watchlist.json")
        wrong = {**first, "date": partial["date"], "batch_id": partial["batch_id"]}
        out = t.wt.update_after_publication(self.temp / "replay.json", watch, {self.key: wrong},
                                            {}, partial["date"], partial["batch_id"],
                                            prior_state={"repos": {self.key: state}})
        self.assertEqual(out["repos"][self.key].get("commit_cursor"), state["commit_cursor"])

    def test_offline_redraw_keeps_good_sibling_and_rejects_shifted_success_time(self):
        for name in (self.key, "demo/y"):
            lists.transition(self.data, name, "watch", now=self.day)
        self.publish(1)
        doc = read(self.rd.WATCH_FACTS_FILE)
        second = doc["repos"]["demo/y"] = {**doc["repos"][self.key], "repo": "demo/y"}
        original = doc["repos"][self.key]
        watch = read(self.data / "watchlist.json")
        snap = t.snap(self.day, [("demo", "x"), ("demo", "y")])
        snap["fetched_at"] = doc["batch_id"]
        ev = original["evidence"]
        for field, value in (("commits_until_at", "2026-11-01T03:00:00Z"),
                             ("commits_until_date", "bad-date"),
                             ("commits_since_at", "2026-11-01T03:00:00Z"),
                             ("evidence", {**ev, "commits_complete": False}),
                             ("evidence", {**ev, "commits_status": "partial"})):
            with self.subTest(field=field):
                doc["repos"][self.key] = {**original, field: value}
                t.write_json(self.rd.WATCH_FACTS_FILE, doc)
                facts = self.rd.collect_watch_facts(watch, snap, {}, self.day, offline=True)
                self.assertFalse(facts[self.key]["check_verified"])
                self.assertEqual(facts["demo/y"], second)

    def test_unverified_cache_cannot_supersede_precise_start_saved_on_first_failure(self):
        lists.transition(self.data, self.key, "watch", now=self.early)
        self.meta_failed = True
        self.publish(1, early=True)
        doc = read(self.rd.WATCH_FACTS_FILE)
        row = doc["repos"][self.key]
        row["baseline_at"] = row["commits_since_at"] = "2026-11-01T00:00:00Z"
        row["evidence"]["baseline_at"] = row["baseline_at"]
        t.write_json(self.rd.WATCH_FACTS_FILE, doc)
        self.meta_failed = False
        current, state = self.publish(1, early=True)
        self.assertEqual(current["baseline_at"], self.early_utc)
        self.assertEqual(state["tracking_since_at"], self.midnight)
        self.assertTrue(current["check_verified"])

    def test_state_update_itself_refuses_to_advance_inconsistent_evidence(self):
        _, partial, state = self.partial()
        watch = read(self.data / "watchlist.json")
        for top, nested in ((True, False), (False, True), (True, True)):
            with self.subTest(top=top, nested=nested):
                damaged = {**partial, "check_verified": top,
                           "evidence": {**partial["evidence"], "verified": nested}}
                out = t.wt.update_after_publication(self.temp / "replay.json", watch, {self.key: damaged},
                                                    {}, partial["date"], partial["batch_id"],
                                                    prior_state={"repos": {self.key: state}})
                rec = out["repos"][self.key]
                self.assertEqual(rec["last_success_check_at"], self.first_end)
                self.assertEqual(rec["commit_cursor"], state["commit_cursor"])


class DiscoveryRetry(Project):
    day = date.today().isoformat()

    @contextmanager
    def collectors(self, failed=()):
        from contextlib import ExitStack
        called = []
        def module(name):
            def load(*args, **kwargs):
                called.append(name)
                if name in failed:
                    raise TimeoutError("模拟来源暂不可用")
                doc = t.discover_doc(self.day, self.snap["fetched_at"])["modules"][name]
                if name == "hn":
                    doc["items"] = [{"title": "Demo", "url": "https://github.com/demo/z"},
                                    {"title": "Read", "url": "https://example.org/story"}]
                return doc
            return load
        with ExitStack() as stack:
            for name in t.ct.ALL_MODULES:
                stack.enter_context(patch.object(rt.discover, "collect_" + name, side_effect=module(name)))
            yield called

    @contextmanager
    def collector_cli(self):
        # 在同一进程运行采集命令，保持参数、缓存和输出路径不变，仅替换网络调用。
        run = subprocess.run
        def command(argv, **kwargs):
            if any(str(x).endswith("discover.py") for x in argv):
                with patch.object(sys, "argv", argv[1:]):
                    return subprocess.CompletedProcess(argv, rt.discover.main())
            return run(argv, **kwargs)
        with patch.object(subprocess, "run", side_effect=command):
            yield

    def test_selective_retry_and_no_fetch_when_offline(self):
        with self.collectors({"hn", "npm"}):
            old = rt.discover.collect(self.snap, set())
        t.write_json(self.data / "last_raw.json", self.snap)
        t.write_json(self.rd.DISCOVER_FILE, old)
        with self.collectors(), self.collector_cli():
            self.assertEqual(self.rd.collect_discover(self.snap, {}, offline=True), old)
        with self.collectors({"npm"}) as calls, self.collector_cli():
            after = self.rd.collect_discover(self.snap, {})
            self.assertCountEqual(calls, ["hn", "npm"])
        self.assertEqual(old["modules"]["pypi"], after["modules"]["pypi"])
        self.assertTrue(after["modules"]["hn"]["ok"])
        self.assertFalse(after["modules"]["npm"]["ok"])
        with self.collectors() as calls, self.collector_cli():
            final = self.rd.collect_discover(self.snap, {})
            self.assertEqual(calls, ["npm"])
            self.assertTrue(all(m["ok"] for m in final["modules"].values()))
            self.assertEqual(self.rd.collect_discover(self.snap, {}), final)
            self.assertEqual(calls, ["npm"])

    def test_failed_retry_keeps_healthy_sources(self):
        with self.collectors({"npm"}):
            old = rt.discover.collect(self.snap, set())
        t.write_json(self.data / "last_raw.json", self.snap)
        t.write_json(self.rd.DISCOVER_FILE, old)
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("discover", 180)) as run:
            after = self.rd.collect_discover(self.snap, {})
            self.assertEqual(run.call_count, 1)
            self.assertEqual(after["modules"]["hn"], old["modules"]["hn"])
            self.assertFalse(after["modules"]["npm"]["ok"])
        self.assertEqual(read(self.rd.DISCOVER_FILE), old)

    def test_unblock_and_unmute_show_original_fixed_items(self):
        blocked = {"repos": {"demo/z": {}}}
        muted = ["https://example.org/story"]
        with self.collectors():
            raw = rt.discover.collect(self.snap, {"demo/z"}, muted=muted)
        def visible(bl, links):
            picked, _ = t.ct.select_discover(raw, self.snap, bl, {}, links, {}, False, self.day)
            return picked["modules"]["hn"]["items"]
        self.assertEqual(visible(blocked, muted), [])
        self.assertEqual([it["key"] for it in visible({}, muted)], ["demo/z"])
        self.assertEqual(len(visible({}, [])), 2)

    def test_all_failed_then_recovered_preserves_first_and_counts_latest_valid(self):
        with self.collectors(t.ct.ALL_MODULES):
            failed = rt.discover.collect(self.snap, set())
        t.write_json(self.rd.DISCOVER_FILE, failed)
        path = self.data / "exposure_history.json"
        with self.collectors(t.ct.ALL_MODULES), self.collector_cli():
            self.ok()
        first = path.read_bytes()
        stats = t.ct.trial_summary(t.ct.load_exposure_history(path))
        self.assertEqual(stats["days"], 0)
        self.assertFalse(read(self.data / "render_context.json")["discover"]["selection"]["r2_ok"])
        with self.collectors() as calls, self.collector_cli():
            self.ok(None, "--no-fetch")
            self.assertCountEqual(calls, t.ct.ALL_MODULES)
        self.assertEqual(first, path.read_bytes())
        hist = t.ct.load_exposure_history(path)
        stats = t.ct.trial_summary(hist)
        self.assertEqual((stats["days"], stats["control"]["repo_cards"]), (1, 1))
        self.assertIn("demo/z", t.ct.recent_exposure_keys(hist, "2099-01-01"))
        later = read(self.rd.DISCOVER_FILE)
        later["modules"]["hn"]["ok"] = False
        later["modules"]["hn"]["items"] = []
        t.write_json(self.rd.DISCOVER_FILE, later)
        self.ok(None, "--offline")
        self.assertEqual(t.ct.trial_summary(t.ct.load_exposure_history(path)), stats)

    def test_explicit_retry_requires_a_matching_current_day_cache(self):
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        for day, wrong_batch in ((yesterday, False), (self.day, True)):
            with self.subTest(day=day, wrong_batch=wrong_batch):
                raw = t.snap(day, [("demo", "x")])
                old = t.discover_doc(day, "other" if wrong_batch else raw["fetched_at"],
                                     extra_modules={"hn": {"ok": False, "error": "timeout"}})
                source, out = self.data / "last_raw.json", self.rd.DISCOVER_FILE
                t.write_json(source, raw)
                t.write_json(out, old)
                argv = ["discover.py", "--retry-failed", "--snap", str(source), "--out", str(out)]
                with patch.object(sys, "argv", argv), \
                        patch.object(rt.discover, "collect", return_value=old) as collect:
                    status = rt.discover.main()
                collect.assert_not_called()
                self.assertNotEqual(status, 0)
                self.assertEqual(read(out), old)

    def test_real_retry_subprocess_only_requests_failed_source_and_keeps_decisions_local(self):
        t.write_json(self.data / "last_raw.json", self.snap)
        raw = read(self.rd.DISCOVER_FILE)
        raw["modules"]["hn"].update(ok=False, error="timeout")
        t.write_json(self.rd.DISCOVER_FILE, raw)
        fixture = self.temp / "fake_network"
        fixture.mkdir()
        log = fixture / "requests.log"
        (fixture / "sitecustomize.py").write_text("""
from pathlib import Path
import requests
def reply(url, **kw):
    with Path(__file__).with_name("requests.log").open("a", encoding="utf-8") as out:
        print(url, file=out)
    assert url == "https://hn.algolia.com/api/v1/search", url
    r = requests.Response()
    r.status_code = 200
    r._content = b'{"hits":[{"url":"https://github.com/demo/z","title":"Demo"}]}'
    return r
requests.get = reply
""", encoding="utf-8")
        with patch.dict(os.environ, {"PYTHONPATH": str(fixture)}):
            current = self.rd.collect_discover(self.snap, {"repos": {"demo/z": {}}})
        self.assertTrue(current["modules"]["hn"]["ok"])
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), ["https://hn.algolia.com/api/v1/search"])
        self.assertEqual(current["last_attempt_requests"], 1)
        self.assertEqual(current["modules"]["hn"]["items"][0]["key"], "demo/z")
        self.assertIn("attempted_at", current["modules"]["hn"])
        self.assertEqual(current["modules"]["npm"], raw["modules"]["npm"])

    def test_legacy_filtered_pool_is_repaired_and_latest_valid_replaces_only_its_day(self):
        raw = read(self.rd.DISCOVER_FILE)
        raw["modules"]["hn"]["filtered"] = 1
        t.write_json(self.rd.DISCOVER_FILE, raw)
        with self.collectors() as calls, self.collector_cli():
            self.ok()
            self.assertEqual(calls, ["hn"])
        first = self.data / "exposure_history.json"
        original = first.read_bytes()
        doc = t.ct.load_exposure_history(first)
        self.assertEqual(t.ct.trial_summary(doc)["control"]["repo_cards"], 1)
        lists.transition(self.data, "demo/z", "block")
        self.ok(None, "--offline")
        latest = self.data / "exposure_latest.json"
        self.assertEqual(read(latest)["publications"][0]["modules"]["hn"], [])
        lists.transition(self.data, "demo/z", "unblock")
        self.ok(None, "--offline")
        self.assertEqual(read(latest)["publications"][0]["modules"]["hn"], ["demo/z"])
        self.assertEqual(len(read(latest)["publications"]), 1)
        self.assertEqual(first.read_bytes(), original)
        self.assertEqual(t.ct.trial_summary(t.ct.load_exposure_history(first))["days"], 1)

    def test_online_retry_does_not_reuse_previous_batch(self):
        old = t.discover_doc(self.day, "older")
        t.write_json(self.data / "last_raw.json", self.snap)
        t.write_json(self.rd.DISCOVER_FILE, old)
        with self.collectors() as calls, self.collector_cli():
            result = self.rd.collect_discover(self.snap, {})
        self.assertCountEqual(calls, t.ct.ALL_MODULES)
        self.assertTrue(result["ok"])
        self.assertEqual(result["snap_fetched_at"], self.snap["fetched_at"])


class BoardStructure(Project):
    row = '<article class="Box-row"><h2><a href="/demo/x">x</a></h2></article>'

    def test_changed_tag_keeps_the_entire_previous_publication(self):
        self.ok()
        raw = t.snap("2026-11-02", [("demo", "x"), ("demo", "y")])
        self.cache(raw)
        before = rt.files(self.data), rt.files(self.out)
        success = read(self.rd.RUN_STATUS_FILE)["last_success"]

        def fetch():
            audit = {}
            doc = self.row + '<div class="Box-row"><h2><a href="/demo/y">y</a></h2></div>'
            rows = rt.fetch_trending.parse_period(doc, "daily", audit=audit)
            raw["periods"]["daily"].update(repos=rows, **audit)
            return raw

        with patch.object(self.rd, "fetch_snapshot", fetch):
            rc, _, error = t.run_main(self.rd, self.project, None, self.args, t.generic_api)
        self.assertEqual(rc, 3, error)
        self.assertIn("部分解析", error)
        status = read(self.rd.RUN_STATUS_FILE)
        self.assertEqual(status["last_attempt"]["result"], "rejected")
        self.assertEqual(status["last_success"], success)
        self.assertEqual((rt.files(self.data), rt.files(self.out)), before)
        self.ok(raw)
        self.assertFalse(read(self.data / "diff/latest.json")["diff"]["daily"]["dropped"])

    def test_independent_row_and_header_counts_scoped_to_the_board(self):
        title = '<h2><a href="/demo/y">y</a></h2>'
        prefix = '<aside><div class="Box-row">' + title + '</div></aside><main>'
        audit = {}
        good = prefix + self.row + self.row.replace("/demo/x", "/demo/y") + "</main>"
        repos = rt.fetch_trending.parse_period(good, "daily", audit=audit)
        self.assertEqual(([r["name"] for r in repos], audit["row_count"]), (["x", "y"], 2))
        for other in ('<div class="Box-row"></div>', '<section>' + title + '</section>',
                      '<article class="Box-row">' + title * 2 + '</article>'):
            with self.subTest(other=other), self.assertRaises(ValueError):
                rt.fetch_trending.parse_period(prefix + self.row + other + "</main>", "daily")


class ListIntegration(Project):
    """A1、A3。对照 CLI、三榜、拓展、交付检查和磁盘视图。"""

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", "scripts/run_daily.py", *self.args, "--offline", *args],
                              cwd=self.project, capture_output=True, text=True, encoding="utf8", timeout=30)

    def test_note_command_updates_only_specified_fields_under_list_lock(self):
        self.ok()
        self.assertEqual(self.cli("--watch", "demo/x").returncode, 0)
        saved = self.cli("--update-watch", "Demo/X", "--note", "保留这条备注", "--note-date", self.day,
                         "--changes", "补写说明", "--changes-date", self.day)
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertIn("保留这条备注", (self.data / "latest.html").read_text("utf8"))
        self.assertEqual(self.cli("--update-watch", "demo/x", "--changes", "").returncode, 0)
        entry = read(self.data / "watchlist.json")["repos"]["demo/x"]
        self.assertEqual([entry[k] for k in ("note", "note_date", "changes")], ["保留这条备注", self.day, ""])
        before = material(self.data)
        for command in (("--undo-last",), ("--update-watch", "demo/x", "--note-date", "2026-02-31"),
                        ("--update-watch", "demo/y", "--note", "拒绝新增"), ("--note", "缺少仓库")):
            self.assertEqual(self.cli(*command).returncode, 2, command)
            self.assertEqual(material(self.data), before)

    def test_mixed_case_lists_filter_all_boards_discovery_and_delivery(self):
        t.write_json(self.data / "watchlist.json", {"repos": {"Demo/X": {"note": "关注项", "note_date": self.day}}})
        t.write_json(self.data / "blacklist.json", {"repos": {"Demo/Y": {}}})
        items = [t.raw_item("DEMO/x"), t.raw_item("DEMO/y")]
        raw = t.discover_doc(self.day, self.snap["fetched_at"], new=items,
                             extra_modules={"pypi": {"items": items}})
        t.write_json(self.rd.DISCOVER_FILE, raw)
        self.ok()
        context = read(self.data / "render_context.json")
        self.assertEqual(context["display_counts"]["daily"], {"raw": 2, "blocked": 1, "watched": 1, "remaining": 0})
        self.assertEqual(list(context["watch_facts"]), ["Demo/X"])
        self.assertIn("PyPI", context["discover"]["watch_sources"]["Demo/X"])
        for module in ("new_repos", "pypi"):
            self.assertEqual(context["discover"]["modules"][module]["items"], [])
        self.assertEqual(read(self.rd.DISCOVER_FILE), raw)
        self.assertIn("日榜", read(self.rd.WATCH_STATE_FILE)["repos"]["Demo/X"]["last_appeared_modules"])
        status = subprocess.run([sys.executable, "-B", str(t.REAL / "tests/selftest_output.py"), "--project",
                                 str(self.project)], capture_output=True, text=True, encoding="utf8", timeout=15)
        self.assertEqual(status.returncode, 0, status.stderr or [s for s in status.stdout.splitlines() if "FAIL" in s])
        hidden = self.rd.filter_diff({"daily": {"added": ["demo/y"]}}, {"repos": {"Demo/Y": {}}})
        self.assertEqual(hidden["daily"]["added"], [])
        csv = (self.data / "stats.csv").read_text("utf-8-sig")
        self.assertTrue(any(s.startswith("demo/y,") and s.endswith(",是") for s in csv.splitlines()))

    def test_different_spelling_does_not_create_second_history_record(self):
        old = t.snap(self.day, [("Demo", "X")])
        new = t.snap("2026-11-02", [("demo", "x")])
        for d in self.rd.compute_diff(old, new).values():
            self.assertEqual((d["added"], d["dropped"]), ([], []))
        stats = self.rd.compute_history_stats({self.day: old, "2026-11-02": new})
        self.assertEqual(len(stats), 1)
        self.assertEqual(next(iter(stats.values()))["daily"], 2)
        self.assertEqual(self.rd.missing_annotations(old, t.annotations_for([("demo", "x")])), [])


class PublicationGuard(Project):
    """B3。渲染子进程正常退出也要校验临时成果，不能污染上次成功的批次。"""

    def setUp(self):
        super().setUp()
        self.ok()
        self.second = t.snap("2026-11-02", [("demo", "y")])
        self.cache(self.second)

    def outputs(self):
        return {p: p.read_bytes() for root in (self.data, self.out) for p in root.rglob("*")
                if p.is_file() and p.name != "run_status.json" and not p.name.endswith(".lock")}

    def assert_rejected(self):
        previous = self.outputs()
        success = read(self.data / "run_status.json")["last_success"]
        rc, _, err = self.generate(self.second)
        self.assertEqual(rc, 4, err)
        self.assertEqual(previous, self.outputs())
        status = read(self.data / "run_status.json")
        self.assertEqual(status["last_success"], success)
        self.assertEqual(status["last_attempt"]["result"], "failed")

    def test_missing_or_duplicate_template_slots_preserve_previous_publication(self):
        path = self.project / "render/assets/report_template.html"
        original = path.read_text(encoding="utf8")
        for slot, replacement in (("{{SECTIONS}}", ""), ("{{SECTIONS}}", "{{SECTIONS}}{{SECTIONS}}"),
                                  ("{{SYNC_BLOCK}}", ""), ("{{WATCH}}", ""), ("{{DIFF}}", "")):
            with self.subTest(slot=slot, replacement=replacement):
                path.write_text(original.replace(slot, replacement), encoding="utf8")
                self.assert_rejected()
        path.write_text(original, encoding="utf8")
        self.ok(self.second)
        self.assertEqual(read(self.data / "diff/latest.json")["prev_at"], self.snap["fetched_at"])

    def test_successful_renderer_with_bad_output_never_advances_baseline(self):
        render = self.rd.build_report
        def corrupt(context, annotations, path):
            render(context, annotations, path)
            if share:
                path = path.parent.parent / "share" / path.name
            original = path.read_text(encoding="utf8")
            self.assertIn(needle, original)
            path.write_text(original.replace(needle, replacement, 1), encoding="utf8")
        for share, needle, replacement in (
                (False, 'id="daily"', 'id="other"'),
                (False, 'class="repo" href="https://github.com/demo/y"', 'class="repo" href="https://github.com/demo/z"'),
                (False, self.second["fetched_at"], self.snap["fetched_at"]),
                (True, "https://github.com/demo/y", "https://github.com/demo/z"),
                (True, "</body>", "<script></script></body>")):
            with self.subTest(share=share, needle=needle), patch.object(self.rd, "build_report", side_effect=corrupt):
                self.assert_rejected()

    def test_filtered_board_needs_explicit_empty_state(self):
        lists.transition(self.data, "demo/y", "block")
        render = self.rd.build_report
        def remove_empty_state(context, annotations, path):
            render(context, annotations, path)
            html = path.read_text(encoding="utf8")
            path.write_text(html.replace('data-zero-reason="filtered"', "", 1), encoding="utf8")
        with patch.object(self.rd, "build_report", side_effect=remove_empty_state):
            self.assert_rejected()
        self.ok(self.second)
        self.assertEqual((self.data / "latest.html").read_text(encoding="utf8").count('data-zero-reason="filtered"'), 3)


class Delivery(Project):
    def inspect(self, expect_ok=True, problem=""):
        result = subprocess.run([sys.executable, "-B", "-X", "utf8",
                                 str(t.REAL / "tests/selftest_output.py"), "--project", str(self.project)],
                                capture_output=True, text=True, encoding="utf-8", timeout=30)
        failures = [s for s in result.stdout.splitlines() if s.startswith("FAIL  ")]
        self.assertEqual(result.returncode, 0 if expect_ok else 1, result.stderr or failures)
        self.assertNotIn("Traceback", result.stderr)
        if not expect_ok:
            self.assertTrue(failures)
            self.assertIn(problem, "\n".join(failures))

    def corrupt(self, old, new, problem):
        path = self.data / "latest.html"
        content = path.read_text(encoding="utf-8")
        self.assertIn(old, content)
        path.write_text(content.replace(old, new, 1), encoding="utf-8")
        self.inspect(False, problem)

    def counts(self):
        with (self.data / "stats.csv").open(encoding="utf-8-sig", newline="") as stream:
            return {r[0].lower(): r[1:7] for r in list(csv.reader(stream))[1:]}

    def publish_at(self, stamp, name):
        snap = t.snap(stamp[:10], [("demo", name)])
        snap["fetched_at"] = stamp + ":00:00+08:00"
        self.cache(snap)
        self.ok(snap)
        return read(self.data / "diff/latest.json")

    def test_intraday_exit_then_next_day_return_counts_both_days(self):
        self.publish_at(self.day + "T08", "x")
        self.assertEqual(self.counts()["demo/x"][0], "1")
        diff = self.publish_at(self.day + "T16", "y")
        self.assertEqual(self.counts()["demo/x"], ["1", "1", "1", "3", self.day, self.day])
        self.assertEqual(diff["first_time"], ["demo/y"])
        self.assertEqual(diff["diff"]["daily"]["dropped"], ["demo/x"])
        self.ok(None, "--offline")
        self.assertEqual(read(self.data / "diff/latest.json")["first_time"], ["demo/y"])
        self.inspect()
        diff = self.publish_at("2026-11-02T08", "X")
        self.assertEqual(self.counts()["demo/x"], ["2", "2", "2", "6", self.day, "2026-11-02"])
        self.assertEqual(diff["first_time"], [])
        self.assertEqual(diff["diff"]["daily"]["added"], ["demo/X"])
        self.assertEqual((self.data / "latest.html").read_text("utf8").count(">重回榜</span>"), 3)
        self.inspect()
        path = self.data / "stats.csv"
        path.write_text(path.read_text(encoding="utf-8-sig").replace(",2,2,2,6,", ",1,1,1,3,"),
                        encoding="utf-8-sig")
        self.inspect(False, "CSV 计数")

    def test_same_day_return_is_not_first_or_a_second_day(self):
        for hour, key in (("08", "x"), ("16", "y"), ("20", "x")):
            diff = self.publish_at(self.day + "T" + hour, key)
        self.assertFalse(diff["first_time"])
        self.assertEqual(len(self.counts()), 2)
        self.assertEqual(self.counts()["demo/x"][:4], ["1", "1", "1", "3"])
        self.assertEqual((self.data / "latest.html").read_text("utf8").count(">重回榜</span>"), 3)
        self.inspect()

    def test_period_union_excludes_failed_batches_and_preserves_latest_stars(self):
        x, y = [("demo", "x")], [("demo", "y")]
        early = t.custom_snap(self.day, y, y, x)
        early["periods"]["monthly"]["repos"][0]["total_stars"] = 11
        self.cache(early)
        self.ok(early)
        failed = t.snap(self.day, [("demo", "z")])
        failed["fetched_at"] = self.day + "T12:00:00+08:00"
        t.write_json(self.data / "snapshots/failed.json", failed)
        status = read(self.rd.RUN_STATUS_FILE)
        status["excluded_batches"] = [failed["fetched_at"]]
        t.write_json(self.rd.RUN_STATUS_FILE, status)
        late = t.custom_snap(self.day, x, y, y)
        late["fetched_at"] = self.day + "T16:00:00+08:00"
        late["periods"]["daily"]["repos"][0]["total_stars"] = 31
        self.cache(late)
        self.ok(late)
        self.assertEqual(self.counts()["demo/x"][:4], ["1", "0", "1", "2"])
        self.assertNotIn("demo/z", self.counts())
        self.assertEqual(read(self.data / "last_raw.json"), late)
        tomorrow = t.snap("2026-11-02", [("demo", "x"), ("demo", "z")])
        for period in tomorrow["periods"].values():
            period["repos"][0]["total_stars"] = 38
        self.cache(tomorrow)
        self.ok(tomorrow)
        ctx = read(self.data / "render_context.json")
        self.assertEqual(ctx["snap"]["periods"]["daily"]["repos"][0]["star_3d"]["delta"], 7)
        self.assertEqual(ctx["first_time"], ["demo/z"])
        self.inspect()

    def test_watch_miss_then_discovery_only_hit_requires_correct_facts_and_html(self):
        lists.transition(self.data, "Demo/Z", "watch", now=self.day)
        lists.update_watch_notes(self.data, "Demo/Z", {"note": "合成建议", "note_date": self.day})
        self.ok()
        path = self.data / "watch_facts.json"
        self.assertEqual(read(path)["repos"], {})
        self.assertNotIn('id="watch"', (self.data / "latest.html").read_text("utf8"))
        self.inspect()
        next_day = t.snap("2026-11-02", [("demo", "y")])
        t.write_json(self.rd.DISCOVER_FILE, t.discover_doc("2026-11-02", next_day["fetched_at"],
                                                         new=[t.raw_item("demo/z")]))
        self.ok(next_day)
        facts = read(path)
        self.assertEqual(list(facts["repos"]), ["Demo/Z"])
        self.inspect()
        t.write_json(path, dict(facts, repos={}))
        self.inspect(False, "关注")
        t.write_json(path, facts)
        self.corrupt('class="watch-title"><a href="https://github.com/Demo/Z"',
                     'class="watch-title"><a href="https://github.com/demo/x"', "关注")

    def test_changes_require_the_complete_decoded_text_in_the_right_paragraph(self):
        lists.transition(self.data, "demo/x", "watch", now=self.day)
        self.ok()
        snap = t.snap("2026-11-02", [("demo", "x")])
        self.cache(snap)
        def api(path, params=None, **kwargs):
            if path.endswith("/commits"):
                return [{"sha": "a", "commit": {"message": "update"}}]
            return t.generic_api(path, params)
        self.assertEqual(t.run_main(self.rd, self.project, [snap], self.args, api)[0], 0)
        for text in ("支持 V<T> 和 A & B。", "建议与更新同文。"):
            with self.subTest(text=text):
                lists.update_watch_notes(self.data, "demo/x", {"changes": text, "note": text,
                                        "changes_date": "2026-11-02", "note_date": "2026-11-02"})
                self.ok(None, "--offline")
                self.inspect()
                self.corrupt("<p class='changes'>", "<p class='other'>", "更新说明")

    def test_missing_board_watch_cannot_pass_by_removing_both_section_and_facts(self):
        lists.transition(self.data, "demo/x", "watch", now=self.day)
        lists.update_watch_notes(self.data, "demo/x", {"note": "合成建议", "note_date": self.day})
        self.ok()
        self.inspect()
        path = self.data / "watch_facts.json"
        t.write_json(path, dict(read(path), repos={}))
        path = self.data / "latest.html"
        page = path.read_text(encoding="utf-8")
        start = page.index('<section class="sec" id="watch">')
        end = page.index("</section>", start) + len("</section>")
        path.write_text(page[:start] + page[end:], encoding="utf-8")
        self.inspect(False, "关注区块")

    def test_two_devices_out_of_order_then_redraw_and_reappearance(self):
        sender = self.temp / "device-a"
        lists.transition(sender, "demo/x", "watch")
        initial = lists.export_sync(sender)
        lists.apply_sync(self.data, initial)
        lists.update_watch_notes(self.data, "demo/x", {"note": "跨天说明", "note_date": self.day})
        self.publish_at(self.day + "T08", "x")
        self.inspect()
        lists.transition(sender, "demo/x", "unwatch")
        delayed = lists.export_sync(sender, initial)
        lists.transition(sender, "demo/x", "watch")
        lists.transition(sender, "demo/z", "block")
        lists.apply_sync(self.data, lists.export_sync(sender, initial))
        self.publish_at(self.day + "T16", "y")
        self.inspect()
        self.assertEqual(len(lists.apply_sync(self.data, delayed)["conflicts"]), 1)
        self.ok(None, "--offline")
        self.assertEqual(read(self.data / "watch_facts.json")["repos"], {})
        self.inspect()
        diff = self.publish_at("2026-11-02T08", "X")
        self.assertFalse(diff["first_time"])
        self.assertEqual(self.counts()["demo/x"][0], "2")
        self.assertEqual(list(read(self.data / "watch_facts.json")["repos"]), ["demo/x"])
        self.assertIn("跨天说明", (self.data / "latest.html").read_text("utf8"))
        self.inspect()

    def test_first_run_missing_lists_and_first_baseline(self):
        for name in ("watchlist.json", "blacklist.json", "muted_links.json", "community_notes.json"):
            (self.data / name).unlink()
        items = [{"title": "Test article", "url": "https://example.org/sample", "key": ""}]
        t.write_json(self.rd.DISCOVER_FILE, t.discover_doc(self.day, self.snap["fetched_at"],
                                                          extra_modules={"hn": {"items": items}}))
        self.ok()
        before = rt.files(self.data)
        self.inspect()
        self.assertEqual(rt.files(self.data), before)
        self.assertEqual(material(self.data), dict.fromkeys(material(self.data)))
        self.corrupt("首次运行，本次结果作为后续对比基线。", "", "首次")

    def test_empty_day_then_real_link_and_missing_button(self):
        self.ok()
        second = t.snap("2026-11-02", [("demo", "z")])
        self.cache(second)
        self.ok(second)
        self.inspect()
        third = t.snap("2026-11-03", [("demo", "x")])
        url = "https://example.org/story?a=1&b=2"
        mods = {"hn": {"items": [{"title": "Story", "url": url, "key": ""}]}}
        t.write_json(self.rd.DISCOVER_FILE, t.discover_doc("2026-11-03", third["fetched_at"],
                                                          extra_modules=mods))
        t.write_json(self.data / "community_notes.json", {"items": {url: "技术文章。"}})
        self.ok(third)
        self.inspect()
        self.corrupt("技术文章。", "另一篇文章。", "社区")
        self.ok(third, "--offline")
        self.corrupt('data-url="https://example.org/story?a=1&amp;b=2"', 'data-url="https://example.org/other"',
                     "外链")
        self.ok(third, "--offline")
        self.corrupt('data-url="https://example.org/story?a=1&amp;b=2"', "", "外链")

    def test_partial_and_total_failure_require_visible_status(self):
        old = read(self.rd.DISCOVER_FILE)
        old["modules"]["pypi"] = {"ok": False, "items": [], "error": "timeout"}
        t.write_json(self.rd.DISCOVER_FILE, old)
        with patch.object(self.rd, "collect_discover", return_value=old):
            self.ok()
        self.inspect()
        self.corrupt("暂时取不到", "今天没有", "模块")
        self.rd.DISCOVER_FILE.unlink()
        self.ok(None, "--offline")
        self.inspect()
        self.corrupt('data-discover-status="failed"', "", "未取得")

    def test_wrong_board_destination_and_missing_annotations_cannot_pass(self):
        self.ok()
        self.corrupt('class="repo" href="https://github.com/demo/x"',
                     'class="repo" href="https://github.com/demo/wrong"', "链接")
        self.ok(None, "--offline")
        (self.data / "annotations.json").unlink()
        self.inspect(False, "intro")

    def test_same_timestamp_publishes_twice_in_long_project_path(self):
        root = self.temp / ("l" * max(1, 164 - len(str(self.temp)) - 1))
        for name in ("scripts", "render", "vendor"):
            shutil.copytree(self.project / name, root / name)
        t.init_data(root, t.annotations_for([("demo", "x"), ("demo", "y")]),
                    discover=t.discover_doc(self.day, self.snap["fetched_at"]))
        rd = t.load_rd(root)
        for _ in range(2):
            code, _, err = t.run_main(rd, root, [self.snap], self.args, t.generic_api)
            self.assertEqual(code, 0, err)
        self.assertEqual(len(list((root / "data" / "snapshots").glob("*.json"))), 2)

    def test_fully_filtered_and_damaged_share(self):
        t.write_json(self.data / "blacklist.json", {"repos": {"demo/x": {}, "demo/y": {}}})
        self.ok()
        self.inspect()
        path = self.data / "share" / (self.day + ".html")
        path.write_text(path.read_text(encoding="utf-8") + "<script></script>", encoding="utf-8")
        self.inspect(False, "分享版")


if __name__ == "__main__":
    unittest.main()
