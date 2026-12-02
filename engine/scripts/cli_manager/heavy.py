"""Host resource pools shared by workers using one controller state directory."""
import argparse
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

ENTRY = Path(__file__).resolve().parents[1] / "cm-heavy"
RULES = "game（游戏浏览器、Electron）默认互斥，可与 Blender 并行，两类合计最多 2 路；test（vitest、tsc）独立 2 路。"
PATTERNS = {"game": r"game_shot|av_shot|shell_shot|msedge|microsoft edge|chrome|chromium|playwright|puppeteer|electron",
            "blender": r"blender", "test": r"\b(vitest|tsc)\b|(?:npm|pnpm|yarn) (?:run )?test\b"}


def infer(command):
    for name, default in PATTERNS.items():
        if re.search(os.getenv("CM_HEAVY_PATTERN_" + name.upper(), default), command, re.I):
            return name


OPERATORS = set(";&|<>()")
LAUNCHERS = {"node", "npx", "npm", "pnpm", "yarn", "bunx", "python", "python3", "uv", "env", "bash", "sh", "zsh"}


def unwrap(command):
    """The command a Codex `/bin/zsh -lc '...'` display stands for (quotes spliced as '"'"' are undone)."""
    try:
        outer = shlex.split(command)
    except ValueError:
        return command
    if len(outer) == 3 and re.fullmatch(r"(?:/bin/)?(?:zsh|bash|sh)", outer[0]) and outer[1] in ("-c", "-lc"):
        return outer[2]
    return command


def segments(command):
    """Simple commands split at unquoted control operators, or None when the text cannot be parsed."""
    parts, words, word = [], [], []
    quote = ""
    started = False
    i = 0
    while i < len(command):
        char = command[i]
        i += 1
        if char == "\\" and quote != "'":
            if i == len(command):
                return None
            following = command[i]
            if not quote or following in '\\"$`\n':
                i += 1
                if following != "\n":
                    word.append(following)
                    started = True
                continue
        if quote != "'" and (char == "`" or (char == "$" and command.startswith("(", i))):
            return None
        if quote:
            if char == quote:
                quote = ""
            else:
                word.append(char)
        elif char in ("'", '"'):
            quote = char
            started = True
        elif char == "#" and not started:
            newline = command.find("\n", i)
            i = len(command) if newline < 0 else newline
        elif char in OPERATORS or char in " \t\n":
            if started:
                words.append("".join(word))
                word = []
                started = False
            if words and (char in OPERATORS or char == "\n"):
                parts.append(words)
                words = []
        else:
            word.append(char)
            started = True
    if quote:
        return None
    if started:
        words.append("".join(word))
    if words:
        parts.append(words)
    return parts


def launched(words):
    """The words that name what a simple command runs: the program, and the script after a launcher."""
    named = []
    for index, word in enumerate(words):
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word, re.S):
            continue
        named.append(os.path.basename(word))
        if named[-1] in {"npm", "pnpm", "yarn", "npx"}:
            manager = named[-1]
            value_options = {
                "npm": {"--prefix", "-C", "--workspace", "-w", "--userconfig", "--cache", "--registry"},
                "pnpm": {"--filter", "-F", "--dir", "-C", "--package"},
                "yarn": {"--cwd"},
                "npx": {"-p", "--package"},
            }[manager]
            args = iter(words[index + 1:])

            def operand():
                for arg in args:
                    if arg in value_options:
                        next(args, None)
                    elif not arg.startswith("-"):
                        return arg
                return ""

            target = operand()
            if manager != "npx":
                if target in {"run", "run-script", "exec", "x", "dlx"}:
                    if target in {"dlx", "exec"}:
                        value_options.update(("-p", "--package"))
                    target = operand()
                elif manager == "npm" and target in {"t", "tst"}:
                    target = "test"
            named.append(os.path.basename(target))
            break
        if os.path.basename(word) not in LAUNCHERS and not word.startswith("-"):
            break
    return " ".join(named)


def detect(command):
    """Heavy class of anything the command would launch (None when it launches nothing heavy)."""
    parts = segments(unwrap(command))
    if parts is None:
        return infer(command)
    for words in parts:
        # A pool invocation that failed `wrapped` (bad form, wrong class) still launches its child.
        found = infer(" ".join(words) if words and words[0] == str(ENTRY) else launched(words))
        if found:
            return found
    return None


def wrapped(command):
    # Approve only a single invocation of the pool entry: unquoted control operators could start
    # another workload outside the pool. Quoted '&', '$' and the like stay ordinary arguments.
    parts = segments(unwrap(command))
    if not parts or len(parts) != 1:
        return None
    words = parts[0]
    if not words or words[0] != str(ENTRY) or "--" not in words:
        return None
    split = words.index("--")
    opts, child = words[1:split], words[split+1:]
    if not child:
        return None
    if len(opts) in (2, 3) and opts[0] == "--class" and opts[1] in PATTERNS:
        if infer(launched(child)) not in (None, opts[1]):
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
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) >= 4 and argv[0] == "--class" and argv[2] == "--":
        argv = [*argv[:2], os.path.basename(argv[3]), *argv[2:]]
    args = parser.parse_args(argv)
    # Attempts get CM_HEAVY_DIR only: exporting the controller state into an attempt would let its
    # commands reach the live queue database.
    pool = os.getenv("CM_HEAVY_DIR")
    root = Path(os.getenv("CLI_MANAGER_STATE") or "~/.cli-delegate-v2").expanduser()
    if not pool:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = Path(pool).expanduser() if pool else root / "heavy"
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
                # Let browsers and Blender close their profiles and files before the hard stop.
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        child.poll()
                        os.killpg(child.pid, 0)
                        time.sleep(.05)
                    os.killpg(child.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                child.wait()
            if record:
                record.close()
