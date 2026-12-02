import sqlite3
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import delegate
from cli_manager import controller
from cli_manager.store import Store, DelegateError, lock


class ControlPlaneTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name))
        self.addCleanup(self.store.db.close)

    def test_busy_retry(self):
        holder = sqlite3.connect(self.store.root / "state.sqlite3")
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        self.store.db.execute("PRAGMA busy_timeout=1")
        with patch("cli_manager.store.time.sleep") as wait:
            with self.assertRaises(DelegateError), self.store.transaction():
                self.fail("write lock still held")
            self.assertEqual(wait.call_count, 2)
        with patch("cli_manager.store.time.sleep", side_effect=lambda _: holder.rollback()):
            with self.store.transaction():
                self.store.event(None, "acquired")

    def test_cursor(self):
        self.store.put("tasks", dict(id="done", state="review"))
        self.store.event("done", "attempt_finished")
        args = delegate.parse(["queue", "watch", "--since", "0"])
        first = delegate.queue_watch(self.store, args)
        self.assertEqual(first["reason"], "settled")
        args.since = first["since"]
        self.assertEqual(delegate.queue_watch(self.store, args)["reason"], "idle")

    def test_worker_description_survives_unlock(self):
        seen = []
        @contextmanager
        def observe(path, **kwargs):
            with lock(path, **kwargs):
                yield
            seen.append((path.parent / controller.QUEUE_WORKER_INFO).exists())
        with patch.object(controller, "lock", observe), patch.object(controller, "_dispatch"), patch.object(controller, "identity", return_value="pid"):
            controller.dispatch(self.store, once=True)
        self.assertEqual(seen, [True, False])

    def test_blocked_resume_can_handoff(self):
        task = dict(id="job", kind="code", state="queued", native_resume=True, blocked_by="eligible_instance",
                    attempt="old", target="src", handoff_targets=["dst"], bindings={"dst": 1})
        self.store.put("tasks", task)
        for name in ("src", "dst"):
            self.store.put("instances", dict(id=name, provider="codex", generation=1, bound_account="account"))
        self.store.put("attempts", dict(id="old", task="job", state="review", instance="src",
                                        checkpoint="commit", report="rev"))
        reports = self.store.task_dir("job") / "reports"
        reports.mkdir(parents=True)
        (reports / "rev.json").write_text("{}")
        self.assertIn("handoff_hint", delegate.task_status(self.store, "job"))
        material = controller.prepare_handoff(self.store, "job")
        result = controller.start_handoff(self.store, "job", "dst", "继续修订", False, material["source"])
        self.assertEqual(result["target"], "dst")
        self.assertFalse(result["native_resume"])

    def test_batch_skips_ineligible_and_limits_success(self):
        self.store.put("instances", dict(id="local", generation=1, bound_account="account"))
        for name in ("bad", "first", "second"):
            self.store.put("tasks", dict(id=name, state="interrupted", kind="code", dependencies=[], attempt=name))
            self.store.put("attempts", dict(id=name, task=name, state="interrupted", instance="local",
                                           session=name if name != "bad" else None, generation=1, account="account",
                                           work=str(self.store.root), revisions=[]))
        args = delegate.parse(["task", "resume", "--all-interrupted", "--limit", "1", "--note", "继续"])
        result = delegate.run(self.store, args)
        self.assertEqual(result["queued"], ["first"])
        self.assertEqual(result["skipped"][0]["id"], "bad")
        self.assertEqual(self.store.get("tasks", "first")["continue_note"], "继续")
