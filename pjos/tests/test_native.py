"""Exercise the real on-device queue worker with a fake native updater."""
import pathlib
import sys
import tempfile
import time
import unittest
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from update_queue import shared_device
from update_queue.native_select import NativeSelection
from update_queue.protocol import Invalid, MAX_TTL, NATIVE_SELECT, REPO
from update_queue.shared import make_proof


class NativeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.sha = "b" * 40
        self.current = ("release", "a" * 40)
        self.values = dict(UpdaterState="idle", IsOffroad=True, UpdaterTargetBranch="release")
        self.params = Mock()
        self.params.get.side_effect = self.values.get
        self.params.get_bool.side_effect = lambda key: self.values.get(key, False)
        self.params.put.side_effect = lambda key, val, block: self.values.update({key: val})
        self.wake = Mock(return_value=True)
        self.enabled = True
        self.final = self.root / "finalized"
        self.final.mkdir()
        native = NativeSelection("active", lambda: self.enabled, params=self.params, check=self.wake,
                                 git_read=self.git, finalized=self.final)
        self.transport = Mock()
        self.now = int(time.time())
        self.worker = shared_device.SharedDevice(self.transport, "deadbeef", "test", root=self.root,
            active="active", native=native, observed=lambda: self.current, stage=Mock(), clock=lambda: self.now)
        self.envelope = self.request("")

    def git(self, path, *args):
        if args[0] == "remote":
            return REPO
        if args[0] == "ls-remote":
            return self.sha + "\t" + args[-1]
        if path == self.final:
            return self.sha if args[0] == "rev-parse" else self.values["UpdaterTargetBranch"]
        raise AssertionError(args)

    def request(self, branch):
        now = self.now
        req = dict(kind=NATIVE_SELECT, id=str(uuid.uuid4()), device="deadbeef", branch=branch,
                   commit="", issued_at=now, expires_at=now+MAX_TTL)
        return dict(request=req, proof=make_proof(req, "test"))

    def renewed(self, envelope, **changes):
        req = dict(envelope["request"], issued_at=self.now, expires_at=self.now + MAX_TTL, **changes)
        return dict(request=req, proof=make_proof(req, "test"))

    def test_renewal_preserves_progress_and_only_fresh_proofs_work(self):
        self.values["IsOffroad"] = False
        self.assertEqual(self.tick(), "waiting_offroad")
        old = self.envelope
        self.now += 366 * 86400
        self.assertIsNone(self.worker.gate.active())
        with self.assertRaises(Invalid):
            self.worker.gate.accept(old)
        self.envelope = self.renewed(old)
        self.values["IsOffroad"] = True
        self.assertEqual(self.tick(), "checking")
        self.now += 86400
        self.envelope = self.renewed(self.envelope)
        self.assertEqual(self.tick(), "checking")
        self.values["UpdateAvailable"] = True
        (self.final / ".overlay_consistent").touch()
        self.assertEqual(self.tick(), "staged")
        self.now += 90 * 86400
        self.envelope = self.renewed(self.envelope)
        self.current = ("release", self.sha)
        self.assertEqual(self.tick(), "running")
        self.current = ("other", "c"*40)
        self.now += 86400
        self.envelope = self.renewed(self.envelope)
        self.assertEqual(self.tick(), "running")  # Lost acknowledgement. Never reapply.
        self.assertIsNone(self.worker.gate.active())
        self.wake.assert_called_once()
        self.params.put.assert_not_called()

    def test_renewal_cannot_retarget_replay_or_reset_attempts(self):
        gate = self.worker.gate
        first = self.envelope
        self.assertEqual(gate.accept(first), "queued")
        self.assertTrue(gate.attempt(first))
        self.now += MAX_TTL // 2
        for wrong in (self.renewed(first, branch="other"), dict(self.renewed(first), proof="a"*64)):
            with self.assertRaises(Invalid):
                gate.accept(wrong)
        second = self.renewed(first)
        self.assertEqual(gate.accept(second), "queued")
        with self.assertRaises(Invalid):
            gate.accept(first)  # Its MAC and time window still pass.
        self.assertEqual(gate.active(), (second, "queued"))
        self.assertTrue(gate.attempt(second))
        self.assertTrue(gate.attempt(second))
        self.assertFalse(gate.attempt(second))
        self.now += 1
        other = self.request("release")
        with self.assertRaises(Invalid):
            gate.accept(other)
        gate.state(second, "rejected")
        self.assertEqual(gate.accept(other), "queued")
        self.now += 1
        with self.assertRaises(Invalid):
            gate.accept(self.renewed(first))
        self.assertEqual(gate.active(), (other, "queued"))

    def test_concurrent_poll_does_not_replace_working_lease(self):
        self.worker.gate.accept(self.envelope)
        self.now += 30
        with self.worker.in_progress:
            self.worker.receive(self.renewed(self.envelope))
        self.assertEqual(self.worker.gate.active(), (self.envelope, "queued"))

    def test_untrusted_credential_denied(self):
        self.envelope["proof"] = make_proof(self.envelope["request"], "different")
        with self.assertRaises(Invalid):
            self.tick()
        self.wake.assert_not_called()

    def tick(self):
        state = self.worker.gate.accept(self.envelope)
        self.assertTrue(self.worker.in_progress.acquire(False))
        self.worker._work(self.envelope, state)
        self.worker.stage.assert_not_called()
        if not self.transport.post.called: return None
        return self.transport.post.call_args.args[1]["status"]

    def test_current_branch_and_real_stage_observations(self):
        self.values["IsOffroad"] = False
        self.assertEqual(self.tick(), "waiting_offroad")
        self.wake.assert_not_called()
        self.values["IsOffroad"] = True
        self.assertEqual(self.tick(), "checking")
        self.params.put.assert_not_called()
        self.values["UpdateAvailable"] = True
        self.assertEqual(self.tick(), "checking")
        (self.final / ".overlay_consistent").touch()
        self.assertEqual(self.tick(), "staged")
        self.current = ("release", self.sha)
        self.assertEqual(self.tick(), "running")
        self.wake.assert_called_once()

    def test_switch_only_when_enabled_and_idle(self):
        self.envelope = self.request("other")
        self.enabled = False
        self.assertEqual(self.tick(), "waiting_offroad")
        self.enabled = True
        self.values["UpdateAvailable"] = True
        self.tick()
        self.params.put.assert_not_called()
        self.values["UpdateAvailable"] = False
        self.assertEqual(self.tick(), "checking")
        self.params.put.assert_called_once_with("UpdaterTargetBranch", "other", block=True)

    def test_no_retarget_or_wake_when_pending_elsewhere(self):
        self.values["UpdaterTargetBranch"] = "other"
        self.assertIsNone(self.tick())
        self.params.put.assert_not_called()
        self.wake.assert_not_called()

    def test_signed_action_cannot_change_intent(self):
        self.envelope["request"]["branch"] = "other"
        with self.assertRaises(Invalid):
            self.tick()
        self.params.put.assert_not_called()
        self.wake.assert_not_called()

    def test_wake_only_for_one_matching_process_with_handler(self):
        import signal
        from update_queue import native_select
        proc = self.root / "321"
        proc.mkdir()
        (proc / "comm").write_bytes(native_select.UPDATED[:15])
        (proc / "cmdline").write_bytes(native_select.UPDATED + b"\0")
        (proc / "stat").write_text("321 (updated) S " + "0 " * 18 + "345")
        status = proc / "status"
        status.write_text("SigCgt: 0000")
        with patch.object(pathlib.Path, "glob", return_value=[proc]), patch.object(native_select.os, "kill") as kill:
            self.assertFalse(native_select.check_native())
            kill.assert_not_called()
            status.write_text("SigCgt: %x" % (1 << (signal.SIGUSR2 - 1)))
            self.assertTrue(native_select.check_native())
            kill.assert_called_once_with(321, signal.SIGUSR2)
