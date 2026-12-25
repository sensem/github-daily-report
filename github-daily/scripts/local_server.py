#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地小服务：让日报里的 ☆ / × / 撤销与同步真正可靠地生效。

只监听 127.0.0.1。页面、CLI 和跨设备同步最终都调用 state_store 的同一状态机。
写入成功后由 RebuildCoordinator 合并重绘请求：忙时新操作继续落盘，结束后再补绘，
每个请求等到包含自己 revision 的页面生成完毕才返回。
"""

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
RUN_DAILY = ROOT / "scripts" / "run_daily.py"
sys.path.insert(0, str(ROOT / "scripts"))
import state_store as lists  # noqa: E402

API_VERSION = 2
FILES = {"block": "blacklist.json", "watch": "watchlist.json"}
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
URL_RE = re.compile(r"^https?://[^\s<>\"]{6,500}$")
MUTE_FILE = "muted_links.json"


def _load(path, default):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


def mute_url(url):
    """隐藏一条纯外链（无 GitHub 仓库身份），沿用按 URL 记的本地列表。"""
    with lists.data_lock(DATA):
        path = DATA / MUTE_FILE
        doc = _load(path, {"links": []})
        if not isinstance(doc, dict):
            doc = {"links": []}
        links = doc.setdefault("links", [])
        if url in links:
            return False
        links.append(url)
        lists.atomic_write_json(path, doc)
        return True


def _rendered_revision():
    ctx = _load(DATA / "render_context.json", {}) or {}
    try:
        return int(ctx.get("list_revision"))
    except (TypeError, ValueError):
        return None


class RebuildCoordinator:
    """把并发重绘合并成最少轮次，并让 HTTP 调用在对应 revision 出页面后返回。"""

    def __init__(self, timeout=210):
        self.timeout = timeout
        self.cond = threading.Condition()
        self.running = False
        self.wanted = 0
        self.rendered = _rendered_revision()
        if self.rendered is None:
            self.rendered = -1
        self.forced = 0
        self.rendered_forced = 0
        self.last_result = None
        self.failed_target = -1

    def _start_locked(self):
        if self.running:
            return
        self.running = True
        self.last_result = None
        self.failed_target = -1
        threading.Thread(target=self._worker, name="daily-rebuild", daemon=True).start()

    def request(self, revision):
        revision = int(revision or 0)
        with self.cond:
            if revision > self.wanted:
                self.wanted = revision
            if self.rendered >= revision and self.forced <= self.rendered_forced:
                return "ok"
            self._start_locked()
            self.cond.notify_all()
            deadline = time.monotonic() + self.timeout
            while self.rendered < revision:
                if self.last_result == "failed" and self.failed_target >= revision:
                    return "failed"
                left = deadline - time.monotonic()
                if left <= 0:
                    return "timeout"
                self.cond.wait(min(left, 1.0))
            return "ok"

    def request_force(self):
        """名单 revision 不变的操作（例如隐藏外链）也保证触发一次新重绘。"""
        with self.cond:
            self.forced += 1
            target = self.forced
            self._start_locked()
            self.cond.notify_all()
            deadline = time.monotonic() + self.timeout
            while self.rendered_forced < target:
                if self.last_result == "failed" and self.failed_target >= self.wanted:
                    return "failed"
                left = deadline - time.monotonic()
                if left <= 0:
                    return "timeout"
                self.cond.wait(min(left, 1.0))
            return "ok"

    def _run_build(self):
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env.setdefault("GITHUB_DAILY_SERVER_PORT", str(getattr(self, "port", 8765)))
        # 重绘阶段不递归启动/探测自己；触发它的服务已经活着。
        proc = subprocess.run(
            [sys.executable, str(RUN_DAILY), "--no-fetch", "--no-server"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180, env=env)
        if proc.returncode != 0:
            print("[rebuild] 失败 rc=%s\n%s\n%s" %
                  (proc.returncode, proc.stdout[-1200:], proc.stderr[-1200:]), flush=True)
            return False
        return True

    def _worker(self):
        while True:
            with self.cond:
                target = self.wanted
                fgen = self.forced
                need = target > self.rendered or fgen > self.rendered_forced
                if not need:
                    self.running = False
                    self.cond.notify_all()
                    return
            try:
                ok = self._run_build()
            except Exception as exc:  # noqa: BLE001
                print("[rebuild] 异常：%s" % exc, flush=True)
                ok = False
            with self.cond:
                if ok:
                    got = _rendered_revision()
                    if got is not None and got > self.rendered:
                        self.rendered = got
                    elif got is None:
                        self.rendered = max(self.rendered, target)
                    if got is not None and got < target:
                        # run_daily 在读状态前已经加载了更老版本（极少见），再补一次。
                        self.last_result = None
                    self.rendered_forced = max(self.rendered_forced, fgen)
                    self.last_result = "ok"
                else:
                    self.last_result = "failed"
                    self.failed_target = max(target, self.wanted)
                self.cond.notify_all()
                need_more = (self.wanted > self.rendered or self.forced > self.rendered_forced)
                if self.last_result == "failed" or not need_more:
                    self.running = False
                    self.cond.notify_all()
                    return


class Handler(BaseHTTPRequestHandler):
    server_version = "GitHubDailyLocal/2.0"

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), fmt % args), flush=True)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/ping":
            try:
                snap = lists.load_snapshot(DATA)
                return self._json(200, {"ok": True, "api": API_VERSION,
                                        "actions": ["watch", "block", "unwatch", "unblock",
                                                    "resolve", "undo", "mute"],
                                        "revision": snap["revision"]})
            except lists.StateError as exc:
                return self._json(200, {"ok": False, "api": API_VERSION,
                                        "error": exc.message})
        if path == "/state":
            try:
                return self._json(200, {"ok": True, **lists.load_snapshot(DATA)})
            except lists.StateError as exc:
                return self._json(exc.http_status, {"ok": False, "error": exc.message})
        return self._json(404, {"ok": False, "error": "not found"})

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 2_000_000:
                raise ValueError("payload too large")
            return json.loads(self.rfile.read(length) or b"{}")
        except Exception as exc:  # noqa: BLE001
            raise lists.StateError("bad_json", "请求不是合法 JSON：%s" % exc, 400)

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            payload = self._read_json()
            if path == "/action":
                return self._action(payload)
            if path == "/batch":
                return self._batch(payload)
            if path == "/add":
                return self._legacy_add(payload)
            if path == "/sync-preview":
                preview = lists.preview_sync(DATA, payload)
                preview["text"] = lists.format_sync_preview(preview)
                return self._json(200, preview)
            return self._json(404, {"ok": False, "error": "not found"})
        except lists.StateError as exc:
            return self._json(exc.http_status, {"ok": False, "error": exc.message,
                                                "code": exc.code, "message": exc.message})
        except Exception as exc:  # noqa: BLE001
            print("[server] 未预期异常：%r" % exc, flush=True)
            return self._json(500, {"ok": False, "error": "内部错误：%s" % exc})

    def _wait_rebuild(self, revision, applied_or_replayed):
        coord = self.server.coordinator
        if not applied_or_replayed:
            return "skipped"
        return coord.request(revision)

    def _action(self, payload):
        action = str(payload.get("action") or payload.get("type") or "").strip()
        repo = str(payload.get("repo") or "").strip()
        if action in ("watch", "block", "unwatch", "unblock", "resolve") and not REPO_RE.match(repo):
            raise lists.StateError("bad_repo", "仓库要写成 owner/name", 400)
        res = lists.transition(
            DATA, repo, action, op_id=payload.get("op_id"),
            expected_from=payload.get("expected_from"), source="page",
            choice=payload.get("choice"), target_op=payload.get("target_op"))
        res["rebuild"] = self._wait_rebuild(res.get("revision", 0),
                                             res.get("applied") or res.get("replayed"))
        print("[%s] %s %s -> rev%s 写入=%s 重绘=%s" %
              (datetime.now().strftime("%H:%M:%S"), action, repo or "(撤销)",
               res.get("revision"), res.get("applied"), res.get("rebuild")), flush=True)
        return self._json(200, res)

    def _batch(self, payload):
        ops = payload.get("ops")
        if not isinstance(ops, list) or len(ops) > 200:
            raise lists.StateError("bad_batch", "ops 必须是 1–200 项的列表", 400)
        results, last_rev, last_undo, applied = [], 0, None, 0
        for index, op in enumerate(ops):
            if not isinstance(op, dict):
                results.append({"ok": False, "op_id": None, "code": "bad_op",
                                "message": "第 %d 项不是对象" % (index + 1)})
                continue
            action = str(op.get("action") or "").strip()
            repo = str(op.get("repo") or "").strip()
            op_id = op.get("op_id") or "batch-%d-%s" % (index, datetime.now().timestamp())
            try:
                if action in ("watch", "block", "unwatch", "unblock", "resolve") and not REPO_RE.match(repo):
                    raise lists.StateError("bad_repo", "仓库要写成 owner/name", 400)
                res = lists.transition(
                    DATA, repo, action, op_id=op_id,
                    expected_from=op.get("expected_from"), source="page-batch",
                    choice=op.get("choice"), target_op=op.get("target_op"))
                item = {k: res.get(k) for k in ("ok", "saved", "applied", "replayed", "op_id",
                                                "undo_op_id", "from_state", "to_state",
                                                "revision", "message")}
                item["ok"] = True
                results.append(item)
                if res.get("applied"):
                    applied += 1
                if res.get("applied") or res.get("replayed"):
                    last_rev = max(last_rev, int(res.get("revision") or 0))
                    if res.get("undo_op_id"):
                        last_undo = res.get("undo_op_id")
            except lists.StateError as exc:
                results.append({"ok": False, "op_id": op_id, "code": exc.code,
                                "message": exc.message})
        rebuild = self.server.coordinator.request(last_rev) if last_rev else "skipped"
        try:
            snap = lists.load_snapshot(DATA)
        except lists.StateError as exc:
            return self._json(exc.http_status, {"ok": False, "error": exc.message})
        fail_n = sum(1 for r in results if not r.get("ok"))
        msg = ("已写入 %d 项暂存操作，页面已更新。" % applied) if applied else "没有新的名单改动。"
        if fail_n:
            msg += "另有 %d 项状态冲突未写入。" % fail_n
        return self._json(200, {"ok": True, "saved": True, "results": results,
                                "applied_count": applied, "rebuild": rebuild,
                                "undo_op_id": last_undo, "message": msg, "state": snap})

    def _legacy_add(self, payload):
        kind = str(payload.get("type") or "").strip()
        if kind == "mute":
            url = str(payload.get("url") or "").strip()
            if not URL_RE.match(url):
                raise lists.StateError("bad_url", "url 不合法", 400)
            added = mute_url(url)
            rebuild = self.server.coordinator.request_force()
            return self._json(200, {"ok": True, "api": API_VERSION, "added": added,
                                    "rebuild": rebuild, "file": MUTE_FILE})
        if kind not in FILES:
            raise lists.StateError("bad_type", "type 只能是 watch / block / mute", 400)
        repo = str(payload.get("repo") or "").strip()
        if not REPO_RE.match(repo):
            raise lists.StateError("bad_repo", "仓库要写成 owner/name", 400)
        res = lists.transition(DATA, repo, "watch" if kind == "watch" else "block",
                               op_id=payload.get("op_id"), expected_from=payload.get("expected_from"),
                               source="page-legacy")
        res["rebuild"] = self._wait_rebuild(res.get("revision", 0),
                                             res.get("applied") or res.get("replayed"))
        return self._json(200, {"ok": True, "saved": True, "added": res.get("applied"),
                                "rebuild": res.get("rebuild"), "file": FILES[kind],
                                "revision": res.get("revision"), "state": res.get("state"),
                                "message": res.get("message"), "undo_op_id": res.get("undo_op_id")})


def main():
    ap = argparse.ArgumentParser(description="日报本地按钮服务")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    if args.host not in ("127.0.0.1", "localhost"):
        print("安全限制：只允许监听 127.0.0.1", file=sys.stderr)
        return 2
    try:
        httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        print("端口 %d 起不来（可能已在运行）：%s" % (args.port, exc), file=sys.stderr)
        return 1
    coord = RebuildCoordinator()
    coord.port = args.port
    httpd.coordinator = coord
    if coord.rendered < 0:
        coord.rendered = 0
    print("日报本地服务 v2 已启动：http://%s:%d  （Ctrl+C 停止）" % (args.host, args.port), flush=True)
    print("按钮、撤销、离线补同步共用唯一名单状态机；重绘忙时会合并并补绘。", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
