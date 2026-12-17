"""A stale interrupted trip cannot stop the collector from starting."""
import pathlib
import sys
import tempfile
import time
import unittest
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from collector.core import DurableState
from collector.run import Collector


class CollectorRecoveryTests(unittest.TestCase):
    def recover(self, age_seconds):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db = pathlib.Path(folder.name) / "collector.sqlite3"
        now = time.time() - age_seconds
        trip = dict(id=str(uuid.uuid4()), started_at=now-1, ended_at=now,
                    distance_m=0.0, observed_seconds=0.0, elapsed_seconds=1.0,
                    gaps=0, complete=False)
        state = DurableState(db)
        state.set("active_trip", trip)
        state.db.close()
        collector = Collector(str(db), None)
        self.addCleanup(collector.state.db.close)
        self.assertIsNone(collector.state.get("active_trip"))
        self.assertEqual(collector.state.get("interrupted"), 1)
        return collector.state, trip

    def test_expired_recovery_does_not_crash_or_delete_trip(self):
        state, trip = self.recover(63 * 86400)
        self.assertEqual(state.depth(), 0)
        self.assertEqual(state.get("expired_recovery_trip")["id"], trip["id"])

    def test_fresh_recovery_still_uploads(self):
        state, _ = self.recover(60)
        self.assertEqual(state.depth(), 1)
        self.assertIsNone(state.get("expired_recovery_trip"))
