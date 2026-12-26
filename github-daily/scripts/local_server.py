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
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN_DAILY = ROOT / "scripts" / "run_daily.py"
sys.path.insert(0, str(ROOT / "scripts"))
import state_store as lists  # noqa: E402

import publication

API_VERSION = publication.API_VERSION
HOME = publication.runtime_home(ROOT)
DATA = HOME / "data"
INSTANCE = publication.identity(HOME)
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


def mute_url(url, *, muted=True):
    """隐藏或恢复指定外链，共用同一把锁，保留其余链接和扩展字段。"""
    with lists.data_lock(DATA):
        path = DATA / MUTE_FILE
        doc = lists.read_muted(path)
        links = doc["links"]
        if (url in links) == muted:
            return False
        if muted:
            links.append(url)
        else:
            doc["links"] = [item for item in links if item != url]
        lists.atomic_write_json(path, doc)
        return True


def _rendered_revision():
    with lists.data_lock(DATA):
        ctx = _load(DATA / "render_context.json", {}) or {}
        revision = ctx.get("list_revision") if isinstance(ctx, dict) else None
        if type(revision) is not int or revision < 0:
            return None
        state = lists._read_only_state(DATA)
        if revision > state["revision"] or ctx.get("list_history_id") != lists._history_id(state, revision):
            return None
        return revision


