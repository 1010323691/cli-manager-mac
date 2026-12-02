import fcntl
import io
import json
import subprocess
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from cli_manager import store
from cli_manager.migration import migrate


class MigrationTest(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.old = home / ".cli-delegate-v2"
        self.new = home / ".cli-manager"
        self.enterContext(patch.dict(os.environ, HOME=str(home), CLI_MANAGER_STATE="", CLI_DELEGATE_V2_STATE=""))
        self.enterContext(patch.object(store, "_warned_legacy", False))

    def test_defaults(self):
        self.assertEqual(store.default_state_root(), self.new)
        self.old.mkdir()
        with redirect_stderr(io.StringIO()) as warnings:
            for _ in range(2):
                self.assertEqual(store.default_state_root(), self.old)
        self.assertEqual(warnings.getvalue().count("delegate.py state migrate"), 1)
        self.old.rmdir()
        self.new.mkdir()
        self.assertEqual(store.default_state_root(), self.new)
        os.environ["CLI_DELEGATE_V2_STATE"] = str(self.old)
        self.assertEqual(store.default_state_root(), self.old)
        os.environ["CLI_MANAGER_STATE"] = str(self.new)
        self.assertEqual(store.default_state_root(), self.new)

    def seed(self, state="review"):
        db = store.Store(self.old)
        db.put("tasks", {"id": "one", "state": state, "paths": [str(self.old / "a"), "text " + str(self.old / "a")]})
        db.put("attempts", {"id": "try1", "task": "one", "instance": "x", "state": "ok",
                            "file": str(self.old / "log")})
        db.event("one", "sample", file=str(self.old / "log"))
        db.db.close()
        config = self.old / "instances/x/cli/config.toml"
        config.parent.mkdir(parents=True)
        config.write_text(f'[projects."{self.old}/instances/x/attempts/y/work"]\ntrust_level="trusted"\n[other]\nx=1\n')
        return config

    def test_move(self):
        config = self.seed()
        script = Path(__file__).resolve().parents[1] / "scripts/delegate.py"
        env = dict(os.environ, CLI_DELEGATE_DEPTH="")
        before = {p: p.read_bytes() for p in self.old.rglob("*") if p.is_file()}
        plan = json.loads(subprocess.check_output(
            [sys.executable, "-B", script, "state", "migrate", "--dry-run"], env=env))
        self.assertEqual(before, {p: p.read_bytes() for p in self.old.rglob("*") if p.is_file()})
        self.assertEqual(plan["replaced_rows"], {"tasks": 1, "attempts": 1, "events": 1})
        self.assertFalse(self.new.exists())
        self.assertIn("trusted", config.read_text())
        self.assertEqual(plan["replaced_rows"], migrate()["replaced_rows"])
        self.assertEqual(self.old.readlink(), self.new)
        self.assertEqual(config.read_text(), "[other]\nx=1\n")
        db = store.Store()
        self.addCleanup(db.db.close)
        self.assertEqual(db.root, self.new)
        self.assertEqual(db.get("tasks", "one")["paths"], [str(self.new / "a"), "text " + str(self.old / "a")])

    def test_active(self):
        self.seed("queued")
        before = (self.old / "state.sqlite3").read_bytes()
        with self.assertRaisesRegex(store.DelegateError, "queued"):
            migrate()
        self.assertFalse(self.new.exists())
        self.assertEqual(before, (self.old / "state.sqlite3").read_bytes())

    def test_stale_attempt_of_finished_task(self):
        self.seed("applied")
        db = store.Store(self.old)
        db.put("attempts", {"id": "old", "task": "one", "instance": "x", "state": "waiting_quota"})
        db.db.close()
        migrate()
        self.assertEqual(self.old.readlink(), self.new)

    def test_existing(self):
        self.seed()
        self.new.mkdir()
        with self.assertRaisesRegex(store.DelegateError, "目标"):
            migrate()
        self.assertFalse(self.old.is_symlink())
        self.assertFalse(list(self.new.iterdir()))

    def test_worker(self):
        self.seed()
        lock = self.old / "locks/queue-worker"
        lock.parent.mkdir()
        with lock.open("w") as worker:
            fcntl.flock(worker, fcntl.LOCK_EX)
            with self.assertRaisesRegex(store.DelegateError, "worker"):
                migrate()
        self.assertFalse(self.new.exists())
