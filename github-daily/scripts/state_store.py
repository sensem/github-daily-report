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
import re
import json
import os
import socket
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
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
LIST_JOURNAL = ".list-rollback.tmp"
LIST_FILES = (BLACKLIST_FILE, WATCHLIST_FILE, STATE_FILE)
MAX_OPS = 600
INTERNAL_KEYS = {"state", "watch_meta", "block_meta", "watch", "block"}
_THREAD_LOCK = threading.RLock()
_NO_CHECK = object()
_REPO = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+")


class StateError(Exception):
    """可向 CLI / HTTP 调用方解释的名单错误。"""

    def __init__(self, code, message, http_status=409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def repo_key(repo):
    """名单与同步使用同一个比较键；保存和显示时沿用仓库原名。"""
    if (not isinstance(repo, str) or not _REPO.fullmatch(repo)
            or any(part in (".", "..") for part in repo.split("/"))):
        raise StateError("bad_repo", "仓库要写成 owner/name，请勿粘贴完整网址", 400)
    return repo.lower()


def _repo_names(names):
    found = {}
    for repo in names:
        key = repo_key(repo)
        if key in found and repo != found[key]:
            raise StateError("case_conflict", "名单里 %s 与 %s 仅大小写不同，请核对后再操作" %
                             (found[key], repo))
        found[key] = repo
    return found


def resolve_repo(repo, names):
    """将输入名映射回当前名单中的原拼写，歧义名单不能自动选取一条覆盖。"""
    return _repo_names(names).get(repo_key(repo), repo)


def confirmed_missing(path):
    """文件打不开时独立确认目录项也不存在，权限等其它错误继续抛出。"""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def read_document(path, default, *, originals=None):
    """个人状态只在文件确实不存在时初始化。可重新下载的缓存另行处理。"""
    path = Path(path)
    try:
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read()
        if originals is not None:
            originals[path.name] = text
        value = json.loads(text.removeprefix("\ufeff"))
    except FileNotFoundError as exc:
        if confirmed_missing(path):
            if originals is not None:
                originals[path.name] = None
            return copy.deepcopy(default)
        raise StateError("bad_json", "%s 存在但无法打开，已停止写入" % path.name, 500) from exc
    except (OSError, ValueError) as exc:
        raise StateError("bad_json", "%s 无法读取，已停止写入：%s" % (path.name, exc), 500) from exc
    if not isinstance(value, dict):
        raise StateError("bad_state", "%s 应为 JSON 对象，已停止写入" % path.name, 500)
    return value


def read_muted(path):
    doc = read_document(path, {"links": []})
    links = doc.get("links")
    if not isinstance(links, list) or not all(isinstance(x, str) for x in links):
        raise StateError("bad_state", "%s 的 links 列表无效，已停止写入" % Path(path).name, 500)
    return doc


def _repos_doc(path, originals=None):
    doc = read_document(path, {"repos": {}}, originals=originals)
    if not isinstance(doc.get("repos"), dict) or not all(isinstance(v, dict) for v in doc["repos"].values()):
        raise StateError("bad_state", "%s 的 repos 无效，已停止写入" % path.name, 500)
    return doc


def atomic_write_text(path, text, encoding="utf-8", *, expected=_NO_CHECK):
    """写完整个文件后原子替换，避免中断留下半份 JSON / HTML。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".gd-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        # 临时文件完全落盘后再核对目标，避免等待写盘时覆盖外部编辑。
        if expected is not _NO_CHECK and _list_text(path) != expected:
            raise StateError("changed_file", "%s 发生并发修改，已停止写入" % path.name)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _json_text(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def atomic_write_json(path, obj, *, expected=_NO_CHECK):
    atomic_write_text(path, _json_text(obj), expected=expected)


@contextmanager
def file_lock(data_dir, name, timeout=8.0):
    """进程间文件锁。耗时的生成任务与短时名单操作使用不同锁。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / name
    with (_THREAD_LOCK if name == LOCK_FILE else nullcontext()):
        fh = open(lock_path, "a+b")
        locked = False
        deadline = time.monotonic() + timeout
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
                        raise StateError("busy", "等待 %s 超时，请稍后重试" % name, 503)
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


@contextmanager
def data_lock(data_dir):
    with file_lock(data_dir, LOCK_FILE):
        _recover_lists(Path(data_dir))
        yield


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
    # 只有成对写出的镜像才允许兼容旧工具的原地编辑。单独恢复旧镜像时，
    # 不能用它的内容覆盖主记录，也不能在写其他仓库时抹掉镜像里的另一份备注。
    token = state.get("watch_mirror_id")
    paired = _valid_source(token) and wl.get("mirror_id") == token
    if not paired and wl.get("repos"):
        current = _mirror_docs(state)[1]["repos"]
        for repo, mirror in wl["repos"].items():
            primary = current.get(repo, {})
            if mirror == primary:
                continue
            # 升级前无标识的文件允许补齐空字段，不推断哪一份非空正文更新。
            if (token or wl.get("mirror_id") or repo not in current
                    or any(value and mirror.get(k) != value for k, value in primary.items())):
                raise StateError("stale_mirror", "watchlist.json 与主记录不一致，已保留两份。"
                                 "请先备份并核对备注，再恢复同一批名单。")
    for repo, entry in state.get("repos", {}).items():
        mirror = (wl.get("repos") or {}).get(repo)
        if not isinstance(mirror, dict):
            continue
        if entry.get("state") == "conflict":
            # 撤销裁决可恢复旧冲突，期间手工更新的备注仍属于关注侧。
            entry["watch"] = _strip_internal(mirror)
        elif entry.get("state") == "watch":
            clean = copy.deepcopy(mirror)
            clean["state"] = "watch"
            state["repos"][repo] = clean


def _valid_source(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) is not None


def _valid_sync_heads(heads):
    return isinstance(heads, dict) and all(
        _valid_source(sender) and isinstance(head, dict)
        and type(head.get("revision")) is int and head["revision"] >= 0
        and (head.get("history_id") is None or _valid_source(head["history_id"]))
        for sender, head in heads.items())


def _valid_sync_history(history, revision):
    if not isinstance(history, dict):
        return False
    for key, peers in history.items():
        if key != repo_key(key) or not isinstance(peers, dict) or not peers:
            return False
        for sender, receipt in peers.items():
            if not _valid_source(sender) or not isinstance(receipt, dict):
                return False
            remote, local = receipt.get("remote"), receipt.get("local")
            # local=0 表示只见过远端的相同选择，尚未据此变更过本机名单。
            if type(remote) is not int or remote < 0 or type(local) is not int or not 0 <= local <= revision:
                return False
    return True


def _load_state_unlocked(data_dir, originals=None):
    data_dir = Path(data_dir)
    canonical = data_dir / STATE_FILE
    state = read_document(canonical, None, originals=originals)
    bl = _repos_doc(data_dir / BLACKLIST_FILE, originals)
    wl = _repos_doc(data_dir / WATCHLIST_FILE, originals)
    _repo_names([*bl["repos"], *wl["repos"]])
    if state is not None:
        history = state.get("history_ids", [])
        if (not isinstance(state.get("repos"), dict)
                or not all(isinstance(e, dict) and e.get("state") in ("watch", "block", "conflict")
                           for e in state["repos"].values())
                or not isinstance(state.get("ops", []), list)
                or not isinstance(state.get("last_change", {}), dict)
                or type(state.get("revision", 0)) is not int or state.get("revision", 0) < 0
                or not isinstance(history, list) or len(history) > state.get("revision", 0)
                or not all(_valid_source(token) for token in history)
                or not _valid_sync_heads(state.get("sync_heads", {}))
                or not _valid_sync_history(state.get("sync_seen", {}), state.get("revision", 0))):
            raise StateError("bad_state", "list_state.json 结构损坏，已停止写入", 500)
        state.setdefault("schema", 1)
        state.setdefault("revision", 0)
        state.setdefault("ops", [])
        _repo_names([*state["repos"], *bl["repos"], *wl["repos"]])
        _overlay_watch_notes(state, wl)
        return state
    return _bootstrap(bl, wl)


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


def _list_text(path):
    # 保留原有 BOM、换行与缩进，回滚不重新序列化旧文件。
    if path.is_symlink():
        raise StateError("bad_path", "%s 不能使用符号链接" % path.name, 500)
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        if confirmed_missing(path):
            return None
        raise


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else None


def _recover_lists(root):
    """调用者持有名单锁。仅回滚本次确实替换过的文件，恢复中断也可重试。"""
    journal = root / LIST_JOURNAL
    record = read_document(journal, None)
    if record is None:
        return
    before, after = record.get("before"), record.get("after")
    if (record.get("schema") != 1 or not isinstance(before, dict) or not isinstance(after, dict)
            or set(before) != set(LIST_FILES) or set(after) != set(LIST_FILES)
            or not all(v is None or isinstance(v, str) for v in before.values())
            or record.get("checksum") != _digest(_json_text([before, after]))):
        raise StateError("bad_journal", "名单恢复记录不完整，保留原文件，请检查 %s" % journal.name, 500)
    restore = []
    for name in LIST_FILES:
        path = root / name
        current = _list_text(path)
        if current == before[name]:
            continue
        if _digest(current) != after[name]:
            raise StateError("changed_file", "%s 在中断后另有修改，保留现场，未覆盖" % name, 409)
        restore.append((path, before[name], current))
    for path, old, current in reversed(restore):
        if old is None:
            if _list_text(path) != current:
                raise StateError("changed_file", "%s 在恢复时已修改，未删除" % path.name)
            path.unlink()
        else:
            atomic_write_text(path, old, expected=current)
    journal.unlink()


def _persist_unlocked(data_dir, state, before):
    root = Path(data_dir)
    # before 必须是构建 state 时实际读到的内容，包括 BOM 和换行符。
    for name in LIST_FILES:
        if _list_text(root / name) != before[name]:
            raise StateError("changed_file", "%s 已被其他程序修改，保留新内容，请重新操作" % name)
    bl, wl = _mirror_docs(state)
    state["watch_mirror_id"] = wl["mirror_id"] = uuid.uuid4().hex
    docs = dict(zip(LIST_FILES, (bl, wl, state)))
    after = {name: _digest(_json_text(doc)) for name, doc in docs.items()}
    journal = root / LIST_JOURNAL
    atomic_write_json(journal, {"schema": 1, "before": before, "after": after,
                                "checksum": _digest(_json_text([before, after]))})
    try:
        for name, doc in docs.items():
            atomic_write_json(root / name, doc, expected=before[name])
        for name in LIST_FILES:
            if _digest(_list_text(root / name)) != after[name]:
                raise StateError("changed_file", "%s 在提交期间再次修改，保留恢复记录" % name)
        journal.unlink()  # 三份文件均已替换，至此提交。
    except BaseException:
        _recover_lists(root)
        raise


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
        "history_id": _history_id(state, state["revision"]),
        "blacklist": sorted(bl["repos"]),
        "watch": sorted(wl["repos"]),
        "conflicts": conflicts,
        "states": states,
    }


