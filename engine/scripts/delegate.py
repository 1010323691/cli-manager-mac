#!/usr/bin/env python3
"""Manage independently authenticated Claude Code and Codex workers."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from cli_manager import controller as ctl
from cli_manager.store import DelegateError, Store, identifier


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("必须是正整数")
    return number


def path(value):
    return Path(value).expanduser().resolve()


def duration(value):
    """Seconds, or a number with a unit: 30m, 12h, 7d."""
    import re
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", value.strip().lower())
    if not match:
        raise argparse.ArgumentTypeError("时长写作数字加单位，例如 30m、12h、7d，或直接写秒数")
    return float(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def notice(store, **options):
    """Remind the planner on stderr; stdout stays the command's JSON."""
    message = ctl.residue_notice(store, f'python3 "{Path(__file__).resolve()}"', **options)
    if message:
        print(f"cli-manager: {message}", file=sys.stderr, flush=True)


def absolute(value):
    if not os.path.isabs(os.path.expanduser(value)):
        raise argparse.ArgumentTypeError("需要绝对路径")
    return Path(value).expanduser()


def emit(data):
    print(json.dumps(data, ensure_ascii=False, indent=2), flush=True)


def task_status(store, name):
    task = store.get("tasks", name)
    if ctl.waiting_resume(task):
        task["handoff_hint"] = f"原实例暂不可用，可运行 task handoff prepare {name} 并选择交接目标"
    folder = store.task_dir(name)
    attempts = [a for a in store.rows("attempts") if a["task"] == name]
    for attempt in attempts:
        for private in ("account", "reservation", "identity"):
            attempt.pop(private, None)
    pending, _ = ctl.get_pending(store, task)
    report = task.get("review_candidate") or task.get("report")
    task.update(attempts=attempts, pending=pending,
                report_path=str(folder / "reports" / f"{report}.json") if report else None,
                patch_path=str(folder / "checkpoints" / f"{report}.patch") if report else None,
                summary_path=str(folder / "reports" / f"{report}.md") if report else None)
    return task


def instance_status(store, name=None):
    rows = store.rows("instances") if not name else [store.get("instances", name)]
    attempts = store.rows("attempts")
    for row in rows:
        if row["provider"] == "codex" and row.get("bound_account") and not row.get("bound_scoped") and row.get("status"):
            row["status"]["rebind_required"] = True  # also for statuses cached before the upgrade
        row.pop("bound_account", None)
        if row.get("status"):
            row["status"].pop("account", None)
        row["running"] = [a["task"] for a in attempts if a["instance"] == row["id"] and a["state"] in ctl.ACTIVE]
    return rows


def submit(store, a):
    spec = {"id": a.id, "kind": a.kind, "project": a.project, "instances": a.instance, "backend": a.backend,
            "dependencies": list(dict.fromkeys(a.depends_on)), "include": a.include, "verify": a.verify,
            "verify_timeout": a.verify_timeout, "timeout": a.timeout, "approval_timeout": a.approval_timeout,
            "model": a.model, "effort": a.effort, "handoff_targets": a.handoff_to, "parallel": a.parallel,
            # Unset options resolve to the open defaults; only `--access sandbox` closes the task.
            "capabilities": {"access": a.access, "network": a.network, "allow_domains": a.allow_domain,
                             "read_dirs": [str(item) for item in a.read_dir],
                             "write_dirs": [str(item) for item in a.write_dir],
                             "image": {"on": True, "off": False, None: None}[a.image],
                             "confirm_full": a.confirm_full}}
    if a.auto_allow:
        try:
            for pattern in a.auto_allow:
                re.compile(pattern)
        except re.error as error:
            raise DelegateError(f"--auto-allow 正则无效：{error}") from error
        spec["auto_allow"] = a.auto_allow
    if a.allow_path:
        if any(not pat or Path(pat).is_absolute() or ".." in Path(pat).parts for pat in a.allow_path):
            raise DelegateError("--allow-path 需要项目根相对 glob")
        spec["allow_paths"] = a.allow_path
    if a.heavy_policy != "enforce":
        spec["heavy_policy"] = a.heavy_policy
    config = store.root / "config.json"
    patterns = a.artifact_dir if a.artifact_dir is not None else (ctl.read(config).get("artifact_dirs", []) if config.exists() else [])
    if not isinstance(patterns, list) or any(not isinstance(p, str) or not Path(p).parts or Path(p).is_absolute()
                                             or ".." in Path(p).parts for p in patterns):
        raise DelegateError("artifact_dirs 需要工作树相对路径列表")
    if patterns:
        spec["artifact_dirs"] = patterns
    if a.keep_open:
        if a.kind != "review":
            raise DelegateError("--keep-open 只用于 --kind review")
        spec["keep_open"] = True  # absent otherwise: batch manifests from before this option stay stable
    if a.batch_dir:
        if a.kind != "image":
            raise DelegateError("提示词目录批量提交仅用于 image")
        prompts = sorted(a.batch_dir.glob("*.txt"))
        if not prompts:
            raise DelegateError("批量目录中没有 .txt 提示词")
        tasks = ctl.submit_batch(store, spec, prompts, a.reference)
        return [{"id": task["id"], "state": task["state"], "source": task["batch"]["source"]}
                for task in tasks]
    note = a.brief.read_text(encoding="utf-8") if a.brief else a.prompt or ""
    return ctl.submit(store, spec, note, a.reference)


