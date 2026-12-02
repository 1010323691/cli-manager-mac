"""Task endings and the working copies they leave: which states end a task, what is reclaimed, and when."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import delegate
from cli_manager import controller
from cli_manager.store import DelegateError, lock as store_lock
from test_delegate import CliTest as Harness


class MeasureTest(unittest.TestCase):
    def test_duration_accepts_units_and_plain_seconds(self):
        self.assertEqual([delegate.duration(text) for text in ("90", "30m", "12h", "7d", "1.5h")],
                         [90, 1800, 43200, 604800, 5400])
        with self.assertRaises(Exception):
            delegate.duration("soon")

    def test_sizes_are_readable(self):
        self.assertEqual([controller.human_size(count) for count in (0, 1536, 5 * 1024 ** 3, 3 * 1024 ** 4)],
                         ["0 B", "1.5 KB", "5.0 GB", "3.0 TB"])

    def test_usage_counts_blocks_once_and_stops_at_the_deadline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "a").write_bytes(b"x" * 100_000)
            os.link(root / "a", root / "b")
            single = controller.disk_usage([root / "a"])[0]
            self.assertGreaterEqual(single, 100_000)
            total, complete = controller.disk_usage([root])
            self.assertTrue(complete)
            self.assertLess(total, single * 2)
            self.assertEqual(controller.disk_usage([root], deadline=time.monotonic() - 1), (0, False))

    def test_read_only_directories_are_removed(self):
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp) / "cache"
            (tree / "module").mkdir(parents=True)
            (tree / "module" / "file").write_text("x")
            (tree / "sealed" / "inner").mkdir(parents=True)
            (tree / "sealed" / "inner" / "file").write_text("x")
            locked = (tree / "sealed" / "inner", tree / "sealed", tree / "module")
            for folder, mode in zip(locked, (0o000, 0o000, 0o500)):
                folder.chmod(mode)
            self.addCleanup(lambda: [folder.chmod(0o700) for folder in reversed(locked) if folder.exists()])
            controller.remove_tree(tree)
            self.assertFalse(tree.exists())


class CleanupTest(unittest.TestCase):
    """End to end through the public CLI against the protocol fixture."""
    # Borrow the harness helpers without inheriting (and re-running) the base suite.
    kill_workers, git, cli, register = Harness.kill_workers, Harness.git, Harness.cli, Harness.register
    launch, wait, submit, approve = Harness.launch, Harness.wait, Harness.submit, Harness.approve

    def setUp(self):
        Harness.setUp(self)
        self.env.pop("CLI_MANAGER_AUTO_CLEANUP", None)
        self.env.pop("CLI_MANAGER_RESIDUE_WARN_GB", None)
        self.register("claude1", "claude", "claude@example.invalid")

    def finish(self, name, prompt, *args, state="review"):
        self.submit(name, "claude1", prompt, *args)
        self.launch()
        return self.wait(name, {state})

    def copies(self, name):
        """Working copies of the task that still exist, as names relative to the state directory."""
        paths = [self.store.attempt_dir(attempt) / part for attempt in self.store.rows("attempts")
                 if attempt["task"] == name for part in controller.WORKING_PARTS]
        paths += [self.store.task_dir(name) / part for part in ("baseline.git", "integration")]
        return sorted(path.relative_to(self.store.root).parts[-1] for path in paths if path.exists())

    def events(self, name):
        return [event["type"] for event in self.store.events(name, 0)]

    def evidence(self, name):
        folder = self.store.task_dir(name)
        logs = [Path(attempt["logs"]) for attempt in self.store.rows("attempts") if attempt["task"] == name]
        return (sorted(path.suffix for path in (folder / "reports").iterdir()),
                any((folder / "checkpoints").glob("*.patch")), (folder / "brief.md").is_file(),
                all((path / "events.jsonl").is_file() for path in logs))

    def test_applied_and_cancelled_tasks_keep_only_their_records(self):
        status = self.finish("done", "edit change.txt delivered")
        self.assertEqual(self.copies("done"), ["baseline.git", "repo.git", "tmp", "work"])
        revision = self.approve(status)
        self.assertIn("work", self.copies("done"))  # approved: the patch still waits to be applied
        self.cli("task", "apply", "done", "--revision", revision, "--apply")
        self.assertEqual(self.copies("done"), [])
        self.assertEqual((self.project / "change.txt").read_text(), "delivered\n")
        suffixes, patch_kept, brief, logs = self.evidence("done")
        self.assertTrue({".json", ".md"} <= set(suffixes) and patch_kept and brief and logs)
        self.assertTrue((self.store.task_dir("done") / "apply.json").is_file())
        self.assertIn("auto_cleaned", self.events("done"))
        # Repeating the application and reading the task still work without the working copy.
        self.assertEqual(self.cli("task", "apply", "done", "--revision", revision, "--apply")["state"], "applied")
        self.assertEqual(self.cli("task", "status", "done")["state"], "applied")

        self.finish("dropped", "edit change.txt unwanted")
        self.assertEqual(self.cli("task", "cancel", "dropped")["state"], "cancelled")
        self.assertEqual(self.copies("dropped"), [])
        self.assertEqual(self.evidence("dropped")[1:], (True, True, True))
        self.assertIsInstance(self.store.get("tasks", "dropped")["finished"], float)

    def test_running_task_is_reclaimed_only_after_it_stops(self):
        self.submit("live", "claude1", "edit change.txt partial\nwait-for-cancel")
        self.launch()
        self.wait("live", {"running"})
        deadline = time.monotonic() + 10
        while "work" not in self.copies("live") and time.monotonic() < deadline:
            time.sleep(.05)
        controller.settle(self.store, "live")
        self.assertIn("work", self.copies("live"))
        self.cli("task", "cleanup", "live", "--confirm", code=2)
        self.cli("task", "cancel", "live")
        self.assertIn("work", self.copies("live"))  # the worker has not stopped yet
        self.wait("live", {"cancelled"})
        deadline = time.monotonic() + 10
        while self.copies("live") and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertEqual(self.copies("live"), [])

    def test_approved_task_can_be_cancelled_and_invalidates_downstream(self):
        upper = self.finish("upper", "edit change.txt upper")
        self.approve(upper)
        self.cli("task", "cleanup", "upper", "--confirm", code=2)
        self.finish("lower", "require change.txt upper\nedit untouched.txt lower", "--depends-on", "upper")
        cancelled = self.cli("task", "cancel", "upper")
        self.assertEqual((cancelled["state"], cancelled["approved"]), ("cancelled", None))
        self.assertEqual(self.cli("task", "status", "lower")["state"], "stale")
        # The stale downstream task is unfinished and still names its upstream.
        self.assertIn("work", self.copies("upper"))
        self.cli("task", "cancel", "upper", code=2)
        self.cli("task", "cancel", "lower")
        self.assertEqual((self.copies("lower"), self.copies("upper")), ([], []))
        self.assertTrue(self.cli("task", "cleanup", "upper", "--confirm")["eligible"])

    def test_cancelling_approved_upstream_marks_undispatched_downstream_stale(self):
        self.approve(self.finish("upper", "edit change.txt upper"))
        self.submit("waiting", "claude1", "edit untouched.txt later", "--depends-on", "upper")
        self.submit("further", "claude1", "edit untouched.txt last", "--depends-on", "waiting")
        self.cli("task", "cancel", "upper")
        self.assertEqual([self.store.get("tasks", name)["state"] for name in ("waiting", "further")], ["stale", "stale"])
        self.launch()  # nothing is left for the queue to wait on
        self.assertEqual(self.store.rows("attempts")[1:], [])
        # Requesting changes is not final: an undispatched task keeps waiting for the next approval.
        again = self.finish("again", "edit change.txt again")
        self.submit("patient", "claude1", "edit untouched.txt patient", "--depends-on", "again")
        self.cli("task", "review", "request-changes", "again", "--revision", again["report"], "--note", "重做")
        self.assertEqual(self.store.get("tasks", "patient")["state"], "queued")

    def test_tasks_finished_before_the_upgrade_are_left_to_manual_cleanup(self):
        revision = self.approve(self.finish("legacy", "edit change.txt legacy"))
        self.env["CLI_MANAGER_AUTO_CLEANUP"] = "0"
        self.cli("task", "apply", "legacy", "--revision", revision, "--apply")
        self.env.pop("CLI_MANAGER_AUTO_CLEANUP")
        row = self.store.get("tasks", "legacy")
        row.pop("finished")  # as recorded by the previous engine
        self.store.put("tasks", row)
        self.finish("newer", "require change.txt legacy\nedit untouched.txt newer", "--depends-on", "legacy")
        self.cli("task", "cancel", "newer")
        self.assertEqual(self.copies("newer"), [])
        self.assertEqual(self.copies("legacy"), ["baseline.git", "repo.git", "tmp", "work"])
        self.cli("task", "apply", "legacy", "--revision", revision, "--apply")
        self.assertIn("work", self.copies("legacy"))
        preview = self.cli("task", "cleanup", "--all-finished", "--state", "applied")
        self.assertEqual([plan["task"] for plan in preview["tasks"]], ["legacy"])

    def test_shared_ancestors_are_visited_once(self):
        now = time.time()
        names = [f"n{index:02d}" for index in range(20)]
        for index, name in enumerate(names):
            self.store.put("tasks", {"id": name, "state": "cancelled", "kind": "code", "finished": now,
                                     "dependencies": names[max(0, index - 2):index], "attempt": None})
        calls = []
        with patch.object(controller, "reclaim", side_effect=lambda store, name: calls.append(name)):
            controller.settle(self.store, names[-1])
        self.assertEqual(sorted(calls), names)

    def test_cancelling_an_approved_task_waits_for_its_lock(self):
        self.approve(self.finish("held", "edit change.txt held"))
        with store_lock(self.store.root / "locks" / "task-held"), patch.object(controller.time, "sleep"), \
                patch.object(controller.time, "monotonic", side_effect=[0, 10]):
            with self.assertRaises(DelegateError):  # an export or application in progress owns it
                controller.stop_task(self.store, "held")
        self.assertEqual(self.store.get("tasks", "held")["state"], "approved")
        with self.assertRaises(DelegateError):  # approved after the caller looked: not cancelled unlocked
            controller.cancel(self.store, "held", False)
        controller.stop_task(self.store, "held")
        self.assertEqual((self.store.get("tasks", "held")["state"], self.copies("held")), ("cancelled", []))

    def test_read_only_review_closes_with_its_report(self):
        (self.project / ".gitignore").write_text("design/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "ignore reports")
        status = self.finish("audit", "mkdir design\nedit design/report.md complete", "--kind", "review",
                             "--artifact-dir", "design", state="closed")
        evidence, = (self.store.task_dir("audit") / "artifacts").glob("*/design/report.md")
        self.assertEqual(evidence.read_text().strip(), "complete")
        self.cli("task", "cleanup", "audit", "--confirm")
        self.assertTrue(evidence.exists())
        self.cli("task", "cleanup", "audit", "--artifacts", "--confirm")
        self.assertFalse(evidence.exists())
        self.assertEqual(self.copies("audit"), [])
        self.assertEqual(status["approved"], status["report"])
        self.assertTrue(Path(status["report_path"]).is_file() and Path(status["summary_path"]).is_file())
        self.assertIn("review_closed", self.events("audit"))
        # Approving the same report again is harmless; a closed task cannot be reopened or cancelled.
        self.assertEqual(self.approve(status), status["report"])
        self.cli("task", "cancel", "audit", code=2)
        self.cli("task", "retry", "audit", code=2)
        # A task may wait for the review's conclusion and is applied after it.
        after = self.finish("after", "edit change.txt gated", "--depends-on", "audit")
        revision = self.approve(after)
        self.assertEqual(self.cli("task", "apply", "after", "--revision", revision, "--apply")["state"], "applied")

    def test_review_with_changes_or_verification_does_not_close_by_itself(self):
        self.submit("touched", "claude1", "edit change.txt forbidden", "--kind", "review")
        self.launch()
        deadline = time.monotonic() + 20
        while (state := self.cli("task", "status", "touched")["state"]) != "failed" and time.monotonic() < deadline:
            time.sleep(.08)
        self.assertEqual(state, "failed")
        self.assertIn("work", self.copies("touched"))  # kept for diagnosis, resume or retry

        self.cli("task", "submit", "--project", self.project, "--instance", "claude1", "--prompt", "x",
                 "--keep-open", code=2)  # only a review can be kept open
        asked = self.finish("asked", "look only", "--kind", "review", "--keep-open")
        self.assertIn("work", self.copies("asked"))
        self.cli("task", "review", "request-changes", "asked", "--revision", asked["report"], "--note", "再看一处")
        self.cli("task", "resume", "asked")
        self.launch()
        again = self.wait("asked", {"review"})
        self.assertEqual(len(again["attempts"]), 1)  # the same session answered the follow-up
        self.assertEqual(self.cli("task", "review", "approve", "asked", "--revision", again["report"])["state"], "closed")
        self.assertEqual(self.copies("asked"), [])

        status = self.finish("checked", "look only", "--kind", "review", "--verify", "true")
        self.assertIn("work", self.copies("checked"))
        with patch.object(controller, "verify_report", return_value={"status": "passed"}):
            closed = controller.review(self.store, "checked", "approve", status["report"], None)
        self.assertEqual((closed["state"], bool(closed["approved"])), ("closed", True))
        self.assertEqual(self.copies("checked"), [])

    def test_unfinished_and_depended_on_tasks_keep_their_working_copies(self):
        upper = self.finish("upper", "edit change.txt upper")
        self.assertIn("work", self.copies("upper"))  # review
        up = self.approve(upper)
        lower = self.finish("lower", "require change.txt upper\nedit untouched.txt lower", "--depends-on", "upper")
        self.cli("task", "apply", "upper", "--revision", up, "--apply")
        # Applied, but an unfinished task still depends on it.
        self.assertEqual(self.copies("upper"), ["baseline.git", "repo.git", "tmp", "work"])
        self.assertFalse(self.cli("task", "cleanup", "upper")["eligible"])
        low = self.approve(lower)
        self.cli("task", "apply", "lower", "--revision", low, "--apply")
        self.assertEqual((self.copies("lower"), self.copies("upper")), ([], []))

        waiting = self.finish("limited", "edit change.txt partial\nquota-fixture", state="waiting_quota")
        self.assertTrue(self.store.get("tasks", "limited")["native_resume"])
        controller.settle(self.store, "limited")
        self.assertTrue(Path(waiting["attempts"][-1]["work"]).is_dir())

    def test_superseded_attempt_is_reclaimed_and_the_current_one_kept(self):
        first = self.finish("again", "edit change.txt first")
        old = first["attempts"][-1]
        self.cli("task", "review", "request-changes", "again", "--revision", first["report"], "--note", "重做")
        self.assertTrue(Path(old["work"]).is_dir())  # may still be resumed natively
        self.cli("task", "retry", "again")
        self.launch()
        second = self.wait("again", {"review"})
        self.assertEqual(len(second["attempts"]), 2)
        self.assertFalse(Path(old["work"]).exists())
        self.assertTrue((Path(old["logs"]) / "events.jsonl").is_file())
        self.assertTrue(Path(second["attempts"][-1]["work"]).is_dir())
        revision = self.approve(second)
        self.assertEqual(self.cli("task", "apply", "again", "--revision", revision, "--apply")["state"], "applied")

    def test_switch_off_keeps_working_copies_until_cleanup_is_asked_for(self):
        self.env["CLI_MANAGER_AUTO_CLEANUP"] = "0"
        self.finish("kept", "edit change.txt kept")
        self.cli("task", "cancel", "kept")
        self.assertEqual(self.copies("kept"), ["baseline.git", "repo.git", "tmp", "work"])
        self.assertEqual(self.finish("audit", "look only", "--kind", "review", state="closed")["state"], "closed")
        self.assertIn("work", self.copies("audit"))
        self.assertNotIn("auto_cleaned", self.events("kept") + self.events("audit"))
        with patch.dict(os.environ, {"CLI_MANAGER_AUTO_CLEANUP": "off"}):
            controller.settle(self.store, "kept")
        self.assertIn("work", self.copies("kept"))
        plan = self.cli("task", "cleanup", "kept", "--confirm")
        self.assertEqual(plan["freed_bytes"], plan["bytes"])
        self.assertEqual(self.copies("kept"), [])

    def test_bulk_cleanup_previews_then_deletes_what_it_listed(self):
        self.env["CLI_MANAGER_AUTO_CLEANUP"] = "0"
        revision = self.approve(self.finish("applied", "edit change.txt delivered"))
        self.cli("task", "apply", "applied", "--revision", revision, "--apply")
        self.finish("cancelled", "edit untouched.txt unwanted")
        self.cli("task", "cancel", "cancelled")
        self.finish("pending", "edit untouched.txt pending")
        self.approve(self.finish("approved", "edit untouched.txt approved"))

        self.cli("task", "cleanup", code=2)
        self.cli("task", "cleanup", "applied", "--all-finished", code=2)
        self.cli("task", "cleanup", "applied", "--state", "applied", code=2)
        self.cli("task", "cleanup", "--all-finished", "--state", "review", code=2)
        self.assertEqual(self.cli("task", "cleanup", "--all-finished", "--older-than", "1d")["tasks"], [])
        only = self.cli("task", "cleanup", "--all-finished", "--state", "cancelled")
        self.assertEqual([plan["task"] for plan in only["tasks"]], ["cancelled"])

        preview = self.cli("task", "cleanup", "--all-finished", "--older-than", "0")
        self.assertEqual(([plan["task"] for plan in preview["tasks"]], preview["confirmed"]),
                         (["applied", "cancelled"], False))
        listed = [Path(path) for path in preview["paths"]]
        self.assertTrue(listed and all(path.is_dir() for path in listed))
        self.assertEqual(preview["bytes"], sum(controller.disk_usage([path])[0] for path in listed))
        self.assertEqual(preview["bytes"], sum(plan["bytes"] for plan in preview["tasks"]))
        self.assertGreater(preview["bytes"], 0)
        before = controller.disk_usage([self.store.root / "instances", self.store.root / "tasks"])[0]

        done = self.cli("task", "cleanup", "--all-finished", "--confirm")
        self.assertEqual((done["freed_bytes"], done["paths"]), (preview["bytes"], preview["paths"]))
        self.assertFalse(any(path.exists() for path in listed))
        after = controller.disk_usage([self.store.root / "instances", self.store.root / "tasks"])[0]
        self.assertEqual(before - after, preview["bytes"])
        # Unfinished tasks are not touched, and the records of the cleaned ones remain.
        self.assertIn("work", self.copies("pending"))
        self.assertIn("work", self.copies("approved"))
        self.assertTrue(any((self.store.task_dir("applied") / "reports").iterdir()))
        self.assertEqual(self.cli("task", "cleanup", "--all-finished")["tasks"], [])

    def test_bulk_cleanup_reports_tasks_it_must_skip(self):
        self.env["CLI_MANAGER_AUTO_CLEANUP"] = "0"
        up = self.approve(self.finish("upper", "edit change.txt upper"))
        self.finish("lower", "require change.txt upper\nedit untouched.txt lower", "--depends-on", "upper")
        self.cli("task", "apply", "upper", "--revision", up, "--apply")
        done = self.cli("task", "cleanup", "--all-finished", "--confirm")
        self.assertEqual((done["tasks"], done["freed_bytes"]), ([], 0))
        self.assertEqual([(row["task"], "lower" in row["reason"]) for row in done["skipped"]], [("upper", True)])
        self.assertIn("work", self.copies("upper"))

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/delegate.py"), *map(str, args)],
                              env=self.env, capture_output=True, text=True, timeout=25)

    def test_listing_reminds_when_stopped_tasks_hold_too_much(self):
        self.env["CLI_MANAGER_AUTO_CLEANUP"] = "0"
        self.finish("pending", "edit change.txt pending")
        self.finish("dropped", "edit untouched.txt dropped")
        self.cli("task", "cancel", "dropped")
        quiet = self.run_cli("task", "list")
        self.assertEqual((quiet.returncode, quiet.stderr), (0, ""))  # far below the default 10 GB

        self.env["CLI_MANAGER_RESIDUE_WARN_GB"] = "0.00001"
        (self.store.root / controller.RESIDUE_CACHE).unlink()
        loud = self.run_cli("task", "list")
        self.assertEqual([task["id"] for task in json.loads(loud.stdout)], ["pending", "dropped"])
        for expected in ("提示", "task cleanup --all-finished", "task cancel"):
            self.assertIn(expected, loud.stderr)
        found = controller.residue(self.store)
        self.assertEqual((found["finished_tasks"], found["unfinished_tasks"], found["complete"]), (1, 1, True))
        self.assertGreater(min(found["finished_bytes"], found["unfinished_bytes"]), 0)

        queue = self.run_cli("queue", "work")
        self.assertIn("提示", queue.stderr)
        self.env["CLI_MANAGER_RESIDUE_WARN_GB"] = "0"
        self.assertEqual(self.run_cli("task", "list").stderr, "")
        # Once the finished task is cleaned and the other cancelled with cleanup on, nothing is left.
        self.env.update(CLI_MANAGER_RESIDUE_WARN_GB="0.00001", CLI_MANAGER_AUTO_CLEANUP="1")
        self.cli("task", "cleanup", "--all-finished", "--confirm")
        self.cli("task", "cancel", "pending")
        self.assertEqual(self.run_cli("task", "list").stderr, "")

    def test_cleanup_never_fails_the_operation_that_triggered_it(self):
        self.finish("fragile", "edit change.txt fragile")
        with patch.object(controller, "remove_tree", side_effect=OSError("磁盘错误")):
            controller.stop_task(self.store, "fragile")
        self.assertEqual(self.store.get("tasks", "fragile")["state"], "cancelled")
        self.assertIn("auto_cleanup_skipped", self.events("fragile"))
        self.assertIn("work", self.copies("fragile"))
        self.finish("busy", "edit change.txt busy")
        with patch.object(controller, "reclaim", side_effect=sqlite3.OperationalError("database is locked")):
            controller.stop_task(self.store, "busy")
        self.assertEqual(self.store.get("tasks", "busy")["state"], "cancelled")
        self.assertIn("auto_cleanup_skipped", self.events("busy"))

    def test_cleanup_waits_for_a_held_lock_and_still_reaches_upstream(self):
        up = self.approve(self.finish("upper", "edit change.txt upper"))
        lower = self.finish("lower", "require change.txt upper\nedit untouched.txt lower", "--depends-on", "upper")
        self.cli("task", "apply", "upper", "--revision", up, "--apply")
        low = self.approve(lower)
        # The downstream task is locked by another command for longer than cleanup waits.
        with store_lock(self.store.root / "locks" / "task-lower"), patch.object(controller.time, "sleep"):
            holder = self.cli("task", "status", "lower")["state"]
            self.assertEqual(holder, "approved")
            with patch.dict(os.environ, {"CLI_MANAGER_STATE": str(self.store.root)}):
                controller.settle(self.store, "lower")
        self.assertIn("auto_cleanup_skipped", self.events("lower"))
        self.cli("task", "apply", "lower", "--revision", low, "--apply")
        self.assertEqual((self.copies("lower"), self.copies("upper")), ([], []))
        # Nothing left downstream: settling it again still visits the upstream task.
        (self.store.task_dir("upper") / "baseline.git").mkdir()
        controller.settle(self.store, "lower")
        self.assertEqual(self.copies("upper"), [])

    def test_lock_released_in_time_lets_cleanup_proceed(self):
        self.finish("brief", "edit change.txt brief")
        self.env["CLI_MANAGER_AUTO_CLEANUP"] = "0"
        self.cli("task", "cancel", "brief")
        self.assertIn("work", self.copies("brief"))
        held = store_lock(self.store.root / "locks" / "task-brief")
        held.__enter__()
        released = []

        def release(_seconds):
            if not released:
                released.append(held.__exit__(None, None, None))

        with patch.object(controller.time, "sleep", side_effect=release):
            controller.settle(self.store, "brief")
        self.assertEqual((len(released), self.copies("brief")), (1, []))

    def test_unfinished_walk_still_reminds(self):
        self.env["CLI_MANAGER_AUTO_CLEANUP"] = "0"
        self.finish("pending", "edit change.txt pending")
        partial = {"measured": time.time(), "finished_bytes": 0, "finished_tasks": 0,
                   "unfinished_bytes": 4096, "unfinished_tasks": 1, "complete": False}
        with patch.object(controller, "residue", return_value=partial):
            message = controller.residue_notice(self.store, "cli")
        self.assertIn("至少", message)
        with patch.object(controller, "residue", return_value={**partial, "complete": True}):
            self.assertIsNone(controller.residue_notice(self.store, "cli"))
        with self.assertRaises(DelegateError):
            controller.stop_task(self.store, "fragile")


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for case in (MeasureTest, CleanupTest):
        suite.addTests(loader.loadTestsFromTestCase(case))
    return suite


if __name__ == "__main__":
    unittest.main()
