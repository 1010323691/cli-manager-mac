"""The queue-wide limit is dynamic (available accounts x 2) and no session can fix or lower it."""
import fcntl
import json
import subprocess
import sys
import time
import unittest

import test_delegate as base
from test_delegate import ROOT, backend, controller

WAIT = "wait-for-cancel"


def schedulable(name, account, provider="claude", **extra):
    status = {"logged_in": True, "account": account, "schema": backend.PROBE_SCHEMA, "quota": {}}
    return {"id": name, "provider": provider, "generation": 0, "parallel": 2, "bound_account": account,
            "bound_scoped": True, "probed_at": time.time(), "status": status, **extra}


class QueueLimitTest(unittest.TestCase):
    setUp = base.CliTest.setUp
    kill_workers = base.CliTest.kill_workers
    git = base.CliTest.git
    cli = base.CliTest.cli
    register = base.CliTest.register

    def raw(self, *args):
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/delegate.py"), *map(str, args)],
                              env=self.env, capture_output=True, text=True, timeout=25)

    def submit(self, name, instances, prompt=WAIT):
        options = [item for instance in instances for item in ("--instance", instance)]
        return self.cli("task", "submit", "--id", name, "--project", self.project, *options, "--prompt", prompt)

    def start_worker(self, *args):
        worker = subprocess.Popen([sys.executable, "-B", str(ROOT / "scripts/delegate.py"), "queue", "work", *args],
                                  env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        # Cleanups run last-in first-out: stop the worker before its attempts are killed, so it
        # cannot start new ones into the state directory being removed.
        self.addCleanup(self.stop_worker, worker)
        return worker

    def stop_worker(self, worker):
        if worker.poll() is None:
            worker.kill()
        worker.communicate()

    def running(self):
        return [a for a in self.store.rows("attempts") if a["state"] in controller.ACTIVE]

    def wait_for(self, predicate, message):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.1)
        self.fail(message)

    # Default limit: available accounts x 2.

    def test_limit_counts_each_account_once(self):
        rows = [schedulable("a1", "acct-a"), schedulable("a2", "acct-a"), schedulable("a3", "acct-a"),
                schedulable("b1", "acct-b"), schedulable("c1", "acct-c", provider="codex")]
        for row in rows:
            self.store.put("instances", row)
        self.assertEqual(controller.available_accounts(self.store, time.time()), {"acct-a", "acct-b", "acct-c"})
        self.assertEqual(controller.global_limit(self.store), 6)

    def test_five_logged_in_accounts_give_ten(self):
        for index in range(5):
            self.store.put("instances", schedulable(f"i{index}", f"acct-{index}"))
        self.assertEqual(controller.global_limit(self.store), 10)

    def test_accounts_without_quota_or_login_are_not_counted(self):
        now = time.time()
        rows = {
            "ok": schedulable("ok", "acct-ok"),
            "blocked": schedulable("blocked", "acct-blocked"),
            "limited": schedulable("limited", "acct-limited"),
            "full": schedulable("full", "acct-full"),
            "logged_out": schedulable("logged_out", "acct-out"),
            "mismatch": schedulable("mismatch", "acct-mismatch"),
            "unbound": schedulable("unbound", None),
            "email_only": schedulable("email_only", "acct-legacy", provider="codex", bound_scoped=False),
            "busy": schedulable("busy", "acct-busy", auth_busy=True),
            "invalidated": schedulable("invalidated", "acct-invalid", probed_at=0),
        }
        rows["logged_out"]["status"]["logged_in"] = False
        rows["mismatch"]["status"]["account"] = "someone-else"
        for row in rows.values():
            self.store.put("instances", row)
        self.store.record_quota(rows["blocked"], {"explicitly_blocked": True, "checked_at": now})
        self.store.record_quota(rows["full"], {"observed_at": now, "checked_at": now,
                                               "windows": [{"used": 100, "resets_at": now + 3600}]})
        self.store.put("tasks", {"id": "t", "state": "waiting_quota"})
        self.store.put("attempts", {"id": "hit", "task": "t", "instance": "limited", "account": "acct-limited",
                                    "state": "waiting_quota", "generation": 0, "limited_until": now + 600})
        self.assertEqual(controller.available_accounts(self.store, now), {"acct-ok"})
        self.assertEqual(controller.global_limit(self.store, now), 2)
        # The limit follows quota: the explicit block goes stale after the probe TTL and the provider
        # limit lapses, so both accounts count again; the full window waits for its reset.
        self.assertEqual(controller.global_limit(self.store, now + 601), 6)
        self.assertEqual(controller.global_limit(self.store, now + 3601), 8)

    def test_blocked_sibling_does_not_hide_a_usable_instance_of_another_account(self):
        now = time.time()
        first, second = schedulable("first", "acct-a"), schedulable("second", "acct-b")
        for row in (first, second):
            self.store.put("instances", row)
        self.store.record_quota(first, {"explicitly_blocked": True, "checked_at": now})
        self.assertEqual(controller.available_accounts(self.store, now), {"acct-b"})

    def test_zero_accounts_dispatches_nothing_without_failing(self):
        self.assertEqual(controller.global_limit(self.store), 0)
        self.register("claude1", "claude", "gone@example.invalid")
        (self.store.instance_dir("claude1") / "cli" / "fixture-account").write_text("")
        self.submit("idle", ["claude1"], "edit change.txt never")
        self.cli("queue", "work", "--once")
        task = self.store.get("tasks", "idle")
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["blocked_by"], "eligible_instance")
        self.assertEqual(self.running(), [])
        self.assertEqual(self.cli("queue", "limit")["limit"], 0)
        # Logging back in makes the account available on the next round, with no restart.
        (self.store.instance_dir("claude1") / "cli" / "fixture-account").write_text("gone@example.invalid")
        instance = self.store.get("instances", "claude1")
        instance["probed_at"] = 0
        self.store.put("instances", instance)
        self.cli("queue", "work", "--once")
        self.assertEqual(self.store.get("tasks", "idle")["state"] in {"starting", "running", "review"}, True)

    def test_old_probe_is_not_counted(self):
        stale = schedulable("stale", "acct-stale", probed_at=time.time() - controller.LIMIT_PROBE_AGE - 60)
        self.store.put("instances", stale)
        self.store.put("instances", schedulable("fresh", "acct-fresh"))
        self.assertEqual(controller.available_accounts(self.store, time.time()), {"acct-fresh"})

    def test_attempts_on_unavailable_accounts_do_not_take_slots(self):
        now = time.time()
        for row in (schedulable("a", "acct-a"), schedulable("b", "acct-b")):
            self.store.put("instances", row)
        self.store.put("tasks", {"id": "t", "state": "running"})
        active = [{"id": "x", "task": "t", "instance": "a", "account": "acct-a", "state": "running",
                   "limited_until": now + 600},
                  {"id": "y", "task": "t", "instance": "a", "account": "acct-a", "state": "running"},
                  {"id": "z", "task": "t", "instance": "b", "account": "acct-b", "state": "running"}]
        for attempt in active:
            self.store.put("attempts", attempt)
        # acct-a just hit its limit: its two draining attempts leave acct-b its own two slots.
        self.assertEqual(controller.slot_usage(self.store, active, now), (2, 1))

    # The deprecated `queue work --parallel` cannot lower the limit.

    def test_queue_parallel_cannot_lower_the_limit(self):
        names = [f"claude{index}" for index in range(3)]
        for name in names:
            self.register(name, "claude", f"{name}@example.invalid")
        for index in range(3):
            self.submit(f"job{index}", names)
        result = self.raw("queue", "work", "--once", "--parallel", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("已停用", result.stderr)
        # Three accounts give six slots: all three tasks start despite `--parallel 1`.
        self.assertEqual(len(self.running()), 3)
        self.assertEqual({a["instance"] for a in self.running()}, set(names))
        self.assertEqual(self.cli("queue", "limit")["limit"], 6)

    def test_limit_still_caps_the_queue(self):
        self.register("claude1", "claude", "solo@example.invalid")
        for index in range(4):
            self.cli("task", "submit", "--id", f"job{index}", "--project", self.project, "--instance", "claude1",
                     "--prompt", WAIT, "--parallel", "4")
        self.raw("queue", "work", "--once", "--parallel", "9")  # cannot raise it either
        self.assertEqual(len(self.running()), 2)

    # Several sessions share one worker.

    def test_second_session_reuses_running_worker(self):
        self.register("claude1", "claude", "first@example.invalid")
        self.register("claude2", "claude", "second@example.invalid")
        self.submit("first", ["claude1"])
        worker = self.start_worker("--parallel", "1")
        self.wait_for(lambda: len(self.running()) == 1, "first task did not start")
        info = self.cli("queue", "limit")
        self.assertEqual(info["worker"], {"pid": worker.pid, "limit": "dynamic", "once": False})
        self.assertEqual(info["limit"], 2)  # claude2 has not been probed yet, so it does not count
        # Another session submits work and runs the queue command with its own `--parallel`.
        self.submit("second", ["claude2"])
        result = self.raw("queue", "work", "--parallel", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"queue": "already_running", "dynamic_limit": True})
        self.assertIn(str(worker.pid), result.stderr)
        # The first worker started with `--parallel 1`, yet it runs the second session's task too.
        self.wait_for(lambda: len(self.running()) == 2, "the running worker did not take the new task")
        self.assertEqual(self.cli("queue", "limit")["limit"], 4)
        self.cli("task", "cancel", "first")
        self.cli("task", "cancel", "second")
        worker.wait(timeout=20)
        self.assertFalse((self.store.root / "locks" / controller.QUEUE_WORKER_INFO).exists())

    def test_full_queue_still_probes_a_new_account(self):
        self.register("claude1", "claude", "first@example.invalid")
        for index in range(2):
            self.submit(f"first{index}", ["claude1"])
            self.cli("task", "submit", "--id", f"busy{index}", "--project", self.project, "--instance", "claude1",
                     "--prompt", WAIT, "--parallel", "2")
        self.start_worker()
        self.wait_for(lambda: len(self.running()) == 2, "the first account did not fill its two slots")
        # Another session registers a second account while every slot is taken.
        self.register("claude2", "claude", "second@example.invalid")
        self.submit("second", ["claude2"])
        self.wait_for(lambda: any(a["instance"] == "claude2" for a in self.running()),
                      "the new account was never probed while the queue was full")
        self.assertEqual(len(self.running()), 3)

    def test_once_holder_is_waited_for(self):
        self.register("claude1", "claude", "first@example.invalid")
        self.submit("first", ["claude1"])
        path = self.store.root / "locks" / "queue-worker"
        info = self.store.root / "locks" / controller.QUEUE_WORKER_INFO
        path.parent.mkdir(mode=0o700, exist_ok=True)
        holder = subprocess.Popen(["/bin/sleep", "3"])
        self.children.append(holder)
        from cli_manager.store import identity, write_json
        write_json(info, {"pid": holder.pid, "identity": identity(holder.pid), "limit": "dynamic", "once": True})
        handle = path.open("a")
        fcntl.flock(handle, fcntl.LOCK_EX)
        runner = subprocess.Popen([sys.executable, "-B", str(ROOT / "scripts/delegate.py"), "queue", "work",
                                   "--once"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.children.append(runner)
        time.sleep(1)
        self.assertIsNone(runner.poll())  # waiting for the single round instead of trusting it
        self.assertEqual(self.running(), [])
        handle.close()
        out, err = runner.communicate(timeout=20)
        self.assertEqual(runner.returncode, 0, err)
        self.assertNotIn("already_running", out)
        self.assertEqual(len(self.running()), 1)

    def test_legacy_worker_is_reported_not_replaced(self):
        path = self.store.root / "locks" / "queue-worker"
        path.parent.mkdir(mode=0o700, exist_ok=True)
        with path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)  # a worker from before the dynamic limit: no info file
            result = self.raw("queue", "work", "--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"queue": "already_running", "dynamic_limit": False})
        self.assertIn("旧版", result.stderr)


if __name__ == "__main__":
    unittest.main()