WAITING_STATES = ctl.ACTIVE | {"queued", "waiting_quota"}


def watch(store, a):
    deadline = time.monotonic() + a.wait
    cursor = a.since
    while True:
        task = task_status(store, a.id)
        events = store.events(a.id, cursor)
        if task["pending"] or events or task["state"] not in WAITING_STATES:
            return {"task": task, "events": events, "since": events[-1]["seq"] if events else cursor}
        if time.monotonic() >= deadline:
            return {"task": task, "events": [], "since": cursor}
        time.sleep(.25)


def queue_watch(store, a, *, task_filter=None):
    deadline = time.monotonic() + a.wait
    explicit = list(dict.fromkeys(a.tasks))
    for name in explicit:
        store.get("tasks", name)
    tracked = list(explicit)
    while True:
        store.db.execute("BEGIN")
        try:
            result = _queue_poll(store, a, explicit, tracked, task_filter, deadline)
        finally:
            store.db.rollback()
        if result is not None:
            return result
        time.sleep(.25)


def _queue_poll(store, a, explicit, tracked, task_filter, deadline):
    since = getattr(a, "since", None)
    cursor = {}
    changed = set()
    if since is not None:
        latest = store.db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
        cursor["since"] = max(latest, since)
        changed = {row[0] for row in store.db.execute("SELECT DISTINCT task FROM events WHERE seq>?", (since,))}
    if not explicit:
        for row in store.rows("tasks"):
            if (task_filter is None or task_filter(row)) and (row["state"] in WAITING_STATES or row["id"] in changed):
                if row["id"] not in tracked:
                    tracked.append(row["id"])
        if not tracked:
            return {**cursor, "reason": "idle", "pending": [], "settled": [], "active": []}
    pending_items = []
    settled = []
    active = []
    for name in list(tracked):
        try:
            task = task_status(store, name)
        except DelegateError:
            if explicit:
                raise
            tracked.remove(name)
            continue
        if task["pending"]:
            pending_items.append({"task_id": task["id"], "state": task["state"], "requests": task["pending"]})
        if task["state"] in WAITING_STATES:
            active.append({"id": task["id"], "state": task["state"], "pending_count": len(task["pending"])})
        elif since is None or name in changed:
            settled.append({"id": task["id"], "state": task["state"],
                            "report_path": task["report_path"],
                            "patch_path": task["patch_path"],
                            "summary_path": task["summary_path"]})
    if pending_items:
        return {**cursor, "reason": "pending", "pending": pending_items, "settled": settled, "active": active}
    if settled:
        return {**cursor, "reason": "settled", "pending": [], "settled": settled, "active": active}
    if time.monotonic() >= deadline:
        return {**cursor, "reason": "timeout", "pending": [], "settled": [], "active": active}


