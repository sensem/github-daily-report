"""可选 Chrome 端到端回归。需 playwright 和本地 Chrome，仅访问合成副本的回环服务。"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright, expect
import test_reliability as rt
import local_server


class RebuildWorker(unittest.TestCase):
    def test_stale_or_missing_result_never_reports_success_or_spins(self):
        # 即使子进程退出码为 0，也要能读到目标版本。用有限返回值避免旧逻辑一直重试。
        for observed in (None, 0):
            with self.subTest(observed=observed), patch.object(
                    local_server, "_rendered_revision", return_value=observed):
                worker = local_server.RebuildCoordinator(".", timeout=2)
                with patch.object(worker, "_run_build", side_effect=[True, False]) as build:
                    self.assertEqual(worker.request(1), "failed")
                    self.assertEqual(build.call_count, 1)


class Browser(rt.LocalFixture):
    # 复用临时服务与合成报告，覆盖交互流。
    def setUp(self):
        super().setUp()
        engine = sync_playwright().start()
        self.addCleanup(engine.stop)
        browser = engine.chromium.launch(channel="chrome", headless=True)
        self.addCleanup(browser.close)
        self.page = browser.new_context(accept_downloads=True).new_page()
        self.page.set_default_timeout(6000)
        self.page.context.route("http://**/*", lambda route: route.continue_()
                                if route.request.url.startswith(self.base + "/") else route.abort())
        self.page.context.route("https://**/*", lambda route: route.abort())
        self.page.context.add_init_script("""Object.defineProperty(navigator, 'clipboard', {
            value: {writeText: async s => {window.copied = s; document.body.dataset.copied="true";}}});""")
        self.url = self.base + "/report/" + self.ping["instance"]
        self.page.goto(self.url)

    def test_saved_export_undo_and_render(self):
        page = self.page
        page.locator('#daily button.wt[data-repo="demo/x"]').click()
        expect(page.locator("#watch .watch-title")).to_have_count(1, timeout=12000)
        page.locator("#gd-sync-btn").click()
        expect(page.locator("body")).to_have_attribute("data-copied", "true")
        packet = json.loads(page.evaluate("window.copied"))
        self.assertEqual(packet["desired"]["watch"], ["demo/x"])
        other = self.temp / "device-b"
        self.assertEqual(rt.lists.apply_sync(other, packet)["state"]["watch"], ["demo/x"])
        page.locator("#dl-toast button").click()
        expect(page.locator('#daily button.wt[data-repo="demo/x"]')).to_be_visible(timeout=12000)
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], [])

    def test_two_running_copies_only_change_their_own_list_and_output(self):
        other, out = self.other_project(), self.temp / "other-out"
        port = rt.t.free_port()
        base = "http://127.0.0.1:%d" % port
        rt.lists.transition(other / "data", "demo/x", "block")
        rt.t.write_json(other / "data/discover.json", rt.t.discover_doc(self.day, self.snap["fetched_at"]))
        with patch.dict(os.environ, {"GITHUB_DAILY_SERVER_PORT": str(port)}):
            rd = rt.t.load_rd(other)
            rc, _, err = rt.t.run_main(rd, other, [self.snap], ["--no-server", "--outdir", str(out)],
                                       rt.t.generic_api)
            self.assertEqual(rc, 0, err)
            service = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "scripts/local_server.py",
                                        "--port", str(port), "--outdir", str(out)], cwd=other,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(service.wait, timeout=10)
        self.addCleanup(service.terminate)
        for _ in range(80):
            if rd._server_ping(port):
                break
            time.sleep(.08)
        else:
            self.fail("第二份合成服务未就绪")
        self.assertFalse(self.rd._server_ping(port))
        self.assertFalse(rd._server_ping(self.port))
        self.page.context.route(base + "/**", lambda route: route.continue_())
        tab = self.page.context.new_page()
        tab.goto((other / "data/latest.html").as_uri())
        with tab.expect_popup() as popup:
            tab.locator("#gd-interactive").click()
        target = popup.value
        expect(target).to_have_url(base + "/report/" + rd.INSTANCE)
        other_before = rt.files(out)
        self.page.locator('#daily button.wt[data-repo="demo/x"]').click()
        expect(self.page.locator("#watch .watch-title")).to_have_count(1, timeout=12000)
        self.assertEqual(rt.files(out), other_before)
        self.assertEqual(rt.lists.load_snapshot(other / "data")["blacklist"], ["demo/x"])
        own_before = rt.files(self.out)
        target.locator("#daily details summary").click()
        target.locator('#daily button[data-action="unblock"]').click()
        expect(target.locator('#daily button.wt[data-repo="demo/x"]')).to_be_visible(timeout=12000)
        self.assertEqual(rt.lists.load_snapshot(other / "data")["blacklist"], [])
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], ["demo/x"])
        self.assertEqual(rt.files(self.out), own_before)
        self.assertNotEqual(rt.files(out), other_before)

    def test_old_tab_cannot_replace_a_newer_choice_even_after_undo(self):
        old = self.page.context.new_page()
        old.goto(self.url)
        self.page.locator('#daily button.wt[data-repo="demo/x"]').click()
        expect(self.page.locator("#watch .watch-title")).to_have_count(1, timeout=12000)
        self.page.locator("#dl-toast button").click()
        expect(self.page.locator('#daily button.wt[data-repo="demo/x"]')).to_be_visible(timeout=12000)
        with old.expect_response("**/action") as response:
            old.locator('#daily button.blk[data-repo="demo/x"]').click()
        self.assertEqual(response.value.status, 409)
        expect(old.locator("#gd-status-text")).to_contain_text("未写入")
        state = rt.lists.load_snapshot(self.data)
        self.assertEqual((state["watch"], state["blacklist"]), ([], []))

    def hold_second_write(self):
        page = self.page
        sessions, first, sent = [], [], []

        def hold_second_session(route):
            sessions.append(route)
            if len(sessions) != 2:
                route.continue_()

        def hold_first_success(route):
            sent.append(route.request.post_data_json["repo"])
            if len(sent) == 1:
                first.append((route, route.fetch()))
            else:
                route.continue_()

        page.route("**/action", hold_first_success)
        page.route("**/session", hold_second_session)
        page.locator('#daily button.wt[data-repo="demo/x"]').click()
        for _ in range(240):
            if first:
                break
            page.wait_for_timeout(50)
        self.assertTrue(first)
        with page.expect_request("**/session"):
            page.locator('#daily button.wt[data-repo="demo/y"]').click()
        page.wait_for_function("""() => document.querySelector(
            '#daily button.wt[data-repo="demo/y"]').disabled""")
        self.assertEqual(len(sessions), 2)
        route, reply = first[0]
        self.assertEqual(reply.json()["rebuild"], "ok")
        with page.expect_response("**/action"):
            route.fulfill(response=reply)
        page.wait_for_timeout(350)  # 模拟第二次申请令牌比第一次返回慢。
        return sessions[1], sent

    def test_first_success_never_navigates_away_from_second_write(self):
        session, sent = self.hold_second_write()
        session.continue_()
        expect(self.page.locator("#watch .watch-title")).to_have_count(2, timeout=12000)
        self.assertEqual(sent, ["demo/x", "demo/y"])
        self.assertCountEqual(rt.lists.load_snapshot(self.data)["watch"], sent)
        self.assertEqual(len(rt.read(self.data / "list_state.json")["ops"]), 2)

    def test_late_network_and_storage_failure_survives_earlier_success(self):
        self.block_storage_writes()
        session, sent = self.hold_second_write()
        session.abort()
        expect(self.page.locator("#gd-unsaved-text")).to_contain_text("--watch demo/y")
        expect(self.page.locator("#gd-status-text")).to_contain_text("未自动刷新")
        self.assertEqual(sent, ["demo/x"])
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], sent)

    def test_offline_rebuild_recovers_stale_report_without_replaying_lists(self):
        page = self.page
        state = self.data / "watch_state.json"
        saved = state.read_bytes()
        state.write_text("{", encoding="utf-8")
        button = page.locator('#daily button.wt[data-repo="demo/x"]')
        with page.expect_response("**/action", timeout=15000) as response:
            button.click()
        self.assertEqual(response.value.json()["rebuild"], "failed")
        ledger = self.data / "list_state.json"
        before = ledger.read_bytes()
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], ["demo/x"])
        state.write_bytes(saved)
        redraw = page.locator("#gd-rebuild")
        expect(redraw).to_be_visible()
        page.reload()
        expect(page.locator("#gd-status-text")).to_contain_text("重绘")
        with page.expect_response("**/action") as stale:
            button.click()
        self.assertEqual(stale.value.status, 409)
        denied = rt.requests.post(self.base + "/rebuild", json={}, timeout=5)
        self.assertEqual(denied.status_code, 403)
        with page.expect_response("**/rebuild", timeout=15000) as success:
            redraw.click()
        self.assertEqual(success.value.status, 200)
        self.assertEqual(success.value.request.post_data_json, {})
        expect(page.locator("#watch .watch-title")).to_have_count(1, timeout=12000)
        self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(rt.read(self.data / "render_context.json")["list_revision"], 1)

    def test_running_service_follows_new_outdir(self):
        target = self.temp / "fresh"
        self.ok(None, "--no-fetch", "--outdir", str(target))
        old, new = rt.files(self.out), rt.files(target)
        self.page.reload()
        self.page.locator('#daily button.wt[data-repo="demo/x"]').click()
        expect(self.page.locator("#watch .watch-title")).to_have_count(1, timeout=12000)
        self.assertEqual(rt.files(self.out), old)
        self.assertNotEqual(rt.files(target), new)
        outputs = rt.read(self.data / "run_status.json")["last_success"]["outputs"]
        path = target / (self.day + ".html")
        self.assertEqual(Path(outputs["outdir_html"]), path)
        self.assertEqual(path.read_bytes(), (self.data / "latest.html").read_bytes())

    def test_service_retries_current_owned_mirror_after_temporary_failure(self):
        target = self.temp / "busy"
        old = rt.files(self.out)
        replace = os.replace

        def deny_csv(src, dst):
            if Path(dst) == target / "进榜统计.csv":
                raise PermissionError("表格占用")
            return replace(src, dst)

        with patch.object(os, "replace", side_effect=deny_csv):
            self.ok(None, "--no-fetch", "--outdir", str(target))
        status = rt.read(self.data / "run_status.json")["last_success"]
        self.assertEqual(status["stage"], "workspace_only")
        self.page.reload()
        self.page.locator('#daily button.wt[data-repo="demo/x"]').click()
        expect(self.page.locator("#watch .watch-title")).to_have_count(1, timeout=12000)
        self.assertEqual(rt.files(self.out), old)
        self.assertEqual((target / (self.day + ".html")).read_bytes(),
                         (self.data / "latest.html").read_bytes())

    def test_failed_outdir_switch_does_not_redirect_service_to_old_mirror(self):
        target = self.temp / "foreign"
        target.mkdir()
        (target / ".github-daily-owner").write_text("other-instance", encoding="ascii")
        old, other = rt.files(self.out), rt.files(target)
        self.ok(None, "--no-fetch", "--outdir", str(target))
        self.page.reload()
        self.page.locator('#daily button.wt[data-repo="demo/x"]').click()
        expect(self.page.locator("#watch .watch-title")).to_have_count(1, timeout=12000)
        status = rt.read(self.data / "run_status.json")["last_success"]
        self.assertEqual(status["stage"], "workspace_only")
        self.assertFalse(status["outputs"]["outdir_ok"])
        self.assertEqual(rt.files(self.out), old)
        self.assertEqual(rt.files(target), other)

    def queued_ops(self):
        return self.page.evaluate("""key=>JSON.parse(localStorage.getItem(key)||'[]').concat(
            Object.keys(localStorage).filter(k=>k.startsWith(key+':')).map(k=>JSON.parse(localStorage[k]))
                .sort((a,b)=>a.order-b.order||a.op_id.localeCompare(b.op_id)))""", self.pending_key())

    def wait_for_route(self, routes, count):
        for _ in range(120):
            if len(routes) >= count:
                return routes[count - 1]
            self.page.wait_for_timeout(50)
        self.fail("未收到第 %d 个请求" % count)

    def opposite_clicks(self, alias=False):
        page, routes = self.page, []
        if alias:
            self.alias_report()
            page.reload()
        page.route("**/action", lambda route: routes.append(route))
        page.locator('#daily button.wt[data-repo="demo/x"]').click()
        self.wait_for_route(routes, 1)
        page.locator('#weekly button.blk' if alias else '#daily button.blk[data-repo="demo/x"]').first.click()
        page.wait_for_timeout(150)
        self.assertEqual(len(routes), 1, "后续动作不得抢在首个同仓请求前落盘")
        return routes

    def test_same_repo_opposite_clicks_follow_click_order(self):
        routes = self.opposite_clicks()
        routes[0].fulfill(response=routes[0].fetch())
        next_op = self.wait_for_route(routes, 2)
        op = next_op.request.post_data_json
        self.assertEqual((op["action"], op["expected_from"], op["expected_revision"]), ("block", "watch", 1))
        next_op.continue_()
        expect(self.page.locator("#gd-status-text")).to_contain_text("r2", timeout=12000)
        self.assertEqual(rt.lists.load_snapshot(self.data)["blacklist"], ["demo/x"])
        self.assertEqual(self.queued_ops(), [])

    def test_three_clicks_on_case_aliases_share_one_sequence(self):
        routes = self.opposite_clicks(alias=True)
        self.page.locator("#monthly button.wt").first.click()
        for i in range(3):
            route = self.wait_for_route(routes, i + 1)
            self.assertEqual(route.request.post_data_json["expected_revision"], i)
            route.fulfill(response=route.fetch())
        expect(self.page.locator("#gd-status-text")).to_contain_text("r3", timeout=12000)
        self.assertEqual([x["action"] for x in rt.read(self.data / "list_state.json")["ops"]],
                         ["watch", "block", "watch"])

    def test_concurrent_edit_blocks_followup_and_conflict_survives_refresh(self):
        routes = self.opposite_clicks()
        reply = routes[0].fetch()
        rt.lists.update_watch_notes(self.data, "demo/x", {"note": "其他设备的新备注"})
        routes[0].fulfill(response=reply)
        route = self.wait_for_route(routes, 2)
        denied = route.fetch()
        self.assertEqual(denied.status, 409)
        with self.page.expect_navigation(wait_until="domcontentloaded"):
            route.fulfill(response=denied)
        expect(self.page.locator("#gd-status-text")).to_contain_text("未写入")
        self.assertEqual(rt.read(self.data / "watchlist.json")["repos"]["demo/x"]["note"], "其他设备的新备注")
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], ["demo/x"])

    def alias_report(self):
        self.ok(rt.t.custom_snap(self.day, [("demo", "x")], [("Demo", "X")], [("demo", "x")]))

    def check_file_alias(self, legacy=False):
        self.alias_report()
        page = self.page
        page.goto((self.data / "latest.html").as_uri())
        page.locator('#daily button.wt[data-repo="demo/x"]').click()
        page.locator("#weekly button.blk").first.click()
        expect(page.locator("#gd-sync-info")).to_contain_text("暂存 2 项")
        ops = self.queued_ops()
        self.assertEqual([o["repo"] for o in ops], ["demo/x", "Demo/X"])
        if legacy:
            for op in ops:
                op.pop("after_op", None)
            ops[-1]["expected_from"] = "normal"
            page.evaluate("""([k,v])=>{for(const op of v)localStorage.removeItem(k+':'+op.op_id);
                localStorage.setItem(k,JSON.stringify(v));}""", [self.pending_key(), ops])
        else:
            self.assertEqual(ops[-1]["expected_from"], "watch")
        page.context.on("dialog", lambda d: d.accept())
        with page.expect_popup():
            page.locator("#gd-flush").click()
        expect(page.locator("#gd-flush")).to_be_hidden(timeout=15000)
        self.assertEqual(rt.lists.load_snapshot(self.data)["blacklist"], ["demo/x"])
        self.assertEqual(self.queued_ops(), [])

    def test_file_alias_opposite_clicks_share_a_batch(self):
        self.check_file_alias()

    def test_old_file_queue_keeps_case_aliases_in_order(self):
        self.check_file_alias(legacy=True)

    def start_split(self, file_page=False):
        page, routes = self.page, []
        if file_page:
            page.goto((self.data / "latest.html").as_uri())
            page.context.on("dialog", lambda d: d.accept())
        else:
            page.route("**/action", lambda r: r.abort())
        page.context.route("**/batch", lambda route: routes.append(route))
        page.locator('#daily button.wt[data-repo="demo/x"]').click()
        page.locator("#gd-flush").click()
        first = self.wait_for_route(routes, 1)
        page.locator('#daily button.blk[data-repo="demo/x"]').click()
        expect(page.locator("#gd-sync-info")).to_contain_text("暂存 2 项")
        self.assertEqual([o["action"] for o in self.queued_ops()], ["watch", "block"])
        reply = first.fetch()
        self.assertTrue(reply.json()["results"][0]["applied"])
        return routes, reply

    def finish_split(self, routes, reply, file_page=False):
        page = self.page
        if file_page:
            routes[0].fulfill(response=reply)
            expect(page.locator("#gd-sync-info")).to_contain_text("暂存 1 项", timeout=10000)
        else:
            with page.expect_navigation(wait_until="domcontentloaded"):
                routes[0].fulfill(response=reply)
        self.assertEqual([op["expected_revision"] for op in self.queued_ops()], [1])
        page.locator("#gd-flush").click()
        route = self.wait_for_route(routes, 2)
        result = route.fetch()
        route.fulfill(response=result)
        return result.json()["results"][0]

    def test_queued_followup_uses_confirmed_revision_across_batches(self):
        result = self.finish_split(*self.start_split())
        self.assertTrue(result["ok"], result)
        expect(self.page.locator("#gd-flush")).to_be_hidden(timeout=12000)
        self.assertEqual(rt.lists.load_snapshot(self.data)["blacklist"], ["demo/x"])

    def test_file_queue_uses_only_confirmed_op_revision_across_popups(self):
        result = self.finish_split(*self.start_split(file_page=True), file_page=True)
        self.assertTrue(result["ok"], result)
        expect(self.page.locator("#gd-flush")).to_be_hidden(timeout=12000)
        self.assertEqual(rt.lists.load_snapshot(self.data)["blacklist"], ["demo/x"])

    def test_external_change_before_queue_cleanup_does_not_grant_a_new_revision(self):
        routes, reply = self.start_split()
        rt.lists.transition(self.data, "demo/x", "block")
        rt.lists.transition(self.data, "demo/x", "watch")
        result = self.finish_split(routes, reply)
        self.assertEqual(result["code"], "stale_operation")
        expect(self.page.locator("#dl-toast")).to_contain_text("未写入")
        self.assertEqual([op["expected_revision"] for op in self.queued_ops()], [1])
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], ["demo/x"])

    def test_other_tab_change_and_undo_are_not_an_ack_for_file_queue(self):
        routes, reply = self.start_split(file_page=True)
        other = self.page.context.new_page()
        other.goto(self.url)
        other.locator('#watch button[data-action="block"]').click()
        expect(other.locator("#gd-status-text")).to_contain_text("r2", timeout=12000)
        other.locator("#dl-toast button").click()
        expect(other.locator("#gd-status-text")).to_contain_text("r3", timeout=12000)
        result = self.finish_split(routes, reply, file_page=True)
        self.assertEqual(result["code"], "stale_operation")
        self.assertEqual([o["expected_revision"] for o in self.queued_ops()], [1])
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], ["demo/x"])

    def test_retry_uses_original_op_revision_even_after_same_state_returns(self):
        routes, _ = self.start_split()
        routes[0].abort()
        expect(self.page.locator("#dl-toast")).to_contain_text("未确认")
        rt.lists.transition(self.data, "demo/x", "block")
        rt.lists.transition(self.data, "demo/x", "watch")
        self.page.locator("#gd-flush").click()
        route = self.wait_for_route(routes, 2)
        reply = route.fetch()
        first, later = reply.json()["results"]
        self.assertTrue(first["replayed"])
        self.assertEqual((first["op_revision"], first["revision"]), (1, 3))
        self.assertEqual(later["code"], "stale_operation")
        route.fulfill(response=reply)
        expect(self.page.locator("#dl-toast")).to_contain_text("未写入")
        self.assertEqual([o["expected_revision"] for o in self.queued_ops()], [1])
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], ["demo/x"])

    def test_failed_cleanup_replays_first_op_without_duplicating_the_followup(self):
        routes, reply = self.start_split()
        before = self.queued_ops()
        self.block_storage_writes()
        routes[0].fulfill(response=reply)
        expect(self.page.locator("#gd-status-text")).to_contain_text("清理失败")
        self.assertEqual(self.queued_ops(), before)
        self.page.reload()
        self.page.locator("#gd-flush").click()
        route = self.wait_for_route(routes, 2)
        again = route.fetch()
        self.assertTrue(again.json()["results"][0]["replayed"])
        route.fulfill(response=again)
        expect(self.page.locator("#gd-flush")).to_be_hidden(timeout=12000)
        self.assertEqual([o["id"] for o in rt.read(self.data / "list_state.json")["ops"]],
                         [o["op_id"] for o in before])
        self.assertEqual(rt.lists.load_snapshot(self.data)["blacklist"], ["demo/x"])

    def test_lost_reply_retry_keeps_operation_id(self):
        sent = []
        def drop_reply(route):
            sent.append(route.request.post_data_json["op_id"])
            response = route.fetch()
            self.assertTrue(response.ok)
            route.abort()
        self.page.route("**/action", drop_reply)
        self.page.locator('#daily button.wt[data-repo="demo/x"]').click()
        expect(self.page.locator("#gd-flush")).to_be_visible(timeout=12000)
        saved = self.queued_ops()
        self.assertEqual([saved[0]["op_id"]], sent)
        self.page.locator("#gd-flush").click()
        expect(self.page.locator("#watch .watch-title")).to_have_count(1, timeout=12000)
        self.assertEqual(len(rt.read(self.data / "list_state.json")["ops"]), 1)

    def test_static_queue_requires_explicit_confirmation(self):
        page = self.page
        page.goto((self.data / "latest.html").as_uri())
        page.locator('#daily button.blk[data-repo="demo/y"]').click()
        expect(page.locator("#gd-flush")).to_be_visible()
        self.assertEqual(rt.lists.load_snapshot(self.data)["blacklist"], [])
        messages = []
        def accept(dialog):
            messages.append(dialog.message)
            dialog.accept()
        page.context.on("dialog", accept)
        with page.expect_popup() as tab:
            page.locator("#gd-flush").click()
        expect(page.locator("#gd-flush")).to_be_hidden(timeout=15000)
        self.assertTrue(any("demo/y" in msg for msg in messages))
        self.assertEqual(rt.lists.load_snapshot(self.data)["blacklist"], ["demo/y"])
        tab.value.locator('#daily details summary').click()
        expect(tab.value.locator('#daily button[data-action="unblock"]')).to_be_visible()
        # 首次清理完成后再点击同仓，原文件页也必须沿用本页刚收到的版本。
        page.locator('#daily button.wt[data-repo="demo/y"]').click()
        with page.expect_popup():
            page.locator("#gd-flush").click()
        expect(page.locator("#gd-flush")).to_be_hidden(timeout=12000)
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], ["demo/y"])

    def test_file_queue_rejects_reused_revision_after_restore(self):
        rt.lists.transition(self.data, "demo/y", "watch")
        backup = {name: (self.data / name).read_bytes() for name in rt.lists.LIST_FILES}
        rt.lists.transition(self.data, "demo/y", "block")
        rt.lists.transition(self.data, "demo/y", "watch")
        self.ok()
        page = self.page
        page.goto((self.data / "latest.html").as_uri())
        page.locator('#daily button.wt[data-repo="demo/x"]').click()
        expect(page.locator("#gd-flush")).to_be_visible()
        for name, raw in backup.items():
            (self.data / name).write_bytes(raw)
        rt.lists.transition(self.data, "demo/x", "watch")
        rt.lists.transition(self.data, "demo/x", "unwatch")
        page.context.on("dialog", lambda d: d.accept())
        with page.expect_popup():
            page.locator("#gd-flush").click()
        expect(page.locator("#dl-toast")).to_contain_text("已处理 0 项", timeout=12000)
        self.assertEqual([o["expected_revision"] for o in self.queued_ops()], [3])
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], ["demo/y"])

    def test_file_tabs_serialize_pending_updates(self):
        page, other = self.page, self.page.context.new_page()
        for tab in (page, other):
            tab.goto((self.data / "latest.html").as_uri())
        # 固定竞争窗口，避免靠两个标签恰在同一毫秒点击来复现。
        page.evaluate("""key => new Promise(ready => navigator.locks.request(key,
            () => new Promise(release => {window.releaseQueue = release; ready();})))""", self.pending_key())
        for tab, name in ((page, "x"), (other, "y")):
            tab.locator(f'#daily button.wt[data-repo="demo/{name}"]').click()
        self.assertEqual(self.queued_ops(), [])
        page.evaluate("window.releaseQueue()")
        for tab in (page, other):
            expect(tab.locator("#gd-sync-info")).to_contain_text("暂存 2 项")
        self.assertEqual(sorted(o["repo"] for o in self.queued_ops()), ["demo/x", "demo/y"])

    def external_links(self):
        urls = ["https://example.org/story?a=1&b=2", "https://example.org/second"]
        raw = rt.read(self.rd.DISCOVER_FILE)
        raw["modules"]["hn"].update(items=[
            {"title": "Article %s" % i, "key": "", "url": url} for i, url in enumerate(urls)])
        rt.t.write_json(self.rd.DISCOVER_FILE, raw)
        self.ok(None, "--offline")
        self.page.reload()
        return urls

    def test_disk_unmute_overrides_old_browser_cache_and_keeps_other_links_hidden(self):
        urls = self.external_links()
        page = self.page
        links = page.locator("#discover button[data-url]")
        expect(links).to_have_count(2)
        with page.expect_response("**/add", timeout=15000) as mute:
            links.first.click()
        self.assertEqual(mute.value.json()["rebuild"], "ok")
        self.assertEqual(rt.read(self.data / "muted_links.json")["links"], urls[:1])
        page.evaluate("urls => localStorage.setItem('gd_muted:'+__GD_LISTS__.instance, JSON.stringify(urls))", urls)
        rt.t.write_json(self.data / "muted_links.json", {"links": urls[1:]})
        self.ok(None, "--offline")
        page.reload()
        self.assertEqual(links.count(), 1)
        self.assertEqual(links.first.get_attribute("data-url"), urls[0])
        self.assertEqual(rt.read(self.data / "muted_links.json")["links"], urls[1:])

    def test_unmute_via_private_panel_is_scoped_and_never_archived(self):
        urls = self.external_links()
        path = self.data / "muted_links.json"
        extra = "https://example.org/private-only"
        rt.t.write_json(path, {"links": urls + [extra], "other": 17})
        self.ok(None, "--offline")
        page = self.page
        page.reload()
        for method, endpoint in (("GET", "/muted-links"), ("POST", "/unmute")):
            response = rt.requests.request(method, self.base + endpoint, json={"url": urls[0]}, timeout=5)
            self.assertEqual(response.status_code, 403)
        self.assertEqual(rt.read(path)["links"], urls + [extra])
        self.assertNotIn(extra, (self.data / "latest.html").read_text(encoding="utf-8"))
        self.assertNotIn(extra, (self.data / "share" / (self.day + ".html")).read_text(encoding="utf-8"))
        self.assertEqual(page.locator("#gd-muted summary").count(), 1)
        page.locator("#gd-muted summary").click()
        row = page.locator("#gd-muted-list li").filter(has_text=urls[0])
        with page.expect_response("**/unmute", timeout=15000) as reply:
            row.get_by_role("button", name="取消隐藏").click()
        # 交互页成功后自动重载，直接核对状态码、重绘后的卡片和磁盘结果。
        self.assertEqual(reply.value.status, 200)
        expect(page.locator("#discover button[data-url]")).to_have_count(1, timeout=12000)
        self.assertEqual(page.locator("#discover button[data-url]").get_attribute("data-url"), urls[0])
        self.assertEqual(rt.read(path), {"links": [urls[1], extra], "other": 17})
        self.assertNotIn(extra, (self.data / "latest.html").read_text(encoding="utf-8"))
        page.goto((self.data / "latest.html").as_uri())
        expect(page.locator("#gd-muted")).to_be_hidden()

    def test_file_hide_is_page_only_and_hosted_write_error_keeps_card(self):
        self.external_links()
        page = self.page
        links = page.locator("#discover button[data-url]")
        page.goto((self.data / "latest.html").as_uri())
        links.first.click()
        self.assertEqual(links.count(), 1)
        page.reload()
        self.assertEqual(links.count(), 2)
        page.goto(self.url)
        page.route("**/add", lambda r: r.fulfill(status=500, json={"ok": False, "error": "模拟失败"}))
        links.first.click()
        expect(page.locator("#dl-toast")).to_contain_text("未确认")
        self.assertEqual(links.count(), 2)
        expect(links.first).to_be_enabled()
        self.assertEqual(rt.read(self.data / "muted_links.json")["links"], [])

    def pending_key(self):
        return "github-daily-pending-v3:" + self.ping["instance"]

    def block_storage_writes(self):
        self.page.evaluate("""() => {
          window.originalSet = Storage.prototype.setItem;
          const originalRemove = Storage.prototype.removeItem;
          Storage.prototype.removeItem = function(key) {
            if (this.setItem !== window.originalSet && key.startsWith("github-daily-pending-")) {
              throw new DOMException("blocked","SecurityError");
            }
            return originalRemove.call(this,key);
          };
          Storage.prototype.setItem = function(key, value) {
            if (key.startsWith("github-daily-pending-")) throw new DOMException("full","QuotaExceededError");
            return window.originalSet.call(this, key, value);
          };
        }""")

    def test_quota_failure_shows_unsaved_and_copyable_command_then_allows_retry(self):
        page = self.page
        page.goto((self.data / "latest.html").as_uri())
        self.block_storage_writes()
        btn = page.locator('#daily button.wt[data-repo="demo/x"]')
        btn.click()
        expect(btn).to_be_enabled()
        expect(page.locator("#gd-status-text")).to_contain_text("未暂存")
        expect(page.locator("#gd-flush")).to_be_hidden()
        self.assertFalse(self.queued_ops())
        page.locator("#gd-copy-unsaved").click()
        self.assertEqual(page.evaluate("window.copied"), "python scripts/run_daily.py --watch demo/x")
        page.evaluate("() => { Storage.prototype.setItem=window.originalSet; }")
        btn.click()
        expect(page.locator("#gd-unsaved")).to_be_hidden()
        page.reload()
        expect(page.locator("#gd-sync-info")).to_contain_text("暂存 1 项")
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], [])

    def test_append_and_discard_failure_never_replace_existing_queue(self):
        page = self.page
        page.goto((self.data / "latest.html").as_uri())
        page.locator('#daily button.wt[data-repo="demo/y"]').click()
        expect(page.locator("#gd-flush")).to_be_visible()
        old = self.queued_ops()
        self.assertEqual(len(old), 1)
        self.block_storage_writes()
        btn = page.locator('#daily button.blk[data-repo="demo/x"]')
        btn.click()
        expect(btn).to_be_enabled()
        expect(page.locator("#gd-status-text")).to_contain_text("未暂存")
        self.assertEqual(self.queued_ops(), old)
        page.once("dialog", lambda d: d.accept())
        page.locator("#gd-discard").click()
        expect(page.locator("#gd-status-text")).to_contain_text("清理失败")
        self.assertEqual(self.queued_ops(), old)
        page.reload()
        expect(page.locator("#gd-flush")).to_be_visible()

    def test_bad_queue_or_blocked_reads_do_not_overwrite_previous_contents(self):
        page = self.page
        page.goto((self.data / "latest.html").as_uri())
        key = self.pending_key()
        btn = page.locator('#daily button.wt[data-repo="demo/x"]')
        for raw in ("{", "null", "{}", "[null]", '[{"repo":"demo/z"}]'):
            with self.subTest(raw=raw):
                page.evaluate("([k,v])=>localStorage.setItem(k,v)", [key, raw])
                btn.click()
                self.assertEqual(page.evaluate("k=>localStorage.getItem(k)", key), raw)
                expect(btn).to_be_enabled()
                expect(page.locator("#gd-status-text")).to_contain_text("无法读取")
        page.evaluate("""k => {
          localStorage.setItem(k,'[]');
          window.originalGet=Storage.prototype.getItem;
          Storage.prototype.getItem=()=>{throw new DOMException('blocked','SecurityError')};
        }""", key)
        btn.click()
        expect(page.locator("#gd-status-text")).to_contain_text("未暂存")
        self.assertEqual(page.evaluate("k=>window.originalGet.call(localStorage,k)", key), "[]")
        expect(btn).to_be_enabled()

    def test_unconfirmed_write_and_full_storage_retry_use_original_id(self):
        sent = []
        def lose_reply(route):
            sent.append(route.request.post_data_json["op_id"])
            self.assertTrue(route.fetch().ok)
            route.abort()
        page = self.page
        self.block_storage_writes()
        page.route("**/action", lose_reply)
        btn = page.locator('#daily button.wt[data-repo="demo/x"]')
        btn.click()
        expect(page.locator("#gd-status-text")).to_contain_text("未暂存", timeout=12000)
        expect(btn).to_be_enabled()
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], ["demo/x"])
        page.unroute("**/action", lose_reply)
        with page.expect_response("**/action", timeout=12000) as response:
            btn.click()
        self.assertEqual(response.value.request.post_data_json["op_id"], sent[0])
        expect(page.locator("#watch .watch-title")).to_have_count(1, timeout=12000)
        self.assertEqual(len(rt.read(self.data / "list_state.json")["ops"]), 1)

    def test_saving_older_queue_keeps_new_unsaved_command_on_page(self):
        page = self.page
        page.route("**/action", lambda r: r.abort())
        page.locator('#daily button.wt[data-repo="demo/y"]').click()
        expect(page.locator("#gd-flush")).to_be_visible()
        self.block_storage_writes()
        page.locator('#daily button.blk[data-repo="demo/x"]').click()
        expect(page.locator("#gd-unsaved-text")).to_contain_text("--block demo/x")
        page.evaluate("() => { Storage.prototype.setItem=window.originalSet; }")
        page.locator("#gd-flush").click()
        expect(page.locator("#gd-status-text")).to_contain_text("未自动刷新", timeout=10000)
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], ["demo/y"])
        expect(page.locator("#gd-flush")).to_be_hidden()
        page.locator("#gd-copy-unsaved").click()
        self.assertEqual(page.evaluate("window.copied"), "python scripts/run_daily.py --block demo/x")

    def test_confirmed_batch_with_failed_queue_cleanup_is_safe_to_retry(self):
        page = self.page
        page.route("**/action", lambda r: r.abort())
        page.locator('#daily button.wt[data-repo="demo/x"]').click()
        expect(page.locator("#gd-flush")).to_be_visible()
        before = self.queued_ops()
        self.block_storage_writes()
        page.locator("#gd-flush").click()
        expect(page.locator("#gd-status-text")).to_contain_text("清理失败", timeout=12000)
        self.assertEqual(self.queued_ops(), before)
        self.assertEqual(rt.lists.load_snapshot(self.data)["watch"], ["demo/x"])
        page.evaluate("() => { Storage.prototype.setItem=window.originalSet; }")
        page.locator("#gd-flush").click()
        expect(page.locator("#gd-flush")).to_be_hidden(timeout=12000)
        self.assertEqual(len(rt.read(self.data / "list_state.json")["ops"]), 1)

    def test_undo_rejection_keeps_new_notes_and_explains_conflict(self):
        page = self.page
        page.locator('#daily button.wt[data-repo="demo/x"]').click()
        expect(page.locator("#watch .watch-title")).to_have_count(1, timeout=12000)
        path = self.data / "watchlist.json"
        doc = rt.read(path)
        doc["repos"]["demo/x"].update(note="新写的备注", changes="新写的说明", changes_date=self.day)
        rt.t.write_json(path, doc)
        before = rt.files(self.data)
        with page.expect_response("**/action") as response:
            page.locator("#dl-toast button").click()
        self.assertEqual(response.value.status, 409)
        self.assertEqual(response.value.json()["code"], "stale_undo")
        self.assertEqual(rt.files(self.data), before)
        expect(page.locator("#gd-status-text")).to_contain_text("未撤销")

    def test_silent_browser_write_failure_does_not_claim_success(self):
        page = self.page
        page.goto((self.data / "latest.html").as_uri())
        page.evaluate("Storage.prototype.setItem=()=>{}")
        btn = page.locator('#daily button.wt[data-repo="demo/x"]')
        btn.click()
        expect(btn).to_be_enabled()
        expect(page.locator("#gd-status-text")).to_contain_text("未暂存")
        self.assertFalse(self.queued_ops())
        expect(page.locator("#gd-unsaved")).to_contain_text("--watch demo/x")

    def test_long_image_without_remote_code(self):
        messages = []
        self.page.on("dialog", lambda d: (messages.append(d.message), d.dismiss()))
        with self.page.expect_download(timeout=9000) as event:
            self.page.locator("#export-btn").click()
        image = Path(event.value.path()).read_bytes()
        self.assertEqual(messages, [])
        self.assertEqual(image[:8], b"\x89PNG\r\n\x1a\n")
        self.assertGreater(len(image), 20000)


if __name__ == "__main__":
    unittest.main()
