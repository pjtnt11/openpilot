"""Parked activation of a verified native PJ-OS update."""
import json
import os
from pathlib import Path
import stat
import tempfile
import time

from .device import Gate
from .native_select import NativeSelection, _value
from .protocol import NATIVE_SELECT, STATE, commit, payload

PARKED_NS = 60_000_000_000
OFFER_NS = 1_500_000_000
PENDING = "restart-pending"
# deviceState is published at 2 Hz and pandaStates at 10 Hz. A stopped
# publisher, a time jump or a disconnect must never count as parked time.
MAX_GAP_NS = {"deviceState": 1_000_000_000, "pandaStates": 300_000_000}


def usb_host_connected(sysfs=Path("/sys/class")):
    """Require USB power with a configured data host and no DC input."""
    supply = sysfs / "power_supply"
    try:
        return ((supply / "usb/online").read_text().strip() == "1"
                and (supply / "dc/online").read_text().strip() == "0"
                and any(state.read_text().strip() == "configured" for state in (sysfs / "udc").glob("*/state")))
    except OSError:
        return False


def usb_voltage_ok(path=Path("/sys/class/power_supply/usb/voltage_now")):
    # Reading the AGNOS charge controller can block for 120 ms. Cross-check
    # the Panda's continuous readings once in the worker, never in manager.
    try:
        return 4_500_000 <= int(path.read_text()) <= 5_500_000
    except (OSError, ValueError):
        return False


def parked_mode(pandas):
    if not len(pandas) or any(str(p.pandaType) == "unknown" or p.ignitionLine or p.ignitionCan
                              or p.controlsAllowed for p in pandas):
        return None
    if all(str(p.harnessStatus) in ("normal", "flipped") for p in pandas):
        return "car"
    # A disconnected harness alone is never evidence of a parked car. On
    # a USB bench, require the Panda to see 5 V and have its outputs disabled.
    p = pandas[0]
    if (len(pandas) == 1 and str(p.pandaType) == "cuatro" and str(p.harnessStatus) == "notConnected"
            and 4500 <= p.voltage <= 5500 and str(p.safetyModel) == "noOutput" and p.powerSaveEnabled
            and str(p.faultStatus) == "none" and not p.heartbeatLost and usb_host_connected()):
        return "usb"
    return None


class ParkedWindow:
    """One continuous interval of positive observations, never a saved timer."""

    def __init__(self):
        self.start = time.monotonic_ns()
        self.last = {}
        self.mode = None

    def observe(self, service, messages, now):
        limit = MAX_GAP_NS[service]
        for msg in messages:
            stamp = msg.logMonoTime
            if not msg.valid or msg.which() != service or stamp > now:
                return False
            if service in self.last and not 0 < stamp - self.last[service] <= limit:
                return False
            if service == "pandaStates":
                mode = parked_mode(msg.pandaStates)
                if mode is None or (self.mode is not None and self.mode != mode):
                    return False
                self.mode = mode
            elif msg.deviceState.started:
                return False
            if service not in self.last:
                self.start = max(self.start, stamp)
            self.last[service] = stamp
        return now - self.last.get(service, self.start) <= limit

    def complete(self):
        return all(self.last.get(service, 0) - self.start >= PARKED_NS for service in MAX_GAP_NS)


class ParkedMonitor:
    """Only the parked worker subscribes, and only while it has a verified stage."""

    def __init__(self):
        from openpilot.cereal import messaging
        # SubMaster conflates messages. Keep even a brief ignition pulse that
        # arrives while we're rechecking the checkout and the signed request.
        self.sockets = {s: messaging.sub_sock(s, conflate=False, timeout=200) for s in MAX_GAP_NS}
        self.drain = messaging.drain_sock
        self.window = ParkedWindow()

    def sample(self, *, wait):
        for service, sock in self.sockets.items():
            messages = self.drain(sock, wait_for_one=wait and service == "pandaStates")
            if not self.window.observe(service, messages, time.monotonic_ns()):
                return False
        return True

    def wait_parked(self, ready):
        while not self.window.complete():
            if not ready() or not self.sample(wait=True):
                return False
        return self.window.mode == "car" or (self.window.mode == "usb" and usb_voltage_ok())


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def offer_restart(root, req, target, running, marker, monitor, ready):
    """The collector never sets a reboot flag for a busy manager to find later.

    Offer a single verified stage for at most three manager frames. The
    manager must make its own fresh ignition check before accepting it.
    """
    pending = root / PENDING
    offer = {"request": req, "target": target, "running": running, "marker": marker, "mode": monitor.window.mode,
             "boot": boot_id(), "issued_ns": time.monotonic_ns()}
    with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False) as f:
        json.dump(offer, f)
    try:
        if not ready() or not monitor.sample(wait=False):
            return
        os.replace(f.name, pending)
        try:
            while pending.exists() and time.monotonic_ns() - offer["issued_ns"] < OFFER_NS:
                if not ready() or not monitor.sample(wait=True):
                    break
        finally:
            pending.unlink(missing_ok=True)
    finally:
        Path(f.name).unlink(missing_ok=True)


def accept_restart(params, sm, *, root=STATE, native=None):
    """Manager-side last check. No network, Git operations or credentials."""
    pending = root / PENDING
    try:
        directory, info = root.lstat(), pending.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > 4096
                or (directory.st_mode | info.st_mode) & 0o077
                or directory.st_uid != os.geteuid() or info.st_uid != os.geteuid()):
            return False
        offer = json.loads(pending.read_bytes())
    except FileNotFoundError:
        return False  # The collector withdrew it.
    if offer["boot"] != boot_id():
        return False
    req, target = offer["request"], offer["target"]
    running = [_value(params, "GitBranch"), _value(params, "GitCommit")]
    if (running != offer["running"] or target["branch"] != (req["branch"] or running[0])
            or [target["branch"], commit(target["commit"])] == running):
        return False
    if native is None:
        native = NativeSelection("/data/openpilot", lambda: (root / "staging-enabled").is_file(), params=params)
    if not sm.all_checks(list(MAX_GAP_NS)) or sm["deviceState"].started or offer["mode"] not in ("car", "usb"):
        return False

    def still_ready():
        if parked_mode(sm["pandaStates"]) != offer["mode"]:
            return False
        if not native.install_ready(target) or native.stage_marker() != tuple(offer["marker"]):
            return False
        try:
            if not os.path.samestat(info, pending.lstat()):
                return False
        except FileNotFoundError:
            return False
        now = time.monotonic_ns()
        issued = offer["issued_ns"]
        return (0 <= now - issued < OFFER_NS
                and all(issued <= sm.logMonoTime[s] <= now <= sm.logMonoTime[s] + gap
                        for s, gap in MAX_GAP_NS.items()))

    if not still_ready():
        return False
    # Match the exact, unexpired native request in the collector's trusted
    # ledger. Commit the attempt before calling the normal manager power path.
    payload(req, _value(params, "HardwareSerial"), kind=NATIVE_SELECT)
    return Gate.restart_available(root, req, claim=True) and still_ready()