def image_sheet(store, a):
    images = []
    for name in a.ids:
        task = store.get("tasks", name)
        if task["kind"] != "image" or task["state"] not in {"approved", "applied"}:
            raise DelegateError(f"图像任务尚未批准：{name}")
        report = ctl.review_report(store, task, task["approved"])
        asset = report["artifacts"][0]
        location = Path(asset["path"])
        if ctl.artifact(location) != asset:
            raise DelegateError(f"产物摘要不匹配：{name}")
        images.append(str(location))
    if a.output.exists() or a.output.is_symlink():
        raise DelegateError("已有输出文件")
    script = Path(__file__).resolve().parent.parent / "backends/codex/image/contact_sheet.py"
    import tempfile
    a.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=a.output.parent) as tmp:
        staged = Path(tmp) / a.output.name
        subprocess.run([sys.executable, str(script), str(staged), *images, "--cols", str(a.cols)],
                       check=True, stdout=subprocess.DEVNULL)
        os.link(staged, a.output, follow_symlinks=False)
    return {"path": str(a.output)}


def commands(parser, depth=0):
    dest = "command" if depth == 0 else f"command_{depth}"
    return parser.add_subparsers(dest=dest, required=True)


def add_id(parser, name):
    sub = parser.add_parser(name)
    sub.add_argument("id", type=identifier)
    return sub


