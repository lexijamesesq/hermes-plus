import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from pathlib import Path

from linear.receipts import Activity, Receipts


class HandoffTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.directory = Path(home.name)
        self.key = Activity("workspace", "app", "conversation", "prompt")

    def test_redelivery_after_completion_does_not_schedule_another_turn(self):
        inbox = Receipts(self.directory)
        self.assertTrue(inbox.claim(self.key))
        inbox.settle(self.key)
        restarted = Receipts(self.directory)
        self.assertFalse(restarted.claim(self.key))
        self.assertEqual(restarted.unresolved(), set())

    def test_interrupted_handoff_remains_visible_without_automatic_replay(self):
        self.assertTrue(Receipts(self.directory).claim(self.key))
        restarted = Receipts(self.directory)
        self.assertEqual(restarted.unresolved(), {self.key})
        self.assertFalse(restarted.claim(self.key))
        restarted.settle(self.key)
        self.assertEqual(Receipts(self.directory).unresolved(), set())

    def test_competing_pollers_admit_one_turn(self):
        first = Receipts(self.directory)
        second = Receipts(self.directory)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(lambda inbox: inbox.claim(self.key), [first, second])
            )
        self.assertEqual(sum(results), 1)

    def test_independent_work_does_not_collide(self):
        inbox = Receipts(self.directory)
        self.assertTrue(inbox.claim(self.key))
        for field in ("workspace", "app", "session", "activity"):
            self.assertTrue(inbox.claim(self.key._replace(**{field: "other"})))

    def test_crash_after_an_effect_keeps_the_handoff_in_doubt(self):
        import subprocess
        import sys

        effect = self.directory / "effect"
        worker = """
from linear.receipts import Activity, Receipts
import os, sys
from pathlib import Path

directory = Path(sys.argv[1])
if Receipts(directory).claim(Activity(*sys.argv[2:])):
    with (directory / "effect").open("a") as f:
        f.write("done")
        f.flush()
        os.fsync(f.fileno())
    os._exit(23)
"""
        command = [sys.executable, "-c", worker, str(self.directory), *self.key]
        self.assertEqual(subprocess.run(command).returncode, 23)
        self.assertEqual(subprocess.run(command).returncode, 0)
        self.assertEqual(effect.read_text(), "done")
        self.assertEqual(Receipts(self.directory).unresolved(), {self.key})

    def test_missing_identity_and_unclaimed_completion_fail_closed(self):
        inbox = Receipts(self.directory)
        with self.assertRaises(ValueError):
            inbox.claim(self.key._replace(app=" "))
        with self.assertRaises(KeyError):
            inbox.settle(self.key)
        self.assertEqual(inbox.unresolved(), set())
