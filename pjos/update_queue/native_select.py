"""Wake the off-road updater without bypassing its normal network or OS policy."""
import os
from pathlib import Path
import signal
import stat

from .device import git
from .protocol import Invalid, REPO, branch as valid_branch, commit

UPDATED = b"openpilot.system.updated.updated"
FINALIZED = Path("/data/safe_staging/finalized")


def _value(params, name):
    value = params.get(name)
    return value.decode() if isinstance(value, bytes) else value


class NativeSelection:
    def __init__(self, active, offroad, *, params=None, check=None, git_read=git, finalized=FINALIZED):
        self.active, self.offroad, self.params = active, offroad, params
        self.check, self.git = check or check_native, git_read
        self.finalized = Path(finalized)

    def ready(self):
        self._load_params()
        return (self.offroad() and self.params.get_bool("IsOffroad")
                and not self.params.get_bool("DisableUpdates")
                and not self.params.get_bool("DoReboot"))

    def target(self, branch):
        self._require_origin()
        ref = "refs/heads/" + valid_branch(branch)
        listing = self.git(self.active, "ls-remote", "--heads", REPO, ref)
        sha, _, returned = listing.partition("\t")
        if returned != ref:
            raise Invalid("Branch unavailable on trusted fork")
        return {"branch": branch, "commit": commit(sha)}

    def selected(self, branch):
        return _value(self.params, "UpdaterTargetBranch") == branch

    def select(self, req, authorize, *, current_only):
        if not self.ready():
            return False
        branch = req["branch"]
        if self.selected(branch):
            return True
        if current_only or not self._idle_without_stage():
            return False
        authorize()
        self.params.put("UpdaterTargetBranch", branch, block=True)
        return _value(self.params, "UpdaterTargetBranch") == branch

    def request_check(self, req, authorize):
        self._load_params()
        if (not self.ready() or not self._idle_without_stage()
                or _value(self.params, "UpdaterTargetBranch") != req["branch"]):
            return False
        authorize()
        return self.check()

    def observation(self, req):
        self._load_params()
        if _value(self.params, "UpdaterTargetBranch") != req["branch"]:
            return "rejected"
        if (self.params.get_bool("UpdateAvailable")
                and _value(self.params, "UpdaterState") == "idle"):
            marker = self.finalized / ".overlay_consistent"
            try:
                before = marker.lstat()
                if not stat.S_ISREG(before.st_mode) or self.finalized.is_symlink():
                    return None
                self._require_origin()
                origin = self.git(self.finalized, "remote", "get-url", "origin")
                head = self.git(self.finalized, "rev-parse", "HEAD")
                branch = self.git(self.finalized, "branch", "--show-current")
                after = marker.lstat()
            except FileNotFoundError:
                return None
            # Native updater can start independently. Do not report a stage
            # when it invalidates/replaces its marker during our observation.
            def marker_id(info):
                return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_mode)

            if (marker_id(before) != marker_id(after)
                    or not self.params.get_bool("UpdateAvailable")
                    or _value(self.params, "UpdaterState") != "idle"):
                return None
            if _value(self.params, "UpdaterTargetBranch") != req["branch"]:
                return "rejected"
            if origin != REPO or (branch, head) != (req["branch"], req["commit"]):
                return "rejected"
            return "staged"
        return None

    def _load_params(self):
        if self.params is None:
            from openpilot.common.params import Params
            self.params = Params()

    def _idle_without_stage(self):
        return (_value(self.params, "UpdaterState") == "idle"
                and not self.params.get_bool("UpdateAvailable")
                and not self.params.get_bool("DoReboot"))

    def _require_origin(self):
        if self.git(self.active, "remote", "get-url", "origin") != REPO:
            raise Invalid("Native updater origin is not the trusted fork")


def check_native():
    """Use existing process ownership and pidfd; never pkill broad matches."""
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return False
    fds = []
    try:
        for process in Path("/proc").iterdir():
            if not process.name.isdecimal():
                continue
            try:
                if (process / "comm").read_bytes().strip() != UPDATED[:15]:
                    continue
                args = (process / "cmdline").read_bytes().split(b"\0")
                if not args or args[0] != UPDATED or process.stat().st_uid != os.geteuid():
                    continue
                # Never deliver SIGUSR2 to an old updater with the default disposition.
                mask = next(line for line in (process / "status").read_text().splitlines() if line.startswith("SigCgt:"))
                if not int(mask.split()[1], 16) & (1 << (signal.SIGUSR2 - 1)):
                    return False
                fd = os.pidfd_open(int(process.name))
                fds.append(fd)
                # Reconfirm exact identity after pinning the process.
                if (process / "cmdline").read_bytes().split(b"\0")[0] != UPDATED:
                    return False
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue
        if len(fds) != 1:
            return False
        signal.pidfd_send_signal(fds[0], signal.SIGUSR2)
        return True
    except OSError:
        return False
    finally:
        for fd in fds:
            os.close(fd)
