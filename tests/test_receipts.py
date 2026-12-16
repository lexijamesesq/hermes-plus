import subprocess
from collections.abc import Callable
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

from linear.receipts import Activity, Evidence, Receipts


class HandoffTest(unittest.TestCase):
    def setUp(self) -> None:
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.directory = Path(home.name)
        self.key = Activity("workspace", "app", "conversation", "prompt")
        self.first = Receipts(self.directory)
        self.second = Receipts(self.directory)

    def test_redelivery_after_completion_does_not_schedule_another_turn(self) -> None:
        self.first.dispatch(self.key, lambda: Evidence.COMPLETED)
        restarted = Receipts(self.directory)
        restarted.dispatch(self.key, self.fail, reconcile=self.fail)
        self.assertEqual(restarted.unresolved(), set())

    def test_interrupted_handoff_waits_for_positive_evidence(self) -> None:
        self.first.dispatch(self.key, lambda: Evidence.UNKNOWN)
        restarted = Receipts(self.directory)
        restarted.dispatch(self.key, self.fail)
        restarted.dispatch(self.key, self.fail, reconcile=lambda: Evidence.UNKNOWN)
        self.assertEqual(restarted.unresolved(), {self.key})
        restarted.dispatch(self.key, self.fail, reconcile=lambda: Evidence.COMPLETED)
        self.assertEqual(self.first.unresolved(), set())

    def compete(self, reconcile: Callable[[], Evidence] | None = None) -> None:
        start = Barrier(2, timeout=5)
        inside, release = Event(), Event()
        calls = []

        def send() -> Evidence:
            calls.append("sent")
            inside.set()
            self.assertTrue(release.wait(5))
            return Evidence.COMPLETED

        def attempt(inbox: Receipts) -> None:
            start.wait()
            inbox.dispatch(self.key, send, reconcile=reconcile)

        with ThreadPoolExecutor(max_workers=2) as pool:
            workers = [
                pool.submit(attempt, inbox) for inbox in (self.first, self.second)
            ]
            try:
                self.assertTrue(inside.wait(5))
                self.assertEqual(self.second.unresolved(), set())
                self.second.dispatch(self.key, self.fail, reconcile=self.fail)
            finally:
                release.set()
            for worker in workers:
                worker.result()
        self.assertEqual(calls, ["sent"])
        self.assertEqual(self.first.unresolved(), set())

    def test_competing_pollers_admit_one_turn(self) -> None:
        self.compete()

    def test_proven_absent_dispatch_can_be_retried_by_only_one_worker(self) -> None:
        def fail_before_dispatch() -> Evidence:
            raise ConnectionError

        with self.assertRaises(ConnectionError):
            self.first.dispatch(self.key, fail_before_dispatch)
        self.assertEqual(self.second.unresolved(), {self.key})
        self.compete(reconcile=lambda: Evidence.NEVER_SENT)

    def test_independent_work_does_not_collide(self) -> None:
        effects = []

        def send() -> Evidence:
            effects.append(1)
            return Evidence.COMPLETED

        self.first.dispatch(self.key, send)
        for field in ("workspace", "app", "session", "activity"):
            self.first.dispatch(self.key._replace(**{field: "other"}), send)
        self.assertEqual(len(effects), 5)

    def test_crash_after_an_effect_keeps_the_handoff_in_doubt(self) -> None:
        effect = self.directory / "effect"
        worker = """
from linear.receipts import Activity, Receipts
import os, sys
from pathlib import Path

directory = Path(sys.argv[1])
def send():
    with (directory / "effect").open("a") as f:
        f.write("done")
        f.flush()
        os.fsync(f.fileno())
    os._exit(23)
Receipts(directory).dispatch(Activity(*sys.argv[2:]),send)
"""
        command = [sys.executable, "-c", worker, str(self.directory), *self.key]
        self.assertEqual(subprocess.run(command, timeout=10).returncode, 23)
        self.assertEqual(subprocess.run(command, timeout=10).returncode, 0)
        self.assertEqual(effect.read_text(), "done")
        self.assertEqual(Receipts(self.directory).unresolved(), {self.key})

    def test_missing_identity_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            self.first.dispatch(self.key._replace(app=" "), self.fail)
        self.assertEqual(self.first.unresolved(), set())