class RebuildCoordinator:
    """把并发重绘合并成最少轮次，并让 HTTP 调用在对应 revision 出页面后返回。"""

    def __init__(self, outdir, timeout=210):
        self.outdir = Path(outdir).expanduser().resolve()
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
            # 空闲期间可能恢复了旧备份。仅在复用已有结果时重读，不让上一轮
            # 的高版本挡住新的重绘，也不把另一条历史的同号页面当作已发布。
            if not self.running:
                self.wanted = 0
                if self.rendered >= revision:
                    current = _rendered_revision()
                    self.rendered = current if current is not None else -1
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
            if not self.running:
                self.wanted = 0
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
        env["GITHUB_DAILY_SERVER_PORT"] = str(self.port)
        env["GITHUB_DAILY_SERVICE_REDRAW"] = INSTANCE
        # 重绘阶段不递归启动/探测自己；触发它的服务已经活着。
        proc = subprocess.run(
            [sys.executable, str(RUN_DAILY), "--offline", "--outdir", str(self.outdir)],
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
                got = _rendered_revision() if self._run_build() else None
            except Exception as exc:  # noqa: BLE001
                print("[rebuild] 异常：%s" % exc, flush=True)
                got = None
            with self.cond:
                # target 在启动子进程前就已落盘。只为生成期间新增的请求补绘，
                # 结果缺失或旧于目标时停止，让用户检查后手动重试。
                if got is not None and got >= target:
                    self.rendered = got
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
    server_version = "GitHubDailyLocal/3.0"

    def _headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")

    def _origin_ok(self, *, post=False):
        host = "127.0.0.1:%d" % self.server.server_port
        origin = self.headers.get("Origin")
        return (self.headers.get("Host") == host
                and (origin == "http://" + host or (not post and origin is None)))

    def _allowed(self, *, issue=False, post=False):
        if (not self._origin_ok(post=post)
                or self.headers.get("X-GD-Instance") != INSTANCE
                or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
            return False
        if issue:
            return True
        with self.server.session_lock:
            expiry = self.server.sessions.pop(self.headers.get("X-GD-Token"), 0)
        return expiry > time.monotonic()

    def _new_session(self):
        # 每次操作先由同源页面取一次性令牌，不进 HTML、URL、日志或磁盘。
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self.server.session_lock:
            sessions = self.server.sessions
            for old in [k for k, expiry in sessions.items() if expiry <= now]:
                del sessions[old]
            if len(sessions) >= 256:
                sessions.pop(next(iter(sessions)))
            sessions[token] = now + 60
        return self._json(200, {"ok": True, "instance": INSTANCE, "token": token,
                                "offline_rebuild": True})

    def _denied(self):
        # Windows 在套接字残留未读体时可能直接复位连接。
        length = self.headers.get("Content-Length", "")
        if length.isdecimal() and len(length) <= 5:
            self.connection.settimeout(2)
            self.rfile.read(int(length))
        self._json(403, {"ok": False, "error": "请求与本机交互页不匹配，请重新打开当前副本的交互页。"})

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._headers()
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), fmt % args), flush=True)

    def do_OPTIONS(self):
        self._denied()

    def _report(self):
        try:
            with lists.data_lock(DATA):
                pending = any(DATA.glob(".daily-publish-*.tmp/pending.json"))
                if not pending:
                    html = (DATA / "latest.html").read_text(encoding="utf-8")
                    snapshot, _, _ = lists.inspect_lists(DATA)
            if pending:
                return self._json(503, {"ok": False, "error": "发布中断，请先重新生成日报。"})
            marker = re.search(r'window\.__GD_LISTS__ = (\{.*?\});</script>', html)
            info = json.loads(marker.group(1)) if marker else {}
        except lists.StateError as exc:
            return self._json(503, {"ok": False, "error": exc.message})
        except (OSError, ValueError):
            info = {}
        if info.get("instance") != INSTANCE:
            return self._json(409, {"ok": False, "error": "请先用当前版本重绘本机日报。"})
        # 手动启动指定端口时，交互页跟随服务端口，不信任存档中原机器的地址。
        info["server_port"] = self.server.server_port
        # 只提示落后，保留页面原版本以拒绝过期操作。
        info["stale"] = (info.get("revision") != snapshot["revision"]
                         or info.get("history_id") != snapshot.get("history_id"))
        html = html[:marker.start(1)] + json.dumps(info).replace("</", "<\\/") + html[marker.end(1):]
        nonce = secrets.token_urlsafe(24)
        for tag in ('<script id="gd-lists">', '<script id="daily-ext-js">', '<script id="gd-image">'):
            if html.count(tag) != 1:
                return self._json(409, {"ok": False, "error": "日报模板需要重绘"})
            html = html.replace(tag, tag[:-1] + ' nonce="%s">' % nonce)
        body = html.encode("utf-8")
        self.send_response(200)
        self._headers()
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'nonce-%s'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src data:; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'" % nonce)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if not self._origin_ok():
            return self._denied()
        if path == "/ping":
            return self._json(200, {"ok": True, "api": API_VERSION, "instance": INSTANCE,
                                    "offline_rebuild": True, "split_home": HOME != ROOT})
        if path == "/report/" + INSTANCE:
            return self._report()
        if path == "/session":
            return self._new_session() if self._allowed(issue=True) else self._denied()
        if path in ("/state", "/sync-export", "/muted-links"):
            if not self._allowed():
                return self._denied()
            try:
                if path == "/muted-links":
                    with lists.data_lock(DATA):
                        links = lists.read_muted(DATA / MUTE_FILE)["links"]
                    return self._json(200, {"ok": True, "links": links})
                if path == "/sync-export":
                    return self._json(200, lists.export_sync(DATA))
                return self._json(200, {"ok": True, **lists.load_snapshot(DATA)})
            except lists.StateError as exc:
                return self._json(exc.http_status, {"ok": False, "error": exc.message})
            except OSError:
                return self._json(500, {"ok": False, "error": "无法读取本机名单，请稍后重试。"})
        return self._json(404, {"ok": False, "error": "not found"})

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 2_000_000 or self.headers.get_content_type() != "application/json":
                raise ValueError("payload too large")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("JSON 对象格式错误")
            return body
        except Exception as exc:  # noqa: BLE001
            raise lists.StateError("bad_json", "请求不是合法 JSON：%s" % exc, 400)

    def do_POST(self):
        if not self._allowed(post=True):
            return self._denied()
        path = self.path.split("?")[0]
        try:
            payload = self._read_json()
            if path == "/rebuild":
                # 仅使用本机缓存，不接收名单、输出目录或其他命令行参数。
                return self._json(200, {"ok": True, "rebuild": self.server.coordinator.request_force()})
            if path == "/action":
                return self._action(payload)
            if path == "/batch":
                return self._batch(payload)
            if path == "/unmute":
                return self._change_mute(payload, muted=False)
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
            expected_revision=payload.get("expected_revision"),
            expected_history_id=payload.get("expected_history_id"),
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
        # 同一仓库的后续操作只能接上已确认的直接前项，不能使用整份名单的最新版本。
        chain = {}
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
                key = lists.repo_key(repo) if repo else ""
                previous = chain.pop(key, None)
                expected = op.get("expected_from")
                revision = op.get("expected_revision")
                history_id = op.get("expected_history_id")
                if op.get("after_op") is not None:
                    if (not previous or previous["op_id"] != op["after_op"]
                            or previous["confirmed_revision"] is None
                            or previous["to_state"] != expected):
                        raise lists.StateError("stale_operation", "前一项选择未确认，请核对名单后再选")
                    revision = previous["confirmed_revision"]
                    history_id = previous["confirmed_history_id"]
                elif "after_op" not in op and previous and previous["confirmed_revision"] is not None:
                    # 旧版 v3 按同仓顺序串联。它会把大小写别名误判成另一仓库。
                    revision = previous["confirmed_revision"]
                    history_id = previous["confirmed_history_id"]
                    if previous["repo"] != repo:
                        expected = previous["to_state"]
                res = lists.transition(
                    DATA, repo, action, op_id=op_id,
                    expected_from=expected, source="page-batch", expected_revision=revision,
                    expected_history_id=history_id,
                    choice=op.get("choice"), target_op=op.get("target_op"))
                item = {k: res.get(k) for k in ("ok", "saved", "applied", "replayed", "op_id",
                                                "undo_op_id", "from_state", "to_state",
                                                "revision", "op_revision", "message")}
                item["ok"] = True
                # 无变化的操作不授予新的写入基线，尤其不能借重试越过其他设备的修改。
                item["confirmed_revision"] = res["op_revision"] if res.get("applied") else revision
                item["confirmed_history_id"] = res.get("op_history_id") if res.get("applied") else history_id
                chain[key] = {**item, "repo": repo}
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

    def _change_mute(self, payload, *, muted):
        url = payload.get("url")
        if not isinstance(url, str) or not URL_RE.fullmatch(url):
            raise lists.StateError("bad_url", "url 不合法", 400)
        changed = mute_url(url, muted=muted)
        # 上次可能已经写入，但响应丢失或重绘失败。重试仍要刷新成品。
        rebuild = self.server.coordinator.request_force()
        result = {"ok": True, "api": API_VERSION, "rebuild": rebuild, "file": MUTE_FILE}
        result["added" if muted else "removed"] = changed
        return self._json(200, result)

    def _legacy_add(self, payload):
        kind = str(payload.get("type") or "").strip()
        if kind == "mute":
            return self._change_mute(payload, muted=True)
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
    ap.add_argument("--port", type=int, default=publication.port_for(HOME))
    ap.add_argument("--outdir", default=str(publication.default_output(HOME)))
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    try:
        publication.check_destination(ROOT, HOME, args.outdir)
    except ValueError as exc:
        ap.error(str(exc))
    if args.host not in ("127.0.0.1", "localhost"):
        print("安全限制：只允许监听 127.0.0.1", file=sys.stderr)
        return 2
    try:
        # 在接受请求之前完成名单中断恢复。
        with lists.data_lock(DATA):
            pass
    except (OSError, lists.StateError) as exc:
        print("名单恢复失败：%s" % exc, file=sys.stderr)
        return 1
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError as exc:
        print("端口 %d 起不来（可能已在运行）：%s" % (args.port, exc), file=sys.stderr)
        return 1
    httpd.sessions = {}
    httpd.session_lock = threading.Lock()
    coord = RebuildCoordinator(args.outdir)
    coord.port = httpd.server_port
    httpd.coordinator = coord
    if coord.rendered < 0:
        coord.rendered = 0
    print("日报本地服务 v3 已启动：http://127.0.0.1:%d/report/%s" % (coord.port, INSTANCE), flush=True)
    print("按钮、撤销、离线补同步共用唯一名单状态机；重绘忙时会合并并补绘。", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
