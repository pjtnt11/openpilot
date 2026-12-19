"""The ignition window and manager handoff never touch real vehicle services."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from update_queue import activation, shared_device
from update_queue.device import Gate
from update_queue.native_select import NativeSelection
from update_queue.protocol import LEGACY_STAGE, NATIVE_SELECT, REPO, Invalid
from update_queue.shared import make_proof, verify_shared


def panda(**kwargs):
    fields = {"pandaType": "cuatro", "harnessStatus": "normal", "ignitionLine": False,
              "ignitionCan": False, "controlsAllowed": False, "safetyModel": "noOutput", "powerSaveEnabled": True,
              "voltage": 12500, "faultStatus": "none", "heartbeatLost": False}
    return SimpleNamespace(**(fields | kwargs))


def usb_panda(**kwargs):
    return panda(**({"harnessStatus": "notConnected", "voltage": 5150} | kwargs))


def event(service, stamp, *, valid=True, started=False, pandas=None):
    return SimpleNamespace(which=lambda: service, logMonoTime=stamp, valid=valid,
                           deviceState=SimpleNamespace(started=started), pandaStates=[panda()] if pandas is None else pandas)


class ParkedTests(unittest.TestCase):
    def test_both_streams_must_cover_a_full_minute(self):
        window = activation.ParkedWindow()
        start = window.start
        for i in range(601):
            tick = start + i * 100_000_000
            self.assertTrue(window.observe("pandaStates", [event("pandaStates", tick)], tick))
            self.assertFalse(window.complete())
            if i % 5 == 0:
                self.assertTrue(window.observe("deviceState", [event("deviceState", tick)], tick))
        self.assertTrue(window.complete())
        self.assertFalse(activation.ParkedWindow().complete())

    def test_even_one_unsafe_sample_in_a_batch_cancels(self):
        for bad in ([], [panda(pandaType="unknown")], [panda(harnessStatus="notConnected")],
                    [panda(ignitionLine=True)], [panda(), panda(ignitionCan=True)], [panda(controlsAllowed=True)]):
            window = activation.ParkedWindow()
            now = window.start
            messages = [event("pandaStates", now, pandas=bad), event("pandaStates", now+1)]
            with self.subTest(pandas=bad):
                self.assertFalse(window.observe("pandaStates", messages, now+1))
        window = activation.ParkedWindow()
        now = window.start
        self.assertFalse(window.observe("deviceState", [event("deviceState", now, started=True)], now))
        self.assertEqual(activation.parked_mode([panda(harnessStatus="flipped")]), "car")

    def test_usb_requires_an_enumerated_host_and_valid_power_rails(self):
        with tempfile.TemporaryDirectory() as tmp:
            sysfs = Path(tmp)
            readings = {"power_supply/usb/online": ("1", "0"), "power_supply/dc/online": ("0", "1"),
                        "udc/usb-controller/state": ("configured", "attached")}
            for name, (good, _) in readings.items():
                path = sysfs / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(good)
            self.assertTrue(activation.usb_host_connected(sysfs))
            for name, (good, bad) in readings.items():
                path = sysfs / name
                for value in (bad, "", "unknown", None):
                    with self.subTest(name=name, value=value):
                        if value is None:
                            path.unlink()
                        else:
                            path.write_text(value)
                        self.assertFalse(activation.usb_host_connected(sysfs))
                path.write_text(good)
            voltage = sysfs / "power_supply/usb/voltage_now"
            self.assertFalse(activation.usb_voltage_ok(voltage))
            for value in ("unknown", "0", "9000000", "12000000", "5100000"):
                voltage.write_text(value)
                self.assertEqual(activation.usb_voltage_ok(voltage), value == "5100000")

    def test_only_the_usb_worker_reads_the_slow_voltage_sensor(self):
        monitor = activation.ParkedMonitor.__new__(activation.ParkedMonitor)
        monitor.window = Mock(mode="car")
        monitor.window.complete.return_value = True
        with patch.object(activation, "usb_voltage_ok", return_value=False) as voltage:
            self.assertTrue(monitor.wait_parked(lambda: True))
            voltage.assert_not_called()
            monitor.window.mode = "usb"
            self.assertFalse(monitor.wait_parked(lambda: True))
            voltage.return_value = True
            self.assertTrue(monitor.wait_parked(lambda: True))

    def test_usb_bench_rejects_missing_host_ignition_faults_and_mode_changes(self):
        with patch.object(activation, "usb_host_connected", return_value=False) as host:
            self.assertIsNone(activation.parked_mode([usb_panda()]))
            host.return_value = True
            self.assertEqual(activation.parked_mode([usb_panda()]), "usb")
            for bad in ({"voltage": 12000}, {"voltage": 0}, {"pandaType": "unknown"}, {"safetyModel": "toyota"},
                        {"heartbeatLost": True}, {"faultStatus": "faultPerm"}, {"powerSaveEnabled": False},
                        {"ignitionLine": True}, {"ignitionCan": True}, {"controlsAllowed": True}):
                with self.subTest(bad=bad):
                    self.assertIsNone(activation.parked_mode([usb_panda(**bad)]))
            self.assertIsNone(activation.parked_mode([usb_panda(), panda()]))
            for first, second in ((usb_panda(), panda()), (panda(), usb_panda())):
                window = activation.ParkedWindow()
                start = window.start
                samples = [event("pandaStates", start, pandas=[first]), event("pandaStates", start+1, pandas=[second])]
                self.assertFalse(window.observe("pandaStates", samples, start+1))

    def test_invalid_stale_future_missing_and_replayed_samples(self):
        for service, limit in activation.MAX_GAP_NS.items():
            window = activation.ParkedWindow()
            now = window.start
            with self.subTest(service=service):
                self.assertFalse(window.observe(service, [], now+limit+1))
                self.assertFalse(window.observe(service, [event(service, now, valid=False)], now))
                self.assertFalse(window.observe(service, [event(service, now+1)], now))
                self.assertTrue(window.observe(service, [event(service, now)], now))
                self.assertFalse(window.observe(service, [event(service, now)], now))
                self.assertFalse(window.observe(service, [event(service, now-1)], now))
                self.assertFalse(window.observe(service, [], now+limit+1))
                self.assertFalse(window.observe(service, [event(service, now+limit+1)], now+limit+1))


class HandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pending = self.root / activation.PENDING
        self.now = time.time_ns() // 1_000_000_000
        self.req = {"id": str(uuid.uuid4()), "device": "deadbeef", "kind": NATIVE_SELECT, "branch": "",
                    "commit": "", "issued_at": self.now, "expires_at": self.now+3600}
        self.envelope = {"request": self.req, "proof": make_proof(self.req, "test")}
        self.gate = Gate(self.root, "deadbeef", lambda: True,
                         verifier=lambda e: verify_shared(e, "test", "deadbeef", self.now))
        self.gate.accept(self.envelope)
        self.gate.state(self.envelope, "selected")
        self.gate.state(self.envelope, "staged")
        self.values = {"HardwareSerial": "deadbeef", "GitBranch": "release", "GitCommit": "a"*40,
                       "IsOffroad": True, "UpdateAvailable": True,
                       "UpdaterTargetBranch": "release", "UpdaterState": "idle"}
        self.params = Mock(get=self.values.get, get_bool=lambda k: self.values.get(k, False))
        self.active = self.root / "active"
        self.active.mkdir()
        (self.active / ".git").mkdir()
        (self.active / ".overlay_init").touch()
        final = self.root / "finalized"
        final.mkdir()
        self.marker = final / ".overlay_consistent"
        self.marker.touch()
        self.enabled = True
        self.native = NativeSelection(self.active, lambda: self.enabled, params=self.params, finalized=final)
        self.target = {"branch": "release", "commit": "b"*40}
        self.running = ("release", "a"*40)
        self.sm = MagicMock()
        self.sm.all_checks.return_value = True
        self.messages = {"deviceState": SimpleNamespace(started=False), "pandaStates": [panda()]}
        self.sm.__getitem__.side_effect = self.messages.__getitem__
        self.stamp = 100_000_000_000
        self.sm.logMonoTime = dict.fromkeys(self.messages, self.stamp)
        self.enterContext(patch.object(activation, "boot_id", return_value="boot"))
        self.clock = self.enterContext(patch.object(activation.time, "monotonic_ns", return_value=self.stamp))
        self.offer = {"request": self.req, "target": self.target, "running": self.running, "mode": "car",
                      "marker": self.native.stage_marker(), "boot": "boot", "issued_ns": self.stamp}

    def write_offer(self, **changes):
        self.pending.write_text(json.dumps(self.offer | changes))
        self.pending.chmod(0o600)

    def accept(self):
        return activation.accept_restart(self.params, self.sm, root=self.root, native=self.native)

    def test_worker_offer_is_ephemeral_and_only_one_acceptance_survives_renewal(self):
        decisions = []

        def sample(*, wait):
            if wait:
                decisions.extend([self.accept(), self.accept()])
                return False
            return True

        monitor = Mock(sample=sample)
        monitor.window.mode = "car"
        activation.offer_restart(self.root, self.req, self.target, self.running, self.native.stage_marker(), monitor, lambda: True)
        self.assertEqual(decisions, [True, False])
        self.assertFalse(self.pending.exists())
        self.now += 60
        renewed = self.req | {"issued_at": self.now, "expires_at": self.now+3600}
        self.assertEqual(self.gate.accept({"request": renewed, "proof": make_proof(renewed, "test")}), "staged")
        self.assertFalse(Gate.restart_available(self.root, renewed))
        self.assertEqual(self.gate.active()[1], "staged")

    def test_manager_must_confirm_same_usb_mode_at_acceptance(self):
        with patch.object(activation, "usb_host_connected", return_value=True) as host:
            self.write_offer(mode="usb")
            self.assertFalse(self.accept())  # Vehicle is connected now.
            self.messages["pandaStates"] = [usb_panda()]
            self.write_offer(mode="car")
            self.assertFalse(self.accept())
            self.write_offer(mode="usb")
            host.return_value = False
            self.assertFalse(self.accept())
            host.return_value = True
            self.assertTrue(self.accept())
            self.assertFalse(self.accept())

    def test_current_branch_lease_through_usb_restart_and_running_receipt(self):
        # Use the real worker, job database, parked timer and manager handoff.
        # Only the updater, message publishers, USB hardware and clock are simulated.
        root = self.root / "delivery"
        self.values["UpdateAvailable"] = False
        self.native.check = Mock(return_value=True)
        self.native.git = lambda path, command, *args: {
            "remote": REPO, "ls-remote": self.target["commit"] + "\trefs/heads/release",
            "branch": "release", "rev-parse": self.target["commit"],
        }[command]
        transport = Mock()
        transport.post.return_value = {"id": self.req["id"], "status": "staged", "restart_reserved": True}
        worker = shared_device.SharedDevice(transport, "deadbeef", "test", root=root, native=self.native,
                                            observed=lambda: self.running, clock=lambda: self.now)

        def deliver():
            worker.receive(self.envelope)
            self.assertTrue(worker.in_progress.acquire(timeout=5))
            worker.in_progress.release()
            return transport.post.call_args.args[1]["status"]

        self.assertEqual(deliver(), "checking")
        self.native.check.assert_called_once()
        self.values["UpdateAvailable"] = True
        self.messages["pandaStates"] = [usb_panda()]
        accepted_at = []
        start = self.stamp

        def drain(service, *, wait_for_one):
            if service == "deviceState":
                self.clock.return_value += 100_000_000
                if (self.clock.return_value - start) % 500_000_000:
                    return []
            now = self.clock.return_value
            self.sm.logMonoTime[service] = now
            if service == "pandaStates" and self.sm.logMonoTime["deviceState"] == now and (root / activation.PENDING).exists():
                if activation.accept_restart(self.params, self.sm, root=root, native=self.native):
                    accepted_at.append(now - start)
                    self.values["DoReboot"] = True
            return [event(service, now, pandas=self.messages["pandaStates"])]

        monitor = activation.ParkedMonitor.__new__(activation.ParkedMonitor)
        monitor.window = activation.ParkedWindow()
        monitor.sockets = {s: s for s in activation.MAX_GAP_NS}
        monitor.drain = drain
        with patch.object(shared_device, "ParkedMonitor", return_value=monitor) as subscribe, \
             patch.object(activation, "usb_host_connected", return_value=True), \
             patch.object(activation, "usb_voltage_ok", return_value=True):
            self.assertEqual(deliver(), "staged")
            self.assertEqual(len(accepted_at), 1)
            self.assertGreaterEqual(accepted_at[0], activation.PARKED_NS)
            self.assertFalse((root / activation.PENDING).exists())
            self.values["DoReboot"] = False
            self.assertEqual(deliver(), "staged")  # Re-delivery before a successful boot.
            self.running = ("release", self.target["commit"])
            self.assertEqual(deliver(), "running")
            subscribe.assert_called_once()
        self.assertEqual([call.args[1]["status"] for call in transport.post.call_args_list],
                         ["selected", "checking", "staged", "staged", "staged", "running"])
        self.assertEqual([call.args[1] for call in transport.post.call_args_list if "reserve_restart" in call.args[1]],
                         [{"status": "staged", "commit": "", "reserve_restart": True}])

    def test_ignition_bad_stream_or_device_started_at_manager_vetoes(self):
        self.write_offer()
        self.sm.all_checks.return_value = False
        self.assertFalse(self.accept())
        self.sm.all_checks.return_value = True
        for change in ({"deviceState": SimpleNamespace(started=True)}, {"pandaStates": []},
                       {"pandaStates": [panda(ignitionLine=True)]}, {"pandaStates": [panda(ignitionCan=True)]},
                       {"pandaStates": [panda(harnessStatus="notConnected")]}):
            with patch.dict(self.messages, change):
                self.assertFalse(self.accept())
        self.assertTrue(self.accept())

    def test_no_latched_reboot_on_manager_stall_restart_or_collector_exit(self):
        self.assertFalse(self.accept())
        self.write_offer(boot="other")
        self.assertFalse(self.accept())
        self.write_offer()
        for service, limit in activation.MAX_GAP_NS.items():
            for stamp in (self.stamp-1, self.stamp+1):
                with patch.dict(self.sm.logMonoTime, {service: stamp}):
                    self.assertFalse(self.accept())
            self.clock.return_value = self.stamp + limit + 1
            self.assertFalse(self.accept())
        self.clock.return_value = self.stamp+activation.OFFER_NS
        self.sm.logMonoTime = dict.fromkeys(self.messages, self.clock.return_value)
        self.assertFalse(self.accept())
        self.assertTrue(Gate.restart_available(self.root, self.req))

    def test_exclusive_claim_is_abandoned_if_collector_withdraws(self):
        self.write_offer()
        with patch.object(Gate, "restart_available", side_effect=lambda *a, **kw: self.pending.unlink() or True):
            self.assertFalse(self.accept())

    def test_changed_selection_disabled_update_or_power_operation_vetoes(self):
        self.write_offer()
        for key, value in (("IsOffroad", False), ("IsEngaged", True), ("DisableUpdates", True), ("DoReboot", True),
                           ("DoShutdown", True), ("DoUninstall", True), ("UpdateAvailable", False),
                           ("UpdaterState", "checking..."), ("UpdaterTargetBranch", "other"),
                           ("GitCommit", "c"*40), ("GitBranch", "other")):
            with self.subTest(key=key), patch.dict(self.values, {key: value}):
                self.assertFalse(self.accept())
        self.enabled = False
        self.assertFalse(self.accept())
        self.enabled = True
        (self.root / "old_openpilot").mkdir()
        self.assertFalse(self.accept())
        (self.root / "old_openpilot").rmdir()
        self.marker.rename(self.root / "previous")
        self.marker.touch()
        self.assertFalse(self.accept())
        self.write_offer(marker=self.native.stage_marker())
        (self.active / ".overlay_init").unlink()
        self.assertFalse(self.accept())
        self.assertTrue(Gate.restart_available(self.root, self.req))

    def test_missing_authorization_wrong_target_expiry_and_private_file_permissions(self):
        self.write_offer(request=self.req | {"id": str(uuid.uuid4())})
        self.assertFalse(self.accept())
        self.write_offer(target={"branch": "other", "commit": "b"*40})
        self.assertFalse(self.accept())
        self.write_offer(target={"branch": "release", "commit": "a"*40})
        self.assertFalse(self.accept())
        self.write_offer(request=self.req | {"issued_at": self.now-60, "expires_at": self.now-1})
        with self.assertRaises(Invalid):
            self.accept()
        self.assertFalse(Gate.restart_available(self.root, self.req | {"kind": LEGACY_STAGE}))
        self.write_offer()
        with patch.dict(self.values, HardwareSerial="beefdead"), self.assertRaises(Invalid):
            self.accept()
        self.pending.chmod(0o644)
        self.assertFalse(self.accept())
        self.pending.chmod(0o600)
        self.gate.state(self.envelope, "rejected")
        self.assertFalse(self.accept())

    def test_launcher_guard_for_local_edits(self):
        self.assertTrue(self.native.overlay_clean())
        changed = self.active / ".git" / "index"
        changed.touch()
        stamp = (self.active / ".overlay_init").stat().st_mtime_ns + 1_000_000_000
        os.utime(changed, ns=(stamp, stamp))
        self.assertFalse(self.native.overlay_clean())
