from pathlib import Path
import re

from .device import git, offroad_observation
from .protocol import REPO, branch, commit

AGNOS_PATHS = (
    "openpilot/common/hardware/comma/agnos.json",
    "openpilot/system/hardware/comma/agnos.json",
    "openpilot/system/hardware/tici/agnos.json",
    "system/hardware/tici/agnos.json",
)


def compatible_agnos(active, target, version_file=Path("/VERSION")):
    """Do not run a candidate shell script or flash firmware to check compatibility."""
    current = version_file.read_text().strip()
    candidate = Path(target) / "launch_env.sh"
    if candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_size > 10_000:
        return False
    launch = candidate.read_text()
    declared = re.findall(r'^\s*export AGNOS_VERSION="([0-9.]+)"\s*$', launch, re.MULTILINE)
    if declared != [current] or (Path(active) / "launch_env.sh").read_bytes() != (Path(target) / "launch_env.sh").read_bytes():
        return False
    # Blob identity also compares executable mode and symlink targets.
    return git(active, "ls-tree", "HEAD", "--", *AGNOS_PATHS, ".gitmodules", ".lfsconfig") == git(target, "ls-tree", "HEAD", "--", *AGNOS_PATHS, ".gitmodules", ".lfsconfig")


def runtime_commit(path, params):
    recorded = params.get("GitCommit")
    branch = params.get("GitBranch")
    if isinstance(recorded, bytes):
        recorded = recorded.decode()
    if isinstance(branch, bytes):
        branch = branch.decode()
    # Params are corroboration, never provenance by themselves. Process startup
    # currently writes both Git params into the installed runtime.
    if (recorded and branch and recorded == git(path, "rev-parse", "HEAD")
            and branch == git(path, "branch", "--show-current")
            and git(path, "remote", "get-url", "origin") == REPO):
        return branch, recorded
    return None


def runtime_software(path, params, os_version=Path("/VERSION")):
    """Describe only the checkout corroborated by manager, never the pending overlay."""
    current = runtime_commit(path, params)
    if not current:
        return None
    version = params.get("Version")
    if isinstance(version, bytes):
        version = version.decode()
    if not version or not re.fullmatch(r"[a-zA-Z0-9_.+-]{1,64}", version):
        return None
    return {"branch": branch(current[0]), "commit": commit(current[1]),
            "version": version, "agnos": os_version.read_text().strip()}


def offroad():
    from openpilot.cereal import messaging
    from openpilot.common.params import Params
    # Sample at the faster ignition stream's native cadence. Polling on
    # deviceState with a 200 ms timeout distorts the observed panda frequency.
    sm = messaging.SubMaster(["deviceState", "pandaStates"], poll="pandaStates")
    return offroad_observation(Params(), sm)