def _read_only_state(data_dir):
    """只读检查和预览不得代替写操作处理尚未恢复的事务。"""
    root = Path(data_dir)
    if not confirmed_missing(root / LIST_JOURNAL):
        raise StateError("pending_lists", "名单尚未完成恢复，请先重绘日报", 409)
    return _load_state_unlocked(root)


def inspect_lists(data_dir):
    state = _read_only_state(data_dir)
    return snapshot(state), *effective_docs(state)


def load_snapshot(data_dir):
    with data_lock(data_dir):
        return snapshot(_load_state_unlocked(data_dir))


@contextmanager
def locked_view(data_dir):
    """读取同一版本的名单和兼容视图。发布时持锁比较直至文件提交完成。"""
    with data_lock(data_dir):
        state = _load_state_unlocked(data_dir)
        yield (snapshot(state), *effective_docs(state))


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
        "op_revision": (op or {}).get("revision"),
        "op_history_id": _history_id(state, op["revision"]) if op and "revision" in op else None,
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
    if op.get("applied") and op.get("repo"):
        # 保留最近一次修改版本，避免旧全量包重新添加已明确移除的仓库。
        state.setdefault("last_change", {})[op["repo"]] = op["revision"]
    ops = state.setdefault("ops", [])
    ops.append(op)
    if len(ops) > MAX_OPS:
        del ops[: len(ops) - MAX_OPS]


