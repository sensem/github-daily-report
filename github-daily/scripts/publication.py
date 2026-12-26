"""日报实例标识和文件发布。调用者须在恢复和写入期间持有同一个生成锁。"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import uuid

from state_store import atomic_write_json, confirmed_missing, file_lock

API_VERSION = 3


def _code_tree(root):
    # 完整仓库内还要保护项目的同级文档与上游参考目录。
    return root.parent if (root.parent / ".git").exists() else root


def runtime_home(root):
    """未配置时沿用单目录布局。显式指定独立数据时禁止回退到空名单。"""
    raw = os.environ.get("GITHUB_DAILY_HOME")
    if raw is None:
        return root
    home = Path(raw)
    if not home.is_absolute():
        raise SystemExit("GITHUB_DAILY_HOME 须为含 data/ 的独立目录的绝对路径")
    home = home.resolve()
    data = home / "data"
    if home.is_relative_to(_code_tree(root)) or not data.is_dir() or data.resolve() != data:
        raise SystemExit("GITHUB_DAILY_HOME 须在代码库之外，并包含真实的 data/ 目录，已停止写入")
    return home


def check_destination(root, home, path):
    """双库模式下，即使错误指定了导出位置也不向程序仓库写个人文件。"""
    if home != root and Path(path).expanduser().resolve().is_relative_to(_code_tree(root)):
        raise ValueError("双库模式的输出位置必须在程序仓库之外")


def identity(root):
    # 仅用于区分本机工作目录，不作为访问凭证。
    path = os.path.normcase(str(Path(root).resolve()))
    return hashlib.sha256(os.fsencode(path)).hexdigest()[:16]


def port_for(root):
    return int(os.environ.get("GITHUB_DAILY_SERVER_PORT") or
               (20000 + int(identity(root)[:8], 16) % 25000))


def default_output(root):
    configured = os.environ.get("GITHUB_DAILY_OUTDIR")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / "Desktop" / "日报" / "github" / (root.name + "-" + identity(root)[:8])


# 只允许事务恢复本程序生成的文件，绝不包含名单、备注、配置和凭证。
_OUTPUT = re.compile(
    r"(?:last_raw|watch_state|watch_facts|render_context|exposure_history|exposure_latest|discover|run_status)\.json"
    r"|stats\.csv|latest\.html|diff/latest\.(?:md|html|json)"
    r"|diff/\d{4}-\d\d-\d\d\.md|(?:reports|share)/\d{4}-\d\d-\d\d\.html"
    r"|snapshots/\d{8}-\d{6}(?:-\w+)?\.json")
_MIRROR = re.compile(r"\d{4}-\d\d-\d\d(?:\.share)?\.html|进榜统计\.csv")
_PREFIX = ".daily-publish-"


def _target(root, name, mirror):
    target = root / name
    if (not (_MIRROR if mirror else _OUTPUT).fullmatch(name)
            or target.is_symlink() or not target.resolve().is_relative_to(root.resolve())):
        raise ValueError("不允许的发布目标 %s" % name)
    return target


def copy_existing(source, dest, *, preserve_stat=False):
    """仅在确认源文件缺失时返回 False。按实际复制结果记账，避免两次查询结果不一致。"""
    try:
        stream = source.open("rb")
    except FileNotFoundError:
        if confirmed_missing(source):
            return False
        raise
    with stream:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as out:
            shutil.copyfileobj(stream, out)
    if preserve_stat:
        shutil.copystat(source, dest)
    return True


def _rollback(root, work, mirror):
    journal = work / "pending.json"
    try:
        entries = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if confirmed_missing(journal):
            return False
        raise
    if not isinstance(entries, list) or not all(
            isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
            and isinstance(pair[1], bool) for pair in entries):
        raise ValueError("发布恢复记录结构错误，已保留备份")
    targets = [(_target(root, name, mirror), name, existed) for name, existed in entries]
    for target, name, existed in reversed(targets):
        if not confirmed_missing(work / "new" / name):
            continue  # 该文件尚未切换（例如被 Excel 锁住）。
        if existed:
            # 保留原备份，恢复过程即使被中断也可重试。
            tmp = work / "restore.tmp"
            shutil.copy2(work / "old" / name, tmp)
            os.replace(tmp, target)
        else:
            target.unlink(missing_ok=True)
    journal.unlink()
    return True


def recover(root, mirror=False):
    """进程异常退出后，在任何读取基线或开始下一次生成之前恢复。"""
    interrupted = False
    for work in root.glob(_PREFIX + "*.tmp"):
        if (not re.fullmatch(r"\.daily-publish-(?:[0-9a-f]{16}){1,2}\.tmp", work.name)
                or not work.is_dir() or work.is_symlink()
                or work.resolve().parent != root.resolve()):
            continue
        if _rollback(root, work, mirror):
            interrupted = True
        shutil.rmtree(work)
    return interrupted


class Batch:
    def __init__(self, root, mirror):
        self.root = root
        self.mirror = mirror
        # 调用方已持有目录锁。缩短嵌套临时路径，同时仍能恢复旧的 32 位目录。
        self.work = root / (_PREFIX + uuid.uuid4().hex[:16] + ".tmp")
        self.new = self.work / "new"
        self.new.mkdir(parents=True)
        self.stage = "prepare"
        self.pending = False

    def commit(self):
        entries = []
        late = ("latest.html", "last_raw.json", "run_status.json")
        names = [p.relative_to(self.new).as_posix() for p in self.new.rglob("*") if p.is_file()]
        for name in sorted(names, key=lambda k: late.index(k) + 1 if k in late else 0):
            target = _target(self.root, name, self.mirror)
            target.parent.mkdir(parents=True, exist_ok=True)
            existed = copy_existing(target, self.work / "old" / name, preserve_stat=True)
            entries.append((name, existed))
        journal = self.work / "pending.json"
        atomic_write_json(journal, entries)
        self.pending = True
        try:
            for name, _ in entries:
                os.replace(self.new / name, self.root / name)
            journal.unlink()  # 提交点。在此之前中断，一律恢复上批。
        except BaseException:
            if _rollback(self.root, self.work, self.mirror):
                self.pending = False
            raise
        self.pending = False


@contextmanager
def batch(root, mirror=False):
    tx = Batch(root, mirror)
    try:
        yield tx
    finally:
        # 恢复失败时一定保留备份，不用可能暂时失准的 exists() 决定是否清理。
        if not tx.pending:
            shutil.rmtree(tx.work, ignore_errors=True)


def publish_copy(outdir, instance, day, data):
    """外部输出单独成组。被占用或与其他副本冲突时，保留原副本。"""
    outdir.mkdir(parents=True, exist_ok=True)
    with file_lock(outdir, ".github-daily-output.lock"):
        marker = outdir / ".github-daily-owner"
        if marker.exists():
            if marker.read_text(encoding="ascii").strip() != instance:
                raise OSError("输出目录属于另一份日报，请为当前副本设置独立 --outdir")
        else:
            if any(_MIRROR.fullmatch(p.name) for p in outdir.iterdir()):
                raise OSError("目录含未标记来源的旧日报，请使用独立 --outdir")
            with marker.open("x", encoding="ascii") as f:
                f.write(instance)
        recover(outdir, mirror=True)
        with batch(outdir, mirror=True) as tx:
            shutil.copyfile(data / "latest.html", tx.new / (day + ".html"))
            shutil.copyfile(data / "share" / (day + ".html"), tx.new / (day + ".share.html"))
            shutil.copyfile(data / "stats.csv", tx.new / "进榜统计.csv")
            tx.commit()
