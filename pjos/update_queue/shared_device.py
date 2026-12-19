"""Consume only PJ-OS queue state on the normal collector check-in; stage separately."""
from pathlib import Path
import threading
import time

from .activation import ParkedMonitor, offer_restart
from .device import Gate, staged_commit
from .native_select import NativeSelection
from .protocol import DEVICE, NATIVE_SELECT, STATE, Invalid
from .shared import verify_shared
from .stager import stage_exact
from .worker import offroad as parked, runtime_commit, runtime_software

# Leave time for the manager's 1.5 s offer inside PJ-OS's eight-second
# reservation. Start the deadline before the HTTP call, not after it returns.
RESTART_RESPONSE_SECONDS = 5


class SharedDevice:
    def __init__(self, transport, device, token, *, active="/data/openpilot", root=STATE, clock=time.time,  # noqa: TID251 - signed UTC timestamps
                 offroad=None, stage=stage_exact, observed=None, native=None):
        if not DEVICE.fullmatch(device):
            raise Invalid("Invalid Comma identity")
        self.root, self.active, self.transport = Path(root), Path(active), transport
        self.root.mkdir(parents=False, exist_ok=True, mode=0o700)
        if self.root.is_symlink() or self.root.stat().st_mode & 0o077:
            raise Invalid("Private update directory is unavailable")
        self.gate = Gate(self.root, device, offroad or parked, clock,
                         verifier=lambda envelope: verify_shared(envelope, token, device, clock()))
        self.stage, self.observed = stage, observed or self.current
        self.native = native or NativeSelection(active, lambda: (self.root / "staging-enabled").is_file())
        self.in_progress = threading.Lock()
        self._dispatch = threading.Lock()
        self._working_id = self._next = None

    def current(self):
        from openpilot.common.params import Params
        return runtime_commit(self.active, Params())

    def software(self):
        from openpilot.common.params import Params
        return runtime_software(self.active, Params())

    def receive(self, envelope):
        with self._dispatch:
            if not self.in_progress.acquire(blocking=False):
                # A newer explicit selection can withdraw an outstanding
                # countdown. Never renew the proof underneath its own worker.
                req = self.gate.verifier(envelope)
                if req["kind"] == NATIVE_SELECT and req["branch"] and req["id"] != self._working_id:
                    self._next = (envelope, self.gate.accept(envelope))
                return
            try:
                state = self.gate.accept(envelope)
            except BaseException:
                self.in_progress.release()
                raise
            self._start(envelope, state)

    def _start(self, envelope, state):
        self._working_id = envelope["request"]["id"]
        try:
            threading.Thread(target=self._work, args=(envelope, state), daemon=True, name="pjos-parked-update").start()
        except BaseException:
            self.in_progress.release()
            raise

    def _report(self, req, state):
        self.transport.post("updates/requests/" + req["id"] + "/status", {"status": state, "commit": req["commit"]})

    def _work(self, envelope, state):
        try:
            req = self.gate.verifier(envelope)
            if req["kind"] == NATIVE_SELECT:
                self._native(envelope, req, state)
                return
            selected = (req["branch"], req["commit"])
            if state == "rejected":
                self._report(req, "rejected")
                return
            if self.observed() == selected:
                self.gate.state(envelope, "running")
                self._report(req, "running")
                return
            if state == "running":
                # It was previously observed running. Never turn a later change into a new stage.
                return
            if state == "staged":
                if staged_commit(self.root) != selected:
                    self.gate.state(envelope, "rejected")
                    self._report(req, "rejected")
                else:
                    self._report(req, "staged")
                return
            if not self.gate.offroad():
                self._report(req, "waiting_offroad")
                return
            if not self.gate.attempt(envelope):
                self.gate.state(envelope, "rejected")
                self._report(req, "rejected")
                return

            def permit(**observations):
                return self.gate.require(envelope, self.active, req["branch"], **observations)

            try:
                self.stage(self.root, self.active, self.gate.offroad, req["branch"], req["commit"], permit)
                self.gate.state(envelope, "staged")
                self._report(req, "staged")
            except (OSError, ValueError):
                # Recheck the live gate and retry later if driving or state is unknown.
                if not self.gate.offroad():
                    self._report(req, "waiting_offroad")
        except Exception:
            # Collector traffic must continue if auth, storage, local safety or connectivity fail.
            pass
        finally:
            with self._dispatch:
                if self._next is None:
                    self._working_id = None
                    self.in_progress.release()
                else:
                    pending, self._next = self._next, None
                    self._start(*pending)

    def _native(self, envelope, req, state):
        def record(next_state):
            self.gate.state(envelope, next_state)
            self._report(req, next_state)

        if state in ("rejected", "running"):
            self._report(req, state)
            return
        observed = self.observed()
        if not observed:
            return
        # A branchless notification never changes an existing branch selection.
        branch = req["branch"] or observed[0]
        if not self.native.ready():
            if state == "queued":
                self._report(req, "waiting_offroad")
            return

        def authorize():
            if self.gate.active() != (envelope, state) or not self.native.ready():
                raise Invalid("Native request no longer authorized")

        try:
            target = self.native.target(branch)
            current = observed == (branch, target["commit"])
            if current and not req["branch"] and self.native.selected(branch):
                record("running")
                return
            if state == "queued":
                if not self.native.select(target, authorize, current_only=not req["branch"]):
                    return
                self.gate.state(envelope, "selected")
                state = "selected"
            if state == "selected":
                self._report(req, state)
            result = self.native.observation(target, allow_replacement=bool(req["branch"]))
            if result == "busy":
                return
            if result == "rejected":
                record("rejected")
            elif result == "replace":
                # Keep the old marker in updated's hands. Its normal fetch
                # invalidates the marker before downloading the requested tip.
                if state == "selected" and self.native.request_check(target, authorize, replace=True):
                    record("checking")
                elif state == "checking":
                    self._report(req, state)
                return
            elif current and self.native.idle():
                record("running")
                return
            elif result == "staged":
                record("staged")
            elif state == "selected":
                if self.native.request_check(target, authorize):
                    record("checking")
            elif state == "checking":
                self._report(req, state)
        except Invalid:
            record("rejected")
            return
        # A lost lease or a failed safety check during activation should
        # leave the stage intact for a future poll or a normal boot.
        if result == "staged":
            self._activate(envelope, req, target, observed)

    def _activate(self, envelope, req, target, running):
        if not self.gate.restart_available(self.root, req):
            return
        marker = self.native.stage_marker()
        deadline = None

        def ready():
            return (self._next is None and (deadline is None or time.monotonic() < deadline)
                    and marker is not None and self.native.install_ready(target)
                    and self.native.stage_marker() == marker)

        if not ready() or self.gate.active() != (envelope, "staged"):
            return
        # Only this worker waits. The normal collector continues reporting
        # software and servicing jobs; receive() serializes signed leases.
        monitor = ParkedMonitor()
        if not monitor.wait_parked(ready):
            return
        if (self.observed() != running or self.native.target(target["branch"]) != target
                or self.native.observation(target) != "staged" or not self.native.overlay_clean()
                or self.gate.active() != (envelope, "staged")):
            return
        # A new choice may have arrived at PJ-OS since our last poll, even
        # while this worker had no network. Fail closed on a stale request,
        # a lost response or a server that doesn't support reservations.
        deadline = time.monotonic() + RESTART_RESPONSE_SECONDS
        grant = self.transport.post("updates/requests/" + req["id"] + "/status",
                                    {"status": "staged", "commit": "", "reserve_restart": True})
        if (isinstance(grant, dict) and grant.get("id") == req["id"] and grant.get("status") == "staged"
                and grant.get("restart_reserved") is True and ready()
                and self.gate.active() == (envelope, "staged")):
            offer_restart(self.root, req, target, running, marker, monitor, ready)