def _write_state(data_dir, state, originals):
    state["updated_at"] = _now_iso()
    _persist_unlocked(data_dir, state, originals)


def _advance_revision(state):
    # 恢复备份后版本数字可能重用。为每次实际操作生成独立标识，备注正文不参与计算。
    state["revision"] += 1
    history = state.setdefault("history_ids", [])
    history.append(uuid.uuid4().hex)
    del history[:-MAX_OPS]


def _history_id(state, revision):
    # 只保留最近的连续版本。升级前的旧状态和过期基线都不能仅靠版本号授权覆盖。
    history = state.get("history_ids", [])
    offset = state["revision"] - revision
    return history[-1 - offset] if 0 <= offset < len(history) else None


def _last_changes(state):
    """兼容早期只有操作日志的状态，也保留已取消项目的最后修改版本。"""
    changes = {}
    for name, revision in state.get("last_change", {}).items():
        if type(revision) is not int or revision < 0:
            raise StateError("bad_state", "名单修改版本无效，已停止写入", 500)
        key = repo_key(name)
        changes[key] = max(changes.get(key, 0), revision)
    for op in state.get("ops", []):
        if op.get("applied") and op.get("repo"):
            key = repo_key(op["repo"])
            changes[key] = max(changes.get(key, 0), op.get("revision", 0))
    return changes


