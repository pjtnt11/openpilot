"""Wake the off-road updater without bypassing its normal network or OS policy."""
import os
from pathlib import Path
import signal
import stat
import subprocess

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
                and not any(self.params.get_bool(k) for k in ("IsEngaged", "DoReboot", "DoShutdown", "DoUninstall")))

    def idle(self):
        return self.ready() and _value(self.params, "UpdaterState") == "idle"

    def install_ready(self, target):
        """Cheap local checks, including conflicting power actions, for the final handoff."""
        return (self.idle() and self.selected(target["branch"])
                and self.params.get_bool("UpdateAvailable")
                and (Path(self.active) / ".overlay_init").is_file()
                and not (self.finalized.parent / "old_openpilot").exists())

    def overlay_clean(self):
        """Match the launcher's local development guard before requesting a restart."""
        active = Path(self.active)
        return not subprocess.check_output(
            ["find", str(active / ".git"), "-newer", str(active / ".overlay_init"), "-print", "-quit"],
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
        )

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
        if not self.idle():
            return False
        branch = req["branch"]
        if self.selected(branch):
            return True
        if current_only:
            return False
        authorize()
        self.params.put("UpdaterTargetBranch", branch, block=True)
        return _value(self.params, "UpdaterTargetBranch") == branch

    def request_check(self, req, authorize, *, replace=False):
        if (not self.idle() or not self.selected(req["branch"])
                or (self.params.get_bool("UpdateAvailable") and not replace)):
            return False
        authorize()
        return self.check()

    def stage_marker(self):
        try:
            info = (self.finalized / ".overlay_consistent").lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or self.finalized.is_symlink():
            return None
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_mode

    def observation(self, req, *, allow_replacement=False):
        self._load_params()
        if _value(self.params, "UpdaterTargetBranch") != req["branch"]:
            return "rejected"
        available = self.params.get_bool("UpdateAvailable")
        # Changing the selection can clear UpdateAvailable before updated
        # replaces the bootable overlay. Inspect the marker even in that gap.
        if _value(self.params, "UpdaterState") != "idle":
            return "busy"
        if available or allow_replacement:
            before = self.stage_marker()
            if before is None:
                return "busy" if available else None
            self._require_origin()
            origin = self.git(self.finalized, "remote", "get-url", "origin")
            head = self.git(self.finalized, "rev-parse", "HEAD")
            branch = self.git(self.finalized, "branch", "--show-current")
            # Native updater can start independently. Do not report a stage
            # when it invalidates/replaces its marker during our observation.
            if (before != self.stage_marker()
                    or self.params.get_bool("UpdateAvailable") != available
                    or _value(self.params, "UpdaterState") != "idle"):
                return "busy"
            if _value(self.params, "UpdaterTargetBranch") != req["branch"]:
                return "rejected"
            if origin != REPO:
                return "rejected"
            if (branch, head) != (req["branch"], req["commit"]):
                return "replace" if allow_replacement else "rejected"
            return "staged" if available else None
        return None

    def _load_params(self):
        if self.params is None:
            from openpilot.common.params import Params
            self.params = Params()

    def _require_origin(self):
        if self.git(self.active, "remote", "get-url", "origin") != REPO:
            raise Invalid("Native updater origin is not the trusted fork")


def updater_identity(process):
    """Identify only a same-user updated process with our wake handler installed."""
    try:
        if process.stat().st_uid != os.geteuid() or (process / "comm").read_bytes().strip() != UPDATED[:15]:
            return None
        if (process / "cmdline").read_bytes().split(b"\0")[0] != UPDATED:
            return None
        status = (process / "status").read_text().splitlines()
        caught = next(line for line in status if line.startswith("SigCgt:"))
        if not int(caught.split()[1], 16) & (1 << (signal.SIGUSR2 - 1)):
            return None
        # Field 22 is the kernel process start time. AGNOS lacks pidfd_open.
        return (process / "stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, ValueError, StopIteration, IndexError):
        return None


def check_native():
    """Match the native UI signal path, scoped to one verified process."""
    matches = [(p, start) for p in Path("/proc").glob("[0-9]*") if (start := updater_identity(p))]
    if len(matches) != 1:
        return False
    process, start = matches[0]
    if updater_identity(process) != start:
        return False
    try:
        os.kill(int(process.name), signal.SIGUSR2)
        return True
    except OSError:
        return False