def parse(argv=None):
    parser = argparse.ArgumentParser(prog="cli-manager", description=__doc__, allow_abbrev=False)
    root = commands(parser)
    state = commands(root.add_parser("state"), 1)
    state.add_parser("migrate").add_argument("--dry-run", action="store_true")
    instances = commands(root.add_parser("instance"), 1)
    create = add_id(instances, "create")
    create.add_argument("--backend", dest="provider", required=True, choices=("claude", "codex"))
    create.add_argument("--bin", type=path)
    create.add_argument("--parallel", type=positive, default=2)
    instances.add_parser("list")
    add_id(instances, "status")
    for operation in ("login", "logout", "switch"):
        add_id(instances, operation)
    add_id(instances, "rebind")
    add_id(instances, "delete").add_argument("--confirm", action="store_true")

    quotas = root.add_parser("quota")
    quotas.add_argument("id", nargs="?", type=identifier)
    ledger = root.add_parser("ledger")
    ledger.add_argument("id", nargs="?", type=identifier)
    queue = commands(root.add_parser("queue"), 1)
    work = queue.add_parser("work")
    # Deprecated: accepted so old invocations still start, but ignored. A worker started by one
    # session must never fix the queue-wide limit for every other session.
    work.add_argument("--parallel", type=positive, help=argparse.SUPPRESS)
    queue.add_parser("limit", help="查看本轮动态全局并发上限（可用账户数 × 2）与队列进程")
    work.add_argument("--once", action="store_true", help="扫描并派发一轮后退出")
    qwatch = queue.add_parser("watch", help="等待任意活动任务出现待批请求或走出运行/排队态")
    qwatch.add_argument("--wait", type=positive, default=300)
    qwatch.add_argument("--since", type=int, help="仅报告游标之后有新事件的结束任务，首次可传 0")
    qwatch.add_argument("--task", dest="tasks", type=identifier, action="append", default=[],
                        help="只关注这些任务 ID，可重复；省略时关注全部活动/排队任务")
    tasks = commands(root.add_parser("task"), 1)
    add = tasks.add_parser("submit")
    add.add_argument("--heavy-policy", choices=("enforce", "advise", "off"), default="enforce")
    add.add_argument("--id", type=identifier)
    add.add_argument("--project", type=path)
    add.add_argument("--kind", choices=("code", "review", "image"), default="code")
    add.add_argument("--instance", type=identifier, action="append", default=[])
    add.add_argument("--backend", choices=("auto", "claude", "codex"))
    add.add_argument("--handoff-to", type=identifier, action="append", default=[])
    add.add_argument("--depends-on", type=identifier, action="append", default=[])
    add.add_argument("--include", action="append", default=[])
    add.add_argument("--reference", type=path, action="append", default=[])
    prompts = add.add_mutually_exclusive_group(required=True)
    prompts.add_argument("--brief", type=path)
    prompts.add_argument("--prompt")
    prompts.add_argument("--batch-dir", type=path)
    add.add_argument("--model")
    add.add_argument("--effort")
    add.add_argument("--parallel", type=positive)
    add.add_argument("--timeout", type=positive, default=3600)
    add.add_argument("--approval-timeout", type=positive, default=1800)
    add.add_argument("--access", choices=("smart", "open", "sandbox", "full"),
                     help="smart（默认）：可联网、可读授权目录，例行的越界请求由控制器自动放行，其余送主会话审批；"
                          "open：越界请求全部送主会话审批；"
                          "sandbox：封闭沙箱；full：越界不逐条审批，需 --confirm-full 并在终端确认")
    add.add_argument("--network", choices=("on", "loopback", "off"), help="默认 on；sandbox 档强制 off")
    add.add_argument("--allow-domain", action="append", default=[], help="把外网收窄为域名白名单，可重复")
    add.add_argument("--read-dir", type=absolute, action="append", default=[], help="追加只读目录（绝对路径），可重复")
    add.add_argument("--write-dir", type=absolute, action="append", default=[], help="追加可写目录（绝对路径），可重复")
    add.add_argument("--image", choices=("on", "off"), help="Codex 自带生图，默认 on；sandbox 档关闭")
    add.add_argument("--confirm-full", action="store_true")
    add.add_argument("--auto-allow", action="append", default=[], help="智能档任务目录内脚本命令的完整匹配正则，可重复")
    add.add_argument("--allow-path", action="append", help="允许交付的根相对 Git glob，可重复")
    add.add_argument("--artifact-dir", action="append", help="保留匹配的工作树相对目录，可重复")
    add.add_argument("--keep-open", action="store_true",
                     help="只读审查正常结束后停在 review，便于在原会话追问；结论由 task review approve 确认")
    add.add_argument("--verify")
    add.add_argument("--verify-timeout", type=positive, default=900)
    tasks.add_parser("list")
    add_id(tasks, "status")
    w = add_id(tasks, "watch")
    w.add_argument("--wait", type=positive, default=10)
    w.add_argument("--since", type=int, default=0)
    d = add_id(tasks, "decide")
    d.add_argument("request", type=identifier)
    d.add_argument("action", choices=("allow", "deny", "answer"))
    d.add_argument("--answers", type=json.loads, default={})
    d.add_argument("--message")
    d.add_argument("--always", action="store_true",
                   help="allow 时本会话同类请求放行（acceptForSession）；不可逆操作不适用")
    add_id(tasks, "cancel")
    add_id(tasks, "retry").add_argument("--note")
    resume = tasks.add_parser("resume")
    target = resume.add_mutually_exclusive_group(required=True)
    target.add_argument("id", nargs="?", type=identifier)
    target.add_argument("--all-interrupted", action="store_true")
    resume.add_argument("--limit", type=positive)
    resume.add_argument("--note")

    handoff = commands(tasks.add_parser("handoff"), 2)
    add_id(handoff, "prepare")
    hs = add_id(handoff, "start")
    hs.add_argument("--source", required=True, type=identifier)
    hs.add_argument("--to", required=True, type=identifier)
    hs.add_argument("--brief", required=True, type=path)
    hs.add_argument("--authorize-target", action="store_true")
    hs.add_argument("--authorize-access", action="store_true",
                    help="目标换了账户时，重新授权任务的能力档位")
    hs.add_argument("--confirm-full", action="store_true")
    hs.add_argument("--model")
    hs.add_argument("--effort")

    reviews = commands(tasks.add_parser("review"), 2)
    for operation in ("approve", "request-changes"):
        review = add_id(reviews, operation)
        review.add_argument("--revision", help="默认使用当前报告")
        review.add_argument("--note")

    apply = add_id(tasks, "apply")
    apply.add_argument("--revision")
    modes = apply.add_mutually_exclusive_group(required=True)
    for mode in ("check", "apply", "merge", "record-applied", "recover", "integrate", "record-integration"):
        modes.add_argument("--" + mode, dest="mode", action="store_const", const=mode)
    clean = tasks.add_parser("cleanup")
    clean.add_argument("id", nargs="?", type=identifier)
    clean.add_argument("--artifacts", action="store_true", help="同时清理收集的产物目录")
    clean.add_argument("--all-finished", action="store_true", help="所有已结束（applied、cancelled、closed、discarded）的任务")
    clean.add_argument("--state", action="append", default=[], help="配合 --all-finished：只处理这些结束状态，可重复")
    clean.add_argument("--older-than", type=duration, help="配合 --all-finished：只处理结束时间早于此时长的任务，如 7d、12h")
    clean.add_argument("--confirm", action="store_true", help="不加时只预览路径与体积")
    export = add_id(tasks, "export")
    export.add_argument("--revision", required=True)
    export.add_argument("--output", type=Path, required=True)

    sheet = root.add_parser("image-sheet")
    sheet.add_argument("ids", type=identifier, nargs="+")
    sheet.add_argument("--output", type=Path, required=True)
    sheet.add_argument("--cols", type=positive, default=2)
    add_id(root, "_attempt").add_argument("reservation")
    return parser.parse_args(argv)


