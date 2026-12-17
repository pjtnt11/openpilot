"""Exercise the real on-device queue worker with a fake native updater."""
import base64
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from update_queue import shared_device
from update_queue.native_select import NativeSelection
from update_queue.protocol import Invalid, NATIVE_SELECT, REPO, payload


class NativeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.priv = self.root / "test.pem"
        self.pub = self.root / "test.pub"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", self.priv], check=True)
        subprocess.run(["openssl", "pkey", "-in", self.priv, "-pubout", "-out", self.pub], check=True)
        verify = shared_device.verify_queue_envelope
        self.enterContext(patch.object(shared_device, "verify_queue_envelope",
                                       side_effect=lambda *args: verify(*args, self.pub)))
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
        self.worker = shared_device.SharedDevice(self.transport, "deadbeef", "test", root=self.root,
            active="active", native=native, observed=lambda: self.current, stage=Mock())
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
        now = int(time.time())
        req = dict(kind=NATIVE_SELECT, id=str(uuid.uuid4()), device="deadbeef", branch=branch,
                   commit="", issued_at=now, expires_at=now+600)
        path = self.root / "payload"
        path.write_bytes(payload(req, "deadbeef", kind=NATIVE_SELECT))
        sig = subprocess.check_output(["openssl", "pkeyutl", "-sign", "-inkey", self.priv, "-rawin", "-in", path])
        return dict(request=req, signature=base64.b64encode(sig).decode())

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
