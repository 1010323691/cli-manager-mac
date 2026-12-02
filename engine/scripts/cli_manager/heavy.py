"""Host resource pools shared by workers using one controller state directory."""
import argparse
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import time
from pathlib import Path

ENTRY = Path(__file__).resolve().parents[1] / "cm-heavy"
RULES = "game（游戏浏览器、Electron）默认互斥，可与 Blender 并行，两类合计最多 2 路；test（vitest、tsc）独立 2 路。"
PATTERNS = {"game": r"game_shot|av_shot|shell_shot|msedge|microsoft edge|chrome|chromium|playwright|puppeteer|electron",
            "blender": r"blender", "test": r"\b(vitest|tsc)\b|npm (run )?test\b"}


def infer(command):
    for name, default in PATTERNS.items():
        if re.search(os.getenv("CM_HEAVY_PATTERN_" + name.upper(), default), command, re.I):
            return name


def wrapped(command):
    # Approve only a single literal invocation. Shell control operators can start
    # another workload outside the pool.
    shell = re.fullmatch(r"(?:/bin/)?(?:zsh|bash|sh) -l?c '([^']*)'", command)
    if shell:
        command = shell[1]
    if re.search(r"[;&|<>$`\n()]", command):
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if not words or words[0] != str(ENTRY) or "--" not in words:
        return None
    split = words.index("--")
    opts, child = words[1:split], words[split+1:]
    if not child:
        return None
    if len(opts) == 3 and opts[0] == "--class" and opts[1] in PATTERNS:
        if infer(" ".join(child)) not in (None, opts[1]):
            return None
    elif len(opts) != 1 or not infer(" ".join(child)):
        return None
    return shlex.join(child)


def rows(directory):
    active = []
    for path in directory.glob("*.json"):
        with path.open("r+") as record:
            try:
                fcntl.flock(record, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                active.append(json.load(record))
            else:
                path.unlink()
    return active


def main(argv=None):
    parser = argparse.ArgumentParser(prog="cm-heavy")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--class", dest="category", choices=PATTERNS)
    parser.add_argument("label", nargs="?")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    root = Path(os.getenv("CLI_MANAGER_STATE") or "~/.cli-delegate-v2").expanduser()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = root / "heavy"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "pool.lock").open("a") as gate:
        if args.status:
            fcntl.flock(gate, fcntl.LOCK_EX)
            print(json.dumps(rows(directory), ensure_ascii=False))
            return 0
        category = args.category or infer(" ".join(args.command))
        if not args.command or not category:
            parser.error("用法：cm-heavy [--class game|blender|test] 标签 -- 命令")
        limits = {key: int(os.getenv("CM_HEAVY_" + key.upper(), default))
                  for key, default in dict(total=2, game=1, test=2).items()}
        if min(limits.values()) < 1:
            parser.error("并发上限必须为正整数")
        parent = os.getpid()
        stopped = False

        def stop(*_):
            nonlocal stopped
            stopped = True

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, stop)
        # The supervisor survives a SIGKILL of the caller and reaps the group.
        supervisor = os.fork()
        if supervisor:
            while True:
                pid, status = os.waitpid(supervisor, os.WNOHANG)
                if pid:
                    return os.waitstatus_to_exitcode(status) % 256
                if stopped:
                    os.kill(supervisor, signal.SIGTERM)
                time.sleep(.05)
        os.setsid()
        child = None
        record = None
        info = dict(pid=parent, label=args.label, category=category, state="waiting")
        try:
            while not stopped and os.getppid() == parent:
                fcntl.flock(gate, fcntl.LOCK_EX)
                try:
                    held = [r["category"] for r in rows(directory) if r["state"] == "holding"]
                    fits = (held.count("test") < limits["test"] if category == "test" else
                            len(held) - held.count("test") < limits["total"] and
                            (category != "game" or held.count("game") < limits["game"]))
                    if record is None:
                        record = (directory / f'{os.getpid()}.json').open("w")
                        fcntl.flock(record, fcntl.LOCK_EX)
                        json.dump(info, record)
                        record.flush()
                    if fits:
                        record.seek(0)
                        json.dump(dict(info, state="holding"), record)
                        record.truncate()
                        record.flush()
                        child = subprocess.Popen(args.command, start_new_session=True)
                        break
                finally:
                    fcntl.flock(gate, fcntl.LOCK_UN)
                time.sleep(.1)
            while child and not stopped and os.getppid() == parent:
                if child.poll() is not None:
                    return child.returncode % 256
                time.sleep(.05)
            return 143
        finally:
            if child:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
            if record:
                record.close()
