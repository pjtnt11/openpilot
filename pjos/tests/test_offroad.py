"""A delayed legacy stage must not hold the shared queue open forever."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from update_queue.device import offroad_observation


class OffroadTests(unittest.TestCase):
    def setUp(self):
        self.params = Mock()
        self.params.get_bool.return_value = True
        self.panda = SimpleNamespace(pandaType="cuatro", ignitionCan=False, ignitionLine=False)
        self.messages = {"deviceState": SimpleNamespace(started=False), "pandaStates": [self.panda]}
        self.sm = MagicMock()
        self.sm.__getitem__.side_effect = self.messages.__getitem__
        self.sm.updated = dict.fromkeys(self.messages, True)
        self.sm.valid = dict.fromkeys(self.messages, True)
        self.sm.logMonoTime = dict.fromkeys(self.messages, 5_000_000_000)
        self.sm.all_checks.side_effect = [False, True]

    def observe(self):
        with patch("update_queue.device.time.monotonic", side_effect=[5.0, 5.1, 5.6, 7.1]), \
             patch("update_queue.device.time.monotonic_ns", return_value=5_600_000_000):
            return offroad_observation(self.params, self.sm)

    def test_waits_for_valid_message_rates(self):
        self.assertTrue(self.observe())
        self.assertEqual(self.sm.update.call_count, 2)
        self.sm.all_checks.assert_called_with(["deviceState", "pandaStates"])

    def test_frequency_or_missing_stream_times_out(self):
        self.sm.all_checks.side_effect = [False, False]
        self.assertFalse(self.observe())
        self.sm.updated["deviceState"] = False
        self.sm.all_checks.side_effect = [True]
        self.assertFalse(self.observe())

    def test_fail_closed_during_warmup(self):
        for signal in ("ignitionCan", "ignitionLine"):
            with self.subTest(signal=signal), patch.object(self.panda, signal, True):
                self.assertFalse(self.observe())
        with patch.object(self.panda, "pandaType", "unknown"):
            self.assertFalse(self.observe())
        with patch.dict(self.messages, pandaStates=[]):
            self.assertFalse(self.observe())
        with patch.object(self.messages["deviceState"], "started", True):
            self.assertFalse(self.observe())
        with patch.dict(self.sm.valid, deviceState=False):
            self.assertFalse(self.observe())
        self.params.get_bool.return_value = False
        self.assertFalse(self.observe())
        self.sm.all_checks.assert_not_called()

    def test_ignition_during_warmup_prevents_staging(self):
        self.sm.update.side_effect = lambda timeout: setattr(self.panda, "ignitionLine", self.sm.update.call_count > 1)
        self.assertFalse(self.observe())
        self.assertEqual(self.sm.update.call_count, 2)

    def test_stale_or_future_message_fails_even_with_valid_rates(self):
        for timestamp in (3_599_999_999, 5_600_000_001):
            self.sm.all_checks.side_effect = [False, True]
            self.sm.logMonoTime["deviceState"] = timestamp
            self.assertFalse(self.observe())