def update_watch_notes(data_dir, repo, updates):
    """持名单锁局部更新关注说明，空字符串表示主动清空，不在日志复制正文。"""
    allowed = {"note", "note_date", "changes", "changes_date"}
    if (not isinstance(updates, dict) or not updates or not set(updates) <= allowed
            or not all(isinstance(value, str) for value in updates.values())):
        raise StateError("bad_notes", "只接受非空的备注或更新字段集合，字段值须为文本", 400)
    for name in ("note_date", "changes_date"):
        value = updates.get(name)
        if value:
            try:
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                    raise ValueError
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError as exc:
                raise StateError("bad_notes", "%s 请使用有效的 YYYY-MM-DD 日期" % name, 400) from exc
    with data_lock(data_dir):
        originals = {}
        state = _load_state_unlocked(data_dir, originals)
        repo = resolve_repo(repo, state["repos"])
        if _state_name(state, repo) != "watch":
            raise StateError("not_watched", "%s 不在已确认的关注名单，未保存备注" % repo)
        entry = state["repos"][repo]
        if "changes" in updates:
            # 只在明确提交说明时确认当时的证据。只改日期或建议不能把旧说明移到新窗口。
            import watch_tracking
            binding = None
            if updates["changes"].strip():
                try:
                    cache = read_document(Path(data_dir) / "watch_facts.json", {})
                except StateError:
                    cache = {}  # 事实缓存损坏时仍保存手写内容，暂不作为已核实说明展示。
                rows = cache.get("repos")
                fact = rows.get(repo) if isinstance(rows, dict) else None
                batch, day = cache.get("batch_id"), cache.get("date")
                if (cache.get("schema") == 3 and isinstance(batch, str) and batch[:10] == day
                        and watch_tracking.valid_fact(fact, repo, day, batch)):
                    binding = watch_tracking.changes_evidence(fact)
            updates = dict(updates, changes_evidence=binding)
        changed = any(k not in entry or entry[k] != v for k, v in updates.items())
        if changed:
            entry.update(updates)
            _advance_revision(state)
            state.setdefault("last_change", {})[repo] = state["revision"]
            _write_state(data_dir, state, originals)
        return _op_reply(state, None, changed, ("%s 的关注说明已保存" if changed else "%s 的关注说明未变化") % repo)


