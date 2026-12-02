"""One-time migration of the two fixed home-directory locations."""
import errno
import fcntl
import json
import os
import shutil
import sqlite3
import tempfile
import tomllib
from contextlib import ExitStack, closing
from pathlib import Path

from .store import DelegateError, encode, write


def rewrite(value, old, new):
    if isinstance(value, str) and value.startswith(old):
        return new + value[len(old):]
    if isinstance(value, list):
        return [rewrite(item, old, new) for item in value]
    if isinstance(value, dict):
        return {key: rewrite(item, old, new) for key, item in value.items()}
    return value


def database_plan(db, source, target):
    changes = {}
    states = "('queued','starting','running','stopping','waiting_quota','applying')"
    # An attempt only counts while its task is active: a handed-off task can leave an old attempt in
    # waiting_quota after the task itself was applied or cancelled.
    queries = {"tasks": f"SELECT id,state FROM tasks WHERE state IN {states}",
               "attempts": f"SELECT a.id,a.state FROM attempts a JOIN tasks t ON t.id=a.task "
                           f"WHERE a.state IN {states} AND t.state IN {states}"}
    for table in ("tasks", "attempts", "events"):
        if table in queries:
            active = db.execute(queries[table]).fetchall()
            if active:
                raise DelegateError(f"{table} 仍有活动记录：{active}")
        rows = []
        for row, data in db.execute(f"SELECT rowid,data FROM {table}"):
            value = json.loads(data)
            updated = rewrite(value, str(source) + "/", str(target) + "/")
            if updated != value:
                rows.append((encode(updated), row))
        changes[table] = rows
    return changes


def config_plan(source):
    configs = {}
    count = 0
    for path in source.glob("instances/*/cli/config.toml"):
        original = path.read_bytes()
        content = original.decode()
        tomllib.loads(content)
        # Consume complete TOML statements: header-looking lines inside
        # multiline strings and arrays must never start a project section.
        kept = []
        skip = False
        statement = ""
        for line in content.splitlines(keepends=True):
            statement += line
            try:
                parsed = tomllib.loads(statement)
            except tomllib.TOMLDecodeError:
                continue
            if statement.lstrip().startswith("["):
                skip = False
                projects = parsed.get("projects")
                if isinstance(projects, dict) and len(projects) == 1:
                    name, body = next(iter(projects.items()))
                    project = Path(name)
                    if body == {} and project.is_relative_to(source):
                        relative = project.relative_to(source)
                        skip = (len(relative.parts) == 5
                                and relative.match("instances/*/attempts/*/work")
                                and not project.exists())
                        count += int(skip)
            if not skip or not parsed:
                kept.append(statement)
            statement = ""
        result = "".join(kept).encode()
        if result != original:
            if path.resolve() != path:
                raise DelegateError(f"待修改的实例配置路径含软链接：{path}")
            configs[path.relative_to(source)] = original, result
    return configs, count


def lock_worker(stack, worker, mode):
    handle = stack.enter_context(worker.open(mode))
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise DelegateError("队列 worker 正在运行") from exc


def migrate(dry_run=False):
    source = Path.home().resolve() / ".cli-delegate-v2"
    target = source.parent / ".cli-manager"
    reasons = []
    if os.path.lexists(target):
        reasons.append(f"目标已存在：{target}")
    if source.is_symlink() or not source.is_dir():
        reasons.append(f"源必须是真实目录：{source}")
    elif source.stat().st_dev != target.parent.stat().st_dev:
        reasons.append("源与目标跨卷，无法重命名")
    if reasons:
        raise DelegateError("；".join(reasons))
    with ExitStack() as stack:
        worker = source / "locks/queue-worker"
        locked = os.path.lexists(worker)
        if locked:
            lock_worker(stack, worker, "rb")
        elif (worker.parent / "queue-worker.json").exists():
            raise DelegateError("缺少队列锁，无法确认 worker 已退出")
        configs, removed = config_plan(source)
        # Inspect a private snapshot so SQLite cannot create shm or checkpoint
        # the original WAL during a dry run or a rejected preflight.
        filename = "state.sqlite3"
        try:
            with tempfile.TemporaryDirectory() as temp:
                for suffix in ("", "-wal", "-journal"):
                    item = source / (filename + suffix)
                    if not suffix or item.exists():
                        shutil.copyfile(item, Path(temp) / item.name)
                with closing(sqlite3.connect(Path(temp) / filename)) as snapshot:
                    changes = database_plan(snapshot, source, target)
            if not dry_run:
                if not locked:
                    # Close the first-worker startup race after the read-only checks.
                    worker.parent.mkdir(mode=0o700, exist_ok=True)
                    lock_worker(stack, worker, "a")
                if os.path.lexists(target):
                    raise DelegateError(f"目标已存在：{target}")
                try:
                    os.rename(source, target)
                except OSError as exc:
                    if exc.errno == errno.EXDEV:
                        raise DelegateError("源与目标跨卷，无法重命名") from exc
                    raise
                modified = []
                linked = False
                try:
                    with closing(sqlite3.connect(target / filename)) as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        changes = database_plan(db, source, target)
                        for table, rows in changes.items():
                            db.executemany(f"UPDATE {table} SET data=? WHERE rowid=?", rows)
                        for relative, (_, updated) in configs.items():
                            write(target / relative, updated)
                            modified.append(relative)
                        source.symlink_to(target, target_is_directory=True)
                        linked = True
                except BaseException:
                    if linked:
                        source.unlink()
                    for relative in modified:
                        write(target / relative, configs[relative][0])
                    os.rename(target, source)
                    raise
        except sqlite3.Error as exc:
            raise DelegateError(f"无法确认或迁移状态库：{exc}") from exc
    return {"dry_run": dry_run, "source": str(source), "target": str(target),
            "replaced_rows": {table: len(rows) for table, rows in changes.items()},
            "removed_config_entries": removed, "symlink": str(source)}
