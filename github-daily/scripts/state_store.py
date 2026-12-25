#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""名单的唯一状态机。

页面按钮、命令行和跨设备同步都从这里改名单，避免同时出现在关注与屏蔽里。
权威数据在 data/list_state.json；blacklist.json / watchlist.json 仍会同步写出，
供旧脚本和阅读者使用。首次运行会从这两份旧名单建立状态，不删除任何备注。

这里不碰网络，也不渲染日报。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX fallback
    msvcrt = None
try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

STATE_FILE = "list_state.json"
BLACKLIST_FILE = "blacklist.json"
WATCHLIST_FILE = "watchlist.json"
LOCK_FILE = ".list_state.lock"
MAX_OPS = 600
INTERNAL_KEYS = {"state", "watch_meta", "block_meta", "watch", "block"}
_THREAD_LOCK = threading.RLock()


class StateError(Exception):
    """可向 CLI / HTTP 调用方解释的名单错误。"""

    def __init__(self, code, message, http_status=409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def _load_raw(path, default):
    try:
        with open(path, encoding="utf-8-sig") as f:
            value = json.load(f)
        return value
    except FileNotFoundError:
        return copy.deepcopy(default)
    except (OSError, ValueError) as exc:
        raise StateError("bad_json", "%s 无法读取：%s" % (path.name, exc), 500)


def _repos_doc(path):
    doc = _load_raw(path, {"repos": {}})
    if not isinstance(doc, dict) or not isinstance(doc.get("repos"), dict):
        return {"repos": {}}
    return doc


def atomic_write_text(path, text, encoding="utf-8"):
    """写完整个文件后原子替换，避免中断留下半份 JSON / HTML。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".%s." % path.name, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(text)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj):
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


@contextmanager
def data_lock(data_dir):
    """同进程线程互斥 + 跨进程文件锁。只在短时间内持有。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / LOCK_FILE
    with _THREAD_LOCK:
        fh = open(lock_path, "a+b")
        locked = False
        deadline = time.monotonic() + 8.0
        try:
            while True:
                try:
                    fh.seek(0)
                    if msvcrt is not None:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    elif fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    else:
                        pass
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise StateError("busy", "名单正在被另一个操作写入，请稍后重试", 503)
                    time.sleep(0.05)
            yield
        finally:
            if locked:
                try:
                    fh.seek(0)
                    if msvcrt is not None:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    elif fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            fh.close()


def _state_from_entry(entry_or_none):
    if not isinstance(entry_or_none, dict):
        return "normal"
    return entry_or_none.get("state") or "normal"


def _strip_internal(entry):
    return {k: copy.deepcopy(v) for k, v in (entry or {}).items() if k not in INTERNAL_KEYS}


def _now_iso(now=None):
    value = now or datetime.now().astimezone()
    if isinstance(value, str):
        return value
    return value.isoformat(timespec="seconds")


def _today(now=None):
    value = now or datetime.now().astimezone()
    if isinstance(value, str):
        return value[:10]
    return value.strftime("%Y-%m-%d")


def _bootstrap(bl, wl):
    """把旧的互斥名单读成状态。旧冲突原样保存，等用户逐项选择。"""
    repos = {}
    for repo, entry in (wl.get("repos") or {}).items():
        clean = copy.deepcopy(entry) if isinstance(entry, dict) else {}
        clean["state"] = "watch"
        repos[repo] = clean
    for repo, entry in (bl.get("repos") or {}).items():
        clean = copy.deepcopy(entry) if isinstance(entry, dict) else {}
        if repo in repos:
            watch_entry = _strip_internal(repos[repo])
            repos[repo] = {"state": "conflict", "watch": watch_entry,
                           "block": _strip_internal(clean)}
        else:
            clean["state"] = "block"
            repos[repo] = clean
    return {"schema": 1, "revision": 0, "updated_at": None, "repos": repos, "ops": []}


def _overlay_watch_notes(state, wl):
    """DSH 会直接写 watchlist.json 的 note/changes；这些字段是元数据，不是名单状态。

    权威状态是 list_state.json；把 watchlist.json 的最新备注合回来，避免服务进程
    或本模块缓存覆盖助手刚写好的中文说明。成员关系不从镜像里猜。
    """
    for repo, entry in state.get("repos", {}).items():
        if entry.get("state") != "watch":
            continue
        mirror = (wl.get("repos") or {}).get(repo)
        if isinstance(mirror, dict):
            clean = copy.deepcopy(mirror)
            clean["state"] = "watch"
            state["repos"][repo] = clean


def _load_state_unlocked(data_dir):
    data_dir = Path(data_dir)
    canonical = data_dir / STATE_FILE
    if canonical.exists():
        state = _load_raw(canonical, {})
        if not isinstance(state, dict) or not isinstance(state.get("repos"), dict):
            raise StateError("bad_state", "list_state.json 结构损坏，已停止写入", 500)
        state.setdefault("schema", 1)
        state.setdefault("revision", 0)
        state.setdefault("ops", [])
        _overlay_watch_notes(state, _repos_doc(data_dir / WATCHLIST_FILE))
        return state
    return _bootstrap(_repos_doc(data_dir / BLACKLIST_FILE),
                      _repos_doc(data_dir / WATCHLIST_FILE))


def _mirror_docs(state):
    bl, wl = {"repos": {}}, {"repos": {}}
    for repo, raw_entry in (state.get("repos") or {}).items():
        entry = raw_entry or {}
        st = entry.get("state") or "normal"
        if st == "watch":
            wl["repos"][repo] = _strip_internal(entry)
        elif st == "block":
            # blacklist.json 一直是 {since: ...}；保留这一段兼容旧脚本。
            bl["repos"][repo] = _strip_internal(entry)
        elif st == "conflict":
            # 旧冲突在用户选择前不动，两份镜像都保留原值。
            if isinstance(entry.get("watch"), dict):
                wl["repos"][repo] = copy.deepcopy(entry["watch"])
            if isinstance(entry.get("block"), dict):
                bl["repos"][repo] = copy.deepcopy(entry["block"])
    return bl, wl


def _persist_unlocked(data_dir, state):
    data_dir = Path(data_dir)
    bl, wl = _mirror_docs(state)
    # 镜像只是兼容视图；最后原子替换 list_state.json 才是提交点。
    atomic_write_json(data_dir / BLACKLIST_FILE, bl)
    atomic_write_json(data_dir / WATCHLIST_FILE, wl)
    atomic_write_json(data_dir / STATE_FILE, state)


def effective_docs(state):
    """命令行编排用的老格式视图：只包含已确定的状态，冲突不冒充关注或屏蔽。"""
    bl, wl = {"repos": {}}, {"repos": {}}
    for repo, entry in (state.get("repos") or {}).items():
        st = _state_from_entry(entry)
        if st == "block":
            bl["repos"][repo] = _strip_internal(entry)
        elif st == "watch":
            wl["repos"][repo] = _strip_internal(entry)
    return bl, wl


def snapshot(state):
    bl, wl = effective_docs(state)
    conflicts = sorted(k for k, v in state.get("repos", {}).items()
                       if _state_from_entry(v) == "conflict")
    states = {}
    for k, v in state.get("repos", {}).items():
        st = _state_from_entry(v)
        if st in ("watch", "block", "conflict"):
            states[k] = st
    return {
        "date": _today(),
        "revision": int(state.get("revision") or 0),
        "blacklist": sorted(bl["repos"]),
        "watch": sorted(wl["repos"]),
        "conflicts": conflicts,
        "states": states,
    }


def load_snapshot(data_dir):
    with data_lock(data_dir):
        return snapshot(_load_state_unlocked(data_dir))


def effective_lists(data_dir):
    with data_lock(data_dir):
        return effective_docs(_load_state_unlocked(data_dir))


def _state_name(state, repo):
    return _state_from_entry((state.get("repos") or {}).get(repo))


def _op_reply(state, op, applied, message, replayed=False):
    snap = snapshot(state)
    undo_id = None
    if applied and op and op.get("applied") and op.get("action") != "undo":
        undo_id = op.get("id")
    return {
        "ok": True,
        "saved": True,
        "applied": bool(applied),
        "replayed": bool(replayed),
        "op_id": (op or {}).get("id"),
        "undo_op_id": undo_id,
        "from_state": (op or {}).get("from"),
        "to_state": (op or {}).get("to"),
        "revision": snap["revision"],
        "message": message,
        "state": snap,
    }


def _message(action, repo, from_s, to_s):
    if from_s == to_s:
        if to_s == "watch":
            return "已在关注名单：%s" % repo
        if to_s == "block":
            return "已在屏蔽名单：%s" % repo
        return "该项目当前没有关注或屏蔽：%s" % repo
    if action == "watch":
        if from_s == "block":
            return "已从屏蔽转为关注：%s（原关注备注已恢复）" % repo
        return "已加入关注名单：%s" % repo
    if action == "block":
        if from_s == "watch":
            return "已从关注转为屏蔽：%s（原备注已保留，可撤销）" % repo
        return "已加入屏蔽名单：%s" % repo
    if action == "unwatch":
        return "已取消关注：%s" % repo
    if action == "unblock":
        return "已解除屏蔽：%s" % repo
    if action == "resolve":
        return "已解决旧冲突：%s → %s" % (repo, to_s)
    if action == "undo":
        return "已撤销：%s 恢复为 %s" % (repo, to_s)
    return "%s → %s：%s" % (from_s, to_s, repo)


def _find_op(state, op_id):
    if not op_id:
        return None
    for op in reversed(state.get("ops") or []):
        if op.get("id") == op_id:
            return op
    return None


def _append_op(state, op):
    ops = state.setdefault("ops", [])
    ops.append(op)
    if len(ops) > MAX_OPS:
        del ops[: len(ops) - MAX_OPS]


def _write_state(data_dir, state):
    state["updated_at"] = _now_iso()
    _persist_unlocked(data_dir, state)


def transition(data_dir, repo, action, op_id=None, expected_from=None,
               source="cli", choice=None, target_op=None, now=None):
    """唯一的状态转换入口。

    action: watch / block / unwatch / unblock / resolve / undo
    choice: resolve 时的 normal / watch / block
    expected_from: 页面离线操作发出时看到的状态；磁盘已被别的操作改过则拒绝覆盖。
    """
    repo = (repo or "").strip()
    action = (action or "").strip()
    if action not in ("watch", "block", "unwatch", "unblock", "resolve", "undo"):
        raise StateError("bad_action", "未知操作：%s" % action, 400)
    with data_lock(data_dir):
        state = _load_state_unlocked(data_dir)
        op_id = op_id or "op-" + uuid.uuid4().hex
        replay = _find_op(state, op_id)
        if replay is not None:
            # 重试同一个 op_id：不重复执行。状态若已后来被别的操作改动，绝不假称再次成功。
            now_s = _state_name(state, repo)
            was = replay.get("to")
            if replay.get("applied") and now_s != was:
                return _op_reply(state, replay, False,
                                 "该操作此前已执行，但 %s 随后又被修改为 %s" % (repo, now_s), True)
            return _op_reply(state, replay, bool(replay.get("applied")),
                             "该操作此前已处理：" + (replay.get("message") or ""), True)
        if action == "undo":
            ops = state.get("ops") or []
            target_index = None
            for i in range(len(ops) - 1, -1, -1):
                if target_op and ops[i].get("id") == target_op:
                    target_index = i
                    break
            if target_index is None or not ops[target_index].get("applied"):
                raise StateError("undo_not_found", "找不到可撤销的操作", 404)
            target = ops[target_index]
            repo = target.get("repo") or repo
            later = [x for x in ops[target_index + 1:]
                     if x.get("applied") and x.get("repo") == repo]
            if later:
                raise StateError("stale_undo",
                                 "该操作之后 %s 又有 %d 次已生效的操作，不能越级撤销；请从最近一次操作撤销"
                                 % (repo, len(later)))
            current_entry = copy.deepcopy((state.get("repos") or {}).get(repo))
            cur = _state_from_entry(current_entry)
            if cur != target.get("to"):
                raise StateError("stale_undo",
                                 "该操作之后 %s 的状态已变化（当前 %s），不能直接撤销覆盖；请重新选择" % (repo, cur))
            before = copy.deepcopy(target.get("before"))
            after_current = copy.deepcopy(target.get("after"))
            target_from = target.get("from") or "normal"
            if before is None:
                state.setdefault("repos", {}).pop(repo, None)
            else:
                state.setdefault("repos", {})[repo] = before
            state["revision"] = int(state.get("revision") or 0) + 1
            msg = _message("undo", repo, cur, target_from)
            op = {"id": op_id, "action": "undo", "repo": repo, "source": source,
                  "at": _now_iso(now), "applied": True, "undo_of": target.get("id"),
                  "from": cur, "to": target_from, "before": after_current,
                  "after": copy.deepcopy(before), "revision": state["revision"],
                  "message": msg}
            _append_op(state, op)
            _write_state(data_dir, state)
            return _op_reply(state, op, True, msg)

        current_entry = copy.deepcopy((state.get("repos") or {}).get(repo))
        current = _state_from_entry(current_entry)
        norm = (expected_from or "").strip().lower()
        if norm == "blacklist":
            norm = "block"
        if norm == "watched":
            norm = "watch"
        if action == "resolve":
            if current != "conflict":
                raise StateError("not_conflict", "%s 当前不是旧冲突，无需裁决" % repo)
            choice = (choice or "").strip().lower()
            if choice not in ("normal", "watch", "block"):
                raise StateError("bad_choice", "裁决只能是 normal / watch / block", 400)
            target_state = choice
        elif action == "watch":
            target_state = "watch"
        elif action == "block":
            target_state = "block"
        elif action == "unwatch":
            target_state = "normal"
            if current not in ("watch", "normal"):
                if current == "conflict":
                    raise StateError("conflict_requires_resolution",
                                     "%s 是旧名单冲突，请先用 resolve 明确选择" % repo)
                raise StateError("wrong_state", "%s 当前是屏蔽，不是关注；如需解除请用 unblock" % repo)
        elif action == "unblock":
            target_state = "normal"
            if current not in ("block", "normal"):
                if current == "conflict":
                    raise StateError("conflict_requires_resolution",
                                     "%s 是旧名单冲突，请先用 resolve 明确选择" % repo)
                raise StateError("wrong_state", "%s 当前是关注，不是屏蔽；如需取消关注请用 unwatch" % repo)
        else:  # pragma: no cover - action list checked above
            raise StateError("bad_action", "未知操作：%s" % action, 400)

        if current == "conflict" and action != "resolve":
            raise StateError("conflict_requires_resolution",
                             "%s 同时出现在旧关注与旧屏蔽里，请先用 resolve 明确选择" % repo)

        if norm and current != norm and current != target_state:
            raise StateError("stale_operation",
                             "%s 的状态已从你操作时的 %s 变为 %s；未覆盖，请刷新后再选" % (repo, norm, current))
        if target_state == current:
            msg = _message(action, repo, current, target_state)
            # 幂等 no-op 也记入操作日志，重试同一 op_id 不产生副作用。
            op = {"id": op_id, "action": action, "repo": repo, "source": source,
                  "at": _now_iso(now), "applied": False, "from": current,
                  "to": target_state, "before": current_entry, "after": current_entry,
                  "revision": int(state.get("revision") or 0), "message": msg}
            _append_op(state, op)
            _write_state(data_dir, state)
            return _op_reply(state, op, False, msg)

        today = _today(now)
        new_entry = None
        if target_state == "normal":
            new_entry = None
        elif target_state == "watch":
            if action == "resolve" and current == "conflict":
                wm = copy.deepcopy(current_entry.get("watch") or {})
            elif current == "block":
                wm = copy.deepcopy(current_entry.get("watch_meta") or {})
            else:
                wm = {}
            wm = wm if isinstance(wm, dict) else {}
            wm = _strip_internal(wm)
            wm.setdefault("since", today)
            wm.setdefault("note", "")
            wm["state"] = "watch"
            new_entry = wm
        elif target_state == "block":
            if action == "resolve" and current == "conflict":
                bm = copy.deepcopy(current_entry.get("block") or {})
                bm = _strip_internal(bm)
                bm.setdefault("since", today)
                bm["state"] = "block"
                # 保留旧关注那一边的备注，之后转回关注或撤销仍可用。
                wm = copy.deepcopy(current_entry.get("watch") or {})
                if wm:
                    bm["watch_meta"] = wm
                new_entry = bm
            else:
                wm = None
                if current == "watch" and current_entry:
                    wm = _strip_internal(current_entry)
                elif current_entry and isinstance(current_entry.get("watch_meta"), dict):
                    wm = copy.deepcopy(current_entry["watch_meta"])
                new_entry = {"state": "block", "since": today}
                if wm:
                    new_entry["watch_meta"] = wm
        else:  # pragma: no cover
            raise StateError("bad_state", "无法转换到 %s" % target_state, 400)

        if new_entry is None:
            state.setdefault("repos", {}).pop(repo, None)
        else:
            state.setdefault("repos", {})[repo] = new_entry
        state["revision"] = int(state.get("revision") or 0) + 1
        msg = _message(action, repo, current, target_state)
        op = {"id": op_id, "action": action, "repo": repo, "source": source,
              "at": _now_iso(now), "applied": True,
              "from": current, "to": target_state,
              "before": current_entry if current_entry else None,
              "after": copy.deepcopy(new_entry), "revision": state["revision"],
              "message": msg}
        _append_op(state, op)
        _write_state(data_dir, state)
        return _op_reply(state, op, True, msg)


def undo_latest(data_dir, op_id=None, source="cli"):
    with data_lock(data_dir):
        state = _load_state_unlocked(data_dir)
        target = None
        for op in reversed(state.get("ops") or []):
            if op.get("applied") and op.get("repo"):
                target = op
                break
        if not target:
            raise StateError("undo_not_found", "还没有可撤销的名单操作", 404)
    return transition(data_dir, target["repo"], "undo", op_id=op_id or "undo-" + uuid.uuid4().hex,
                      source=source, target_op=target["id"])


def _sync_states_from_arrays(doc):
    watch = doc.get("watch")
    block = doc.get("block")
    if not isinstance(watch, list) or not isinstance(block, list):
        raise StateError("bad_sync", "同步包缺少 base/desired 的 watch 或 block 列表", 400)
    out = {}
    for r in block:
        if isinstance(r, str) and r.strip():
            out[r.strip()] = "block"
    for r in watch:
        if isinstance(r, str) and r.strip():
            rr = r.strip()
            if rr in out:
                raise StateError("bad_sync", "同步包让 %s 同时成为关注与屏蔽" % rr, 400)
            out[rr] = "watch"
    return out


def validate_sync_package(package):
    if not isinstance(package, dict) or package.get("format") != "github-daily-sync":
        raise StateError("bad_sync", "不是 github-daily-sync 同步包", 400)
    if package.get("version") != 2:
        raise StateError("bad_sync", "只支持第 2 版同步包", 400)
    base = _sync_states_from_arrays(package.get("base") or {})
    desired = _sync_states_from_arrays(package.get("desired") or {})
    return base, desired


def preview_sync(data_dir, package):
    base, desired = validate_sync_package(package)
    with data_lock(data_dir):
        state = _load_state_unlocked(data_dir)
        snap = snapshot(state)
        local = {}
        for k, v in snap["states"].items():
            local[k] = v
        all_keys = sorted(set(base) | set(desired) | set(local))
        safe, conflicts, already = [], [], []
        for repo in all_keys:
            b = base.get(repo, "normal")
            d = desired.get(repo, "normal")
            cur = local.get(repo, "normal")
            if d == b:
                continue
            if cur == d:
                already.append({"repo": repo, "state": d})
            elif cur == b:
                safe.append({"repo": repo, "from": cur, "to": d})
            else:
                conflicts.append({"repo": repo, "base": b, "local": cur, "incoming": d})
    return {"ok": True, "local_revision": snap["revision"],
            "base_revision": package.get("base_revision"),
            "safe": safe, "already": already, "conflicts": conflicts}


def apply_sync(data_dir, package):
    """只应用三方合并安全的项；冲突留空，绝不静默覆盖本机的新选择。"""
    preview = preview_sync(data_dir, package)
    applied = []
    digest = hashlib.sha256(json.dumps(package, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    for item in preview["safe"]:
        repo, target = item["repo"], item["to"]
        action = {"watch": "watch", "block": "block", "normal": "unwatch"}[target]
        op_id = "sync-%s-%s" % (digest, repo)
        # normal 可能是从屏蔽解除，使用 unblock 更准确，也便于日志阅读。
        if target == "normal" and item.get("from") == "block":
            action = "unblock"
        res = transition(data_dir, repo, action, op_id=op_id, source="sync")
        applied.append({"repo": repo, "from": res.get("from_state"), "to": res.get("to_state"),
                        "applied": res.get("applied"), "message": res.get("message")})
    return {"ok": True, "applied": applied, "conflicts": preview["conflicts"],
            "already": preview["already"], "state": load_snapshot(data_dir)}


def format_sync_preview(preview):
    lines = []
    lines.append("同步预览（同步包基线 r%s，本机 r%s）" %
                 (preview.get("base_revision"), preview.get("local_revision")))
    if preview["safe"]:
        lines.append("可安全应用 %d 项：" % len(preview["safe"]))
        for it in preview["safe"]:
            lines.append("  %s: %s → %s" % (it["repo"], it["from"], it["to"]))
    else:
        lines.append("没有可安全应用的新变更。")
    if preview["already"]:
        lines.append("本机已是目标状态 %d 项。" % len(preview["already"]))
    if preview["conflicts"]:
        lines.append("冲突 %d 项（未覆盖，需逐项确认）：" % len(preview["conflicts"]))
        for it in preview["conflicts"]:
            lines.append("  %s: 同步包基线=%s，本机=%s，旧包想改为=%s" %
                         (it["repo"], it["base"], it["local"], it["incoming"]))
        lines.append("  请确认后在命令行用 --watch / --block / --unwatch / --unblock 明确选择。")
    return "\n".join(lines) + "\n"