def transition(data_dir, repo, action, op_id=None, expected_from=None,
               source="cli", choice=None, target_op=None, now=None, expected_revision=None,
               sync_origin=None, expected_history_id=None):
    """唯一的状态转换入口。

    action: watch / block / unwatch / unblock / resolve / undo
    choice: resolve 时的 normal / watch / block
    expected_from: 页面离线操作发出时看到的状态；磁盘已被别的操作改过则拒绝覆盖。
    """
    repo = repo.strip() if isinstance(repo, str) else ""
    action = (action or "").strip()
    if action not in ("watch", "block", "unwatch", "unblock", "resolve", "undo"):
        raise StateError("bad_action", "未知操作：%s" % action, 400)
    if action != "undo" or repo:
        repo_key(repo)
    with data_lock(data_dir):
        originals = {}
        state = _load_state_unlocked(data_dir, originals)
        if repo:
            repo = resolve_repo(repo, state["repos"])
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
        if expected_revision is not None:
            if type(expected_revision) is not int or expected_revision < 0:
                raise StateError("bad_revision", "名单版本必须是非负整数", 400)
            local_change = _last_changes(state).get(repo_key(repo), 0) if repo else 0
            # 旧页面没有历史标识。已有历史且该仓被修改过时，不能只按可能重用的版本号覆盖。
            unproven = (source in ("page", "page-batch") and local_change
                        and state.get("history_ids") and expected_history_id is None)
            if (unproven or expected_revision > state["revision"]
                    or (expected_history_id is not None
                        and _history_id(state, expected_revision) != expected_history_id)):
                raise StateError("stale_operation", "名单历史已变化，未覆盖，请刷新后再选")
            if local_change > expected_revision:
                raise StateError("stale_operation", "本机选择已变化，未覆盖，请刷新后再选")
        if isinstance(sync_origin, dict):
            # 预览后可能收到同态包或恢复备份，二者都不保证本机版本递增。
            key = repo_key(repo)
            if _stale_package(sync_origin, key, _last_changes(state).get(key, 0), _sync_source(data_dir), state):
                raise StateError("stale_operation", "该仓库的同步历史已变化，未覆盖")
            sender = sync_origin.get("source_id")
            sync_origin = (sender, _remote_revision(sync_origin, key)) if sender else None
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
            repo = resolve_repo(target.get("repo") or repo, state["repos"])
            later = [x for x in ops[target_index + 1:]
                     if x.get("applied") and x.get("repo", "").lower() == repo_key(repo)]
            if later:
                raise StateError("stale_undo",
                                 "该操作之后 %s 又有 %d 次已生效的操作，不能越级撤销；请从最近一次操作撤销"
                                 % (repo, len(later)))
            current_entry = copy.deepcopy((state.get("repos") or {}).get(repo))
            cur = _state_from_entry(current_entry)
            if cur != target.get("to"):
                raise StateError("stale_undo",
                                 "该操作之后 %s 的状态已变化（当前 %s），不能直接撤销覆盖；请重新选择" % (repo, cur))
            # 手工改写 watchlist.json 不会增加名单版本，撤销前还要比较原操作后的完整条目。
            if current_entry != target.get("after"):
                raise StateError("stale_undo",
                                 "%s 的备注、更新说明或其他记录已修改，已保留当前内容，未撤销。请核对后重新选择。" % repo)
            before = copy.deepcopy(target.get("before"))
            after_current = copy.deepcopy(target.get("after"))
            target_from = target.get("from") or "normal"
            if before is None:
                state.setdefault("repos", {}).pop(repo, None)
            else:
                state.setdefault("repos", {})[repo] = before
            _advance_revision(state)
            msg = _message("undo", repo, cur, target_from)
            op = {"id": op_id, "action": "undo", "repo": repo, "source": source,
                  "at": _now_iso(now), "applied": True, "undo_of": target.get("id"),
                  "from": cur, "to": target_from, "before": after_current,
                  "after": copy.deepcopy(before), "revision": state["revision"],
                  "message": msg}
            _append_op(state, op)
            _write_state(data_dir, state, originals)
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
            _write_state(data_dir, state, originals)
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
        _advance_revision(state)
        msg = _message(action, repo, current, target_state)
        op = {"id": op_id, "action": action, "repo": repo, "source": source,
              "at": _now_iso(now), "applied": True,
              "from": current, "to": target_state,
              "before": current_entry if current_entry else None,
              "after": copy.deepcopy(new_entry), "revision": state["revision"],
              "message": msg}
        _append_op(state, op)
        if sync_origin:
            sender, remote_version = sync_origin
            peers = state.setdefault("sync_seen", {}).setdefault(repo_key(repo), {})
            peers[sender] = {"remote": remote_version, "local": state["revision"]}
        _write_state(data_dir, state, originals)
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
    if not isinstance(doc, dict):
        raise StateError("bad_sync", "同步包名单格式无效", 400)
    out, seen = {}, set()
    for kind in ("block", "watch"):
        if not isinstance(doc.get(kind), list):
            raise StateError("bad_sync", "同步包缺少 watch 或 block 列表", 400)
        for key in doc[kind]:
            try:
                ident = repo_key(key)
            except StateError as exc:
                raise StateError("bad_sync", "同步包仓库标识无效", 400) from exc
            if ident in seen:
                raise StateError("bad_sync", "同步包重复指定仓库 %s" % key, 400)
            seen.add(ident)
            out[key] = kind
    return out


