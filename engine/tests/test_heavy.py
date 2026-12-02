import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from cli_manager import backend, heavy


class HeavyTest(unittest.TestCase):
    def test_pools_and_release(self):
        with tempfile.TemporaryDirectory() as temp:
            env = dict(os.environ, CLI_MANAGER_STATE=temp)
            jobs = []

            def start(category, label):
                job = subprocess.Popen([heavy.ENTRY, "--class", category, label, "--", "/bin/sleep", "60"], env=env)
                jobs.append(job)
                return job

            def until(expected):
                for _ in range(80):
                    rows = json.loads(subprocess.check_output([heavy.ENTRY, "--status"], env=env))
                    if {r["label"]: r["state"] for r in rows} == expected:
                        return
                    time.sleep(.05)
                self.fail(rows)

            try:
                game = start("game", "one")
                start("blender", "two")
                until(dict(one="holding", two="holding"))
                start("game", "three")
                second = start("blender", "four")
                start("test", "five")
                start("test", "six")
                until(dict(one="holding", two="holding", three="waiting", four="waiting",
                           five="holding", six="holding"))
                start("test", "seven")
                second.terminate()
                second.wait(5)
                jobs[1].terminate()
                jobs[1].wait(5)
                until(dict(one="holding", three="waiting", five="holding", six="holding", seven="waiting"))
                game.kill()
                game.wait(5)
                until(dict(three="holding", five="holding", six="holding", seven="waiting"))
            finally:
                for job in jobs:
                    job.terminate()
                for job in jobs:
                    job.wait(5)

    def test_command_exit_reaps_background_process(self):
        with tempfile.TemporaryDirectory() as temp:
            env = dict(os.environ, CLI_MANAGER_STATE=temp)
            job = subprocess.run([heavy.ENTRY, "--class", "test", "cleanup", "--", "/bin/sh", "-c",
                                  "sleep 60 & echo $!; exit 7"], capture_output=True, env=env, timeout=5)
            self.assertEqual(job.returncode, 7)
            pid = int(job.stdout)
            for _ in range(40):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(.05)
            else:
                self.fail("后台进程仍在运行")
            self.assertEqual(json.loads(subprocess.check_output([heavy.ENTRY, "--status"], env=env)), [])

    def test_preserves_exit_seven_on_group_permission_error(self):
        code = """
from cli_manager import heavy
from unittest.mock import patch
with patch.object(heavy.os, 'killpg', side_effect=PermissionError):
    raise SystemExit(heavy.main(['--class', 'test', 'exit', '--', '/bin/sh', '-c', 'exit 7']))
"""
        with tempfile.TemporaryDirectory() as temp:
            for _ in range(20):
                job = subprocess.run([sys.executable, "-B", "-c", code], cwd=heavy.ENTRY.parent,
                                     env=dict(os.environ, CM_HEAVY_DIR=temp), timeout=5)
                self.assertEqual(job.returncode, 7)

    def test_descendant_finishes_term_cleanup(self):
        code = """
import os, signal, sys, time
from pathlib import Path
reader, writer = os.pipe()
if os.fork():
    os.close(writer)
    os.read(reader, 1)
    os._exit(0)
def cleanup(*_):
    time.sleep(.2)
    Path(sys.argv[1]).touch()
    os._exit(0)
signal.signal(signal.SIGTERM, cleanup)
os.write(writer, b'1')
time.sleep(10)
"""
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "clean"
            subprocess.run([heavy.ENTRY, "--class", "test", "cleanup", "--", sys.executable, "-c", code,
                            marker], env=dict(os.environ, CM_HEAVY_DIR=temp), check=True, timeout=8)
            self.assertTrue(marker.exists())

    def test_explicit_class_takes_most_restrictive_match(self):
        for child in ("npx vitest run", "pnpm exec vitest unit.spec.ts"):
            self.assertEqual(heavy.wrapped(f"{heavy.ENTRY} --class test t -- {child}"), child, child)
        for child in ("npm exec playwright -- test", "npm --prefix ./test exec -- playwright test",
                      "npm test -- electron.test.js", "npx electron ."):
            self.assertIsNone(heavy.wrapped(f"{heavy.ENTRY} --class test t -- {child}"), child)
            self.assertEqual(heavy.wrapped(f"{heavy.ENTRY} --class game t -- {child}"), child, child)

    def test_command_table(self):
        cases = [
            ("npm --prefix frontend run test", "test"),
            ("npm --loglevel silent run test", "test"),
            ("pnpm --reporter silent test", "test"),
            ("yarn --mutex network vitest", "test"),
            ("npx --yes vitest", "test"),
            ("bun run test", "test"),
            ("bunx --yes tools/vitest", "test"),
            ("npm --prefix test run build", "test"),  # 目录名也参与保守判断。
            ("npm -w pkg test", "test"),
            ("npm -C app run-script test", "test"),
            ("npm --userconfig cfg t", "test"),
            ("npm --workspace=p tst", "test"),
            ("npm --prefix x run build", None),
            ("npm --prefix web=dev test", "test"),
            ("pnpm --package typescript dlx tsc", "test"),
            ("pnpm --filter web exec vitest", "test"),
            ("pnpm -F web x tsc", "test"),
            ("env CI=1 pnpm --dir app test", "test"),
            ("CI=1 yarn --cwd app test", "test"),
            ("npx -p typescript tsc --noEmit", "test"),
            ("pnpm -C app dlx --package typescript tsc", "test"),
            ("npx --package=vitest echo", None),
            ("zsh -lc 'cd app && npm -w web test'", "test"),
            ("bash -lc 'ls | pnpm test'", "test"),
            ("ls # ; blender", None),
            ("echo a#b; ls", None),
            ("echo a#b; blender", "blender"),
            ("ls\n# vitest; blender\necho ok", None),
            ("echo ok;# comment\nvitest", "test"),
            (r"echo \#; blender", "blender"),
            ("echo 'a;#' | ls", None),
            ('echo "a && #" && ls', None),
            (r"echo a\;blender", None),
            ("ls # '$(blender)", None),
        ]
        for command, category in cases:
            with self.subTest(command=command):
                self.assertEqual(heavy.detect(command), category)

    def test_wrapped_substitution_table(self):
        for arg, literal in [
            (r'"\$(literal)"', "$(literal)"), (r'"\`literal\`"', "`literal`"),
            ("'$(x)'", "$(x)"), ('"$(whoami)"', None), ('"`x`"', None),
            (r'"\\$(x)"', None), (r'\$(x)', None),
        ]:
            command = f"{heavy.ENTRY} --class test t -- vitest {arg}"
            with self.subTest(arg=arg):
                value = heavy.wrapped(command)
                self.assertEqual(shlex.split(value) if value else None,
                                 ["vitest", literal] if literal is not None else None)

    def test_package_manager_targets(self):
        for command in ("npm run test", "npm exec tsc -- --noEmit", "pnpm run test:unit", "yarn test"):
            self.assertEqual(heavy.detect(command), "test", command)

    def test_literal_arguments_survive_review(self):
        command = f"{heavy.ENTRY} --class test check -- vitest '&' '$(literal)'"
        self.assertEqual(shlex.split(heavy.wrapped(command)), ["vitest", "&", "$(literal)"])

    def test_explicit_class_ignores_filename(self):
        for label in ("", "check "):
            # A filename naming a game tool now requires the game pool (most restrictive wins).
            command = f"{heavy.ENTRY} --class test {label}-- npx vitest run electron.test.js"
            self.assertIsNone(heavy.wrapped(command))
            self.assertEqual(heavy.wrapped(command.replace("--class test", "--class game")),
                             "npx vitest run electron.test.js")
        with tempfile.TemporaryDirectory() as temp:
            job = subprocess.run([heavy.ENTRY, "--class", "test", "--", "/bin/echo", "electron.test.js"],
                                 env=dict(os.environ, CM_HEAVY_DIR=temp), capture_output=True, check=True)
            self.assertEqual(job.stdout.strip(), b"electron.test.js")

    def test_inference(self):
        for command, category in [("node game_shot.mjs", "game"), ("electron", "game"),
                                  ("blender -b", "blender"), ("npx tsc", "test")]:
            self.assertEqual(heavy.infer(command), category)
        with patch.dict(os.environ, CM_HEAVY_PATTERN_GAME="render-scene"):
            self.assertEqual(heavy.infer("render-scene"), "game")

    def test_wrapped_codex_display(self):
        query = f"{heavy.ENTRY} --class game shot -- node assets/scripts/game_shot.mjs --query 'q=ultra&dpr=1' --out \"$PWD/x\""
        display = "/bin/zsh -lc '" + query.replace("'", "'\"'\"'") + "'"
        self.assertIn("q=ultra&dpr=1", heavy.wrapped(display))
        self.assertIsNone(heavy.wrapped(f"/bin/zsh -lc '{heavy.ENTRY} shot -- node game_shot.mjs && node game_shot.mjs'"))
        self.assertIsNone(heavy.wrapped(f"{heavy.ENTRY} shot -- node game_shot.mjs $(touch x)"))

    def test_detect_launched_program(self):
        for command, category in [("/bin/zsh -lc 'ls desktop/node_modules/electron'", None),
                                  ("rg -n playwright docs", None),
                                  ("/bin/zsh -lc 'cd work && env TMPDIR=t node assets/scripts/game_shot.mjs --port 5'", "game"),
                                  ("npx vitest run", "test"), ("/Applications/Blender.app/Contents/MacOS/Blender -b", "blender")]:
            self.assertEqual(heavy.detect(command), category, command)

    def test_attempt_env_has_pool_not_state(self):
        from cli_manager.store import Store
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "state"
            store = Store(root)
            with patch.dict(os.environ, CLI_MANAGER_STATE=str(root)):
                env = backend.environment(store, {"id": "inst", "provider": "codex"}, {"id": "attempt-1", "instance": "inst"})
            self.assertNotIn("CLI_MANAGER_STATE", env)
            self.assertEqual(env["CM_HEAVY_DIR"], str(store.root / "heavy"))

    def test_smart_approval(self):
        gate = backend.CodexGate.__new__(backend.CodexGate)
        gate.capabilities = {"access": "smart"}
        gate.task, gate.attempt, gate.env = {}, {"cwd": "/tmp"}, {}
        gate.denied, gate.secrets, gate.own = set(), [], ["/tmp"]
        gate.readable, gate.writable = [], ["/tmp"]
        gate.event, gate.settle, gate.steer = Mock(), Mock(), Mock()
        for command, decision in [("vitest run", "decline"),
                                  ("npm run test", "decline"), ("npm exec tsc -- --noEmit", "decline"),
                                  (f"{heavy.ENTRY} check -- vitest '&' '$(literal)'", "accept"), (f"{heavy.ENTRY} check -- vitest run", "accept"),
                                  (f"{heavy.ENTRY} --class blender check -- vitest run", "decline")]:
            self.assertEqual(gate.handle(gate.METHODS[0], {"command": command})["decision"], decision)
            if decision == "decline":
                self.assertIn(str(heavy.ENTRY), gate.steer.call_args.args[0])

    def test_attempt_nice_inherited(self):
        code = """
import delegate, os, subprocess, sys
from types import SimpleNamespace

def observe(*args):
    subprocess.run([sys.executable, '-c', 'import os; print(os.getpriority(os.PRIO_PROCESS, 0))'], check=True)

delegate.ctl.execute = observe
delegate.run(None, SimpleNamespace(command='_attempt', id='fixture', reservation=None))
"""
        for value in ("10", "14"):
            output = subprocess.check_output([sys.executable, "-B", "-c", code], cwd=heavy.ENTRY.parent,
                                             env=dict(os.environ, CM_ATTEMPT_NICE=value))
            self.assertGreaterEqual(int(output), int(value))