def run(store, a):
    if a.command == "_attempt":
        requested = int(os.getenv("CM_ATTEMPT_NICE", "10"))
        if not 0 <= requested <= 19:
            raise DelegateError("CM_ATTEMPT_NICE 须为 0 到 19")
        if os.getpriority(os.PRIO_PROCESS, 0) < requested:
            os.setpriority(os.PRIO_PROCESS, 0, requested)
        ctl.execute(store, a.id, a.reservation)
        return None
    group, action = (a.command, getattr(a, "command_1", None))
    if group == "instance":
        if action == "create":
            ctl.create_instance(store, a.id, a.provider, str(a.bin) if a.bin else None, a.parallel)
            return instance_status(store, a.id)[0]
        if action == "list":
            return instance_status(store)
        if action == "status":
            with ctl.instance_lock(store, a.id):
                ctl.refresh_instance(store, store.get("instances", a.id), force=True)
            return instance_status(store, a.id)[0]
        if action == "delete":
            return ctl.delete_instance(store, a.id, a.confirm)
        if action == "rebind":
            ctl.rebind_instance(store, a.id)
            return instance_status(store, a.id)[0]
        ctl.auth_instance(store, a.id, action)
        return instance_status(store, a.id)[0]
    if group == "quota":
        instances = store.rows("instances") if not a.id else [store.get("instances", a.id)]
        for row in instances:
            with ctl.instance_lock(store, row["id"]):
                ctl.refresh_instance(store, row, force=True)
        return [{"id": row["id"], "provider": row["provider"], **row.get("status", {}).get("quota", {})}
                for row in instance_status(store, a.id)]
    if group == "ledger":
        keys = ("id", "task", "instance", "state", "model", "start", "end", "usage", "cost_usd",
                "quota_before", "quota_after", "report", "capabilities", "artifacts")
        return [{key: attempt.get(key) for key in keys} for attempt in store.rows("attempts")
                if not a.id or a.id == attempt["task"]]
    if group == "queue":
        if action == "watch":
            return queue_watch(store, a)
        if action == "limit":
            return ctl.queue_limit(store)
        if a.parallel is not None:
            print(f"cli-manager: queue work --parallel 已停用，本次的 {a.parallel} 被忽略。全局并发每轮按"
                  f"「可用账户数 × {ctl.SLOTS_PER_ACCOUNT}」动态计算，任何会话都不能定死或压低；"
                  "单任务多路用 task submit --parallel，单实例上限用 instance create --parallel（二者都不超过全局上限）",
                  file=sys.stderr, flush=True)
        try:
            ctl.dispatch(store, once=a.once)
        except ctl.QueueBusy as busy:
            # Not a failure: the running worker schedules this session's tasks too.
            print(f"cli-manager: {busy}", file=sys.stderr, flush=True)
            return {"queue": "already_running", "dynamic_limit": busy.dynamic}
        if not a.once:
            notice(store, budget=5.0)
        return None
    if group == "image-sheet":
        return image_sheet(store, a)
    if action == "submit":
        return submit(store, a)
    if action == "list":
        notice(store, budget=2.0, max_age=600)
        return store.rows("tasks")
    if action == "status":
        return task_status(store, a.id)
    if action == "watch":
        return watch(store, a)
    if action == "decide":
        if not isinstance(a.answers, dict):
            raise DelegateError("--answers 要求 JSON 对象")
        return ctl.decide(store, a.id, a.request, a.action, a.answers, a.message, a.always)
    if action == "cancel":
        ctl.stop_task(store, a.id)
        return task_status(store, a.id)
    if action in {"retry", "resume"}:
        if getattr(a, "all_interrupted", False):
            result = {"queued": [], "skipped": []}
            for task in store.rows("tasks"):
                if task["state"] != "interrupted":
                    continue
                try:
                    ctl.requeue(store, task["id"], native=True, note=a.note, interrupted_only=True)
                except DelegateError as error:
                    result["skipped"].append({"id": task["id"], "reason": str(error)})
                    continue
                result["queued"].append(task["id"])
                if len(result["queued"]) == a.limit:
                    break
            return result
        if getattr(a, "limit", None):
            raise DelegateError("--limit 仅用于 --all-interrupted")
        return ctl.requeue(store, a.id, native=action == "resume", note=a.note)
    if action == "handoff":
        if a.command_2 == "prepare":
            return ctl.prepare_handoff(store, a.id)
        return ctl.start_handoff(store, a.id, a.to, a.brief.read_text(), a.authorize_target, a.source,
                                 a.model, a.effort, authorize_access=a.authorize_access,
                                 confirm_full=a.confirm_full)
    if action == "review":
        task = ctl.review(store, a.id, a.command_2, a.revision, a.note)
        return {**task, "revision_help": "report 为原始报告摘要，approved 为含审核验证结果的版本摘要，应用时使用 approved"}
    if action == "apply":
        if a.mode != "recover" and not a.revision:
            raise DelegateError("--revision 需要提供已审核版本")
        if a.mode in {"integrate", "record-integration"}:
            return ctl.integrate(store, a.id, a.revision, record=a.mode == "record-integration")
        return ctl.apply_task(store, a.id, a.revision, a.mode)
    if action == "cleanup":
        if a.all_finished == bool(a.id):
            raise DelegateError("请给出任务 ID，或用 --all-finished 处理全部已结束任务")
        if a.all_finished:
            return ctl.cleanup_finished(store, states=a.state, older_than=a.older_than, confirmed=a.confirm, artifacts=a.artifacts)
        if a.state or a.older_than is not None:
            raise DelegateError("--state 和 --older-than 只配合 --all-finished 使用")
        return ctl.cleanup(store, a.id, a.confirm, artifacts=a.artifacts)
    if action == "export":
        return ctl.export_image(store, a.id, a.revision, a.output)
    raise DelegateError("未知命令")


def main(argv=None):
    if sys.version_info < (3, 11):
        print("cli-manager 需要 Python 3.11 或更高版本", file=sys.stderr)
        return 2
    args = parse(argv)
    os.umask(0o077)
    try:
        if os.environ.get("CLI_DELEGATE_DEPTH") not in (None, "", "0"):
            raise DelegateError("受管子代理不能再次调用调度器")
        if args.command == "state":
            from cli_manager.migration import migrate
            emit(migrate(args.dry_run))
            return 0
        store = Store()
        try:
            result = run(store, args)
            if result is not None:
                emit(result)
            return 1 if isinstance(result, dict) and result.get("state") == "blocked" else 0
        finally:
            store.db.close()
    except (DelegateError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"cli-manager: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