def validate_sync_package(package):
    if not isinstance(package, dict) or package.get("format") != "github-daily-sync":
        raise StateError("bad_sync", "不是 github-daily-sync 同步包", 400)
    version = package.get("version")
    if (type(version) is not int or version not in (2, 3)
            or (version == 3 and package.get("mode") not in ("snapshot", "delta"))):
        raise StateError("bad_sync", "同步包版本或模式不支持", 400)
    base = _sync_states_from_arrays(package.get("base"))
    desired = _sync_states_from_arrays(package.get("desired"))
    if version == 3 and package["mode"] == "snapshot" and base:
        raise StateError("bad_sync", "完整快照不得指定删除基线", 400)
    for field in ("revision", "base_revision"):
        n = package.get(field, 0)
        if type(n) is not int or n < 0:
            raise StateError("bad_sync", "同步包版本号无效", 400)
    for field in ("source_id", "base_source_id", "receipt_id", "base_receipt_id"):
        value = package.get(field)
        if value is not None and not _valid_source(value):
            raise StateError("bad_sync", "同步包来源标识无效", 400)
    for prefix in ("", "base_"):
        token = package.get(prefix + "history_id")
        if token is not None and (not _valid_source(token) or not package.get(prefix + "source_id")
                                  or not package.get(prefix + "revision")):
            raise StateError("bad_sync", "同步包历史标识无效", 400)
    if ((package.get("source_id") and "revision" not in package)
            or (package.get("base_source_id") and ("base_revision" not in package or not package.get("source_id")))):
        raise StateError("bad_sync", "同步包来源或基线版本不完整", 400)
    ancestors = package.get("ancestors", [])
    if (not isinstance(ancestors, list) or len(ancestors) > max(0, package.get("revision", 0) - 1)
            or not all(_valid_source(item) for item in ancestors)):
        raise StateError("bad_sync", "同步包来源历史无效", 400)
    revisions = package.get("repo_revisions", {})
    known = {repo_key(repo) for repo in [*base, *desired]}
    if not isinstance(revisions, dict) or not all(
            key in known and type(n) is int and 0 <= n <= package.get("revision", 0)
            for key, n in revisions.items()):
        raise StateError("bad_sync", "同步包仓库版本无效", 400)
    return base, desired


def _sync_source(data_dir):
    """同一机器上的不同副本、不同机器上的相同目录均须区分。包内不写主机名和路径。"""
    location = os.path.normcase(str(Path(data_dir).resolve()))
    source = socket.gethostname() + "\0" + location
    return hashlib.sha256(os.fsencode(source)).hexdigest()[:32]


def _receipt_id(state):
    # 仅供双方重新确认共同基线。收据可独立于本机名单版本变化，不能回用旧基线。
    heads = state.get("sync_heads")
    if heads:
        return hashlib.sha256(json.dumps(heads, sort_keys=True).encode("ascii")).hexdigest()[:32]
    return None


def export_sync(data_dir, agreed=None):
    """快照追加缺失项。只有显式给出双方确认过的名单才生成含删除操作的差量。"""
    with data_lock(data_dir):
        state = _load_state_unlocked(data_dir)
        snap = snapshot(state)
        changes = _last_changes(state)
    if snap["conflicts"]:
        raise StateError("conflict", "请先处理本机名单冲突再导出")
    if agreed is not None:
        validate_sync_package(agreed)
    base = {"watch": [], "block": []} if agreed is None else agreed["desired"]
    desired = {"watch": snap["watch"], "block": snap["blacklist"]}
    # 限于本包已经包含的身份，避免把历史已移除的仓库或接收历史带出本机。
    known = {repo_key(repo) for doc in (base, desired) for kind in ("watch", "block") for repo in doc[kind]}
    packet = {
        "format": "github-daily-sync", "version": 3,
        "mode": "snapshot" if agreed is None else "delta",
        "source_date": snap["date"], "generated_at": _now_iso(),
        "source_id": _sync_source(data_dir), "revision": snap["revision"],
        "history_id": _history_id(state, snap["revision"]),
        # 只有连续版本的随机标识，不带已删除仓库、备注或其他设备的身份。
        "ancestors": state.get("history_ids", [])[:-1],
        "receipt_id": _receipt_id(state),
        "base_receipt_id": (agreed or {}).get("receipt_id"),
        "base_source_id": (agreed or {}).get("source_id"),
        "base_revision": (agreed or {}).get("revision", 0),
        "base_history_id": (agreed or {}).get("history_id"),
        "repo_revisions": {k: changes.get(k, 0) for k in sorted(known)},
        "base": base, "desired": desired,
    }
    validate_sync_package(packet)
    return packet


def _remote_revision(package, key):
    return package.get("repo_revisions", {}).get(key, package.get("revision", 0))


def _sender_order(state, package, local_id):
    """每个包都有完整的 desired。已收过的较新包即使没有某仓库，也不能让迟到包补回。"""
    sender = package.get("source_id")
    head = state.get("sync_heads", {}).get(sender)
    if not head:
        return "ok"
    gap = package["revision"] - head["revision"]
    token = head.get("history_id")
    chain = package.get("ancestors", [])
    if gap >= 0 and not token:
        return "ok"
    if gap == 0 and token == package.get("history_id"):
        return "ok"
    if 0 < gap <= len(chain) and chain[-gap] == token and package.get("history_id"):
        return "ok"
    # 兼容只有单个历史标识的旧 v3 增量包，基线必须正好是上次确认的来源版本。
    if (gap > 0 and "ancestors" not in package and package.get("base_source_id") == sender
            and package["base_revision"] == head["revision"] and package.get("base_history_id") == token):
        return "ok"
    # 历史分叉或超出窗口时，只允许据接收方重新导出的共同基线建立新的接收关系。
    if (package.get("mode") == "delta" and package.get("base_source_id") == local_id
            and package["base_revision"] == state["revision"]
            and package.get("base_history_id") == _history_id(state, state["revision"])
            and package.get("base_receipt_id") == _receipt_id(state)):
        return "rebase"
    return "stale"


def _stale_package(package, key, local_change, local_id, state):
    """仅当三方值比较看似可合并时检查时间先后，绝不拿不同设备的版本直接比较。"""
    sender = package.get("source_id")
    previous = state.get("sync_seen", {}).get(key, {}).get(sender)
    remote = _remote_revision(package, key)
    order = _sender_order(state, package, local_id)
    if order == "stale" or (order != "rebase" and previous and remote <= previous["remote"]):
        return True
    if not local_change:
        return False
    if package.get("mode") == "snapshot":
        return True
    if package.get("base_source_id") == local_id:
        base = package["base_revision"]
        token = package.get("base_history_id")
        return not token or _history_id(state, base) != token or local_change > base
    if sender == local_id:
        # 原路径恢复后还可能收到另一条历史中从这个路径导出的包。
        return True
    if previous:
        return local_change > previous["local"]
    # 既无已确认的本机基线也无接收记录，当前值可能是本机再次选择的结果。
    return True


def preview_sync(data_dir, package):
    base, desired = validate_sync_package(package)
    base_names, desired_names = _repo_names(base), _repo_names(desired)
    local_id = _sync_source(data_dir)
    # 预览新设备时不创建目录或锁文件。正式应用仍在提交锁内重新核对。
    lock = nullcontext() if confirmed_missing(Path(data_dir) / LOCK_FILE) else file_lock(data_dir, LOCK_FILE)
    with lock:
        state = _read_only_state(data_dir)
        snap = snapshot(state)
        local = _repo_names(snap["states"])
        changes = _last_changes(state)
        safe, conflicts, already = [], [], []
        for key in sorted(set(base_names) | set(desired_names)):
            repo = local.get(key) or desired_names.get(key) or base_names[key]
            b = base.get(base_names.get(key), "normal")
            d = desired.get(desired_names.get(key), "normal")
            cur = snap["states"].get(repo, "normal")
            if d == b:
                continue
            if cur == d:
                already.append({"repo": repo, "state": d})
            elif cur == b and not _stale_package(package, key, changes.get(key, 0), local_id, state):
                safe.append({"repo": repo, "from": cur, "to": d})
            else:
                conflicts.append({"repo": repo, "base": b, "local": cur, "incoming": d})
    return {"ok": True, "local_revision": snap["revision"],
            "base_revision": package.get("base_revision"),
            "safe": safe, "already": already, "conflicts": conflicts}


def _acknowledge_matching(data_dir, package, preview):
    """正式接收时也记下两端已相同的版本，不把本机单独作出的选择确认给对方。"""
    sender = package.get("source_id")
    versions = package.get("repo_revisions", {})
    local_id = _sync_source(data_dir)
    if not sender or sender == local_id:
        return
    if preview["conflicts"] and not (preview["safe"] or preview["already"]):
        return
    desired = {repo_key(k): v for k, v in _sync_states_from_arrays(package["desired"]).items()}
    with data_lock(data_dir):
        originals = {}
        state = _load_state_unlocked(data_dir, originals)
        order = _sender_order(state, package, local_id)
        if order == "stale":
            return
        if order == "rebase":
            # 旧分支中的仓库版本不能为新分支授权，其他来源的收据不受影响。
            seen = state.get("sync_seen", {})
            for key in list(seen):
                seen[key].pop(sender, None)
                if not seen[key]:
                    del seen[key]
        heads = state.setdefault("sync_heads", {})
        head = {"revision": package["revision"], "history_id": package.get("history_id")}
        changed = heads.get(sender) != head
        heads[sender] = head
        local = {repo_key(k): v for k, v in snapshot(state)["states"].items()}
        for key, remote in versions.items():
            if local.get(key, "normal") != desired.get(key, "normal"):
                continue
            peers = state.setdefault("sync_seen", {}).setdefault(key, {})
            previous = peers.get(sender)
            if previous and previous["remote"] >= remote:
                continue
            # 仅推进来源的已见版本。上次真实导入后写的备注仍须触发冲突。
            peers[sender] = {"remote": remote, "local": previous["local"] if previous else 0}
            changed = True
        if changed:
            _write_state(data_dir, state, originals)


def apply_sync(data_dir, package):
    """只应用三方合并安全的项；冲突留空，绝不静默覆盖本机的新选择。"""
    if not confirmed_missing(Path(data_dir) / LIST_JOURNAL):
        validate_sync_package(package)
        with data_lock(data_dir):
            pass  # 仅正式导入可以先恢复中断的提交。
    preview = preview_sync(data_dir, package)
    _acknowledge_matching(data_dir, package, preview)
    applied = []
    digest = hashlib.sha256(json.dumps(package, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    for item in preview["safe"]:
        repo, target = item["repo"], item["to"]
        action = {"watch": "watch", "block": "block", "normal": "unwatch"}[target]
        op_id = "sync-%s-%s" % (digest, repo)
        # normal 可能是从屏蔽解除，使用 unblock 更准确，也便于日志阅读。
        if target == "normal" and item.get("from") == "block":
            action = "unblock"
        try:
            res = transition(data_dir, repo, action, op_id=op_id, source="sync",
                             expected_from=item["from"], expected_revision=preview["local_revision"],
                             sync_origin=package)
        except StateError as exc:
            if exc.code not in ("stale_operation", "wrong_state", "conflict_requires_resolution"):
                raise
            states = load_snapshot(data_dir)["states"]
            current = states.get(resolve_repo(repo, states), "normal")
            preview["conflicts"].append({"repo": repo, "base": item["from"],
                                         "local": current, "incoming": target})
            continue
        if res.get("replayed") or not res.get("applied"):
            states = res["state"]["states"]
            current = states.get(resolve_repo(repo, states), "normal")
            if current == target:
                preview["already"].append({"repo": repo, "state": target})
            else:
                preview["conflicts"].append({"repo": repo, "base": item["from"],
                                             "local": current, "incoming": target})
            continue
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
