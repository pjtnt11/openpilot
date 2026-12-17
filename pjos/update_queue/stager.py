"""Persistent independent, unarmed staging under the approved sidecar directory.

Only a device-local, positive off-road observation allows network staging.
This cannot arm the stock boot-swap marker and never touches its overlay.
"""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from .device import git
from .worker import compatible_agnos
from .protocol import Invalid, REPO

STAGE = "private-stage"
GIT_SAFE = ["git", "-c", "core.hooksPath=/dev/null", "-c", "filter.lfs.process=",
            "-c", "filter.lfs.smudge=", "-c", "filter.lfs.required=false",
            "-c", "protocol.file.allow=never", "-c", "protocol.ext.allow=never",
            "-c", "http.followRedirects=false"]
MIN_FREE_SPACE = 6 * 1024**3
RESERVE = 3 * 1024**3


def stop_group(p):
    try:
        os.killpg(p.pid, signal.SIGTERM)
        p.wait(timeout=3)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait(timeout=3)
    except ProcessLookupError:
        pass


def guarded_run(args, path, offroad, timeout=300):
    """Terminate the isolated stage subprocess if local state becomes unknown."""
    if not offroad():
        raise Invalid("Off-road state not confirmed")
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("GIT_") or key.endswith("_PROXY") or key.endswith("_proxy"):
            env.pop(key)
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
               OPENPILOT_LFS_BUCKET="commaai/openpilot-lfs")
    with subprocess.Popen(args, cwd=path, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, start_new_session=True, env=env) as p:
        deadline = time.monotonic() + timeout
        try:
            while p.poll() is None:
                try:
                    p.wait(timeout=.75)
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise Invalid("Staging timeout")
                    if shutil.disk_usage(path).free < RESERVE:
                        raise Invalid("Staging would exhaust disk reserve")
                    if not offroad():
                        raise Invalid("Lost off-road permit")
            if p.returncode:
                raise Invalid("Staging subprocess failed")
        except BaseException:
            if p.poll() is None:
                stop_group(p)
            raise
    if not offroad():
        raise Invalid("Off-road state not confirmed")


def stage_exact(root, active, offroad, branch, commit, permit, *, runner=guarded_run,
                minimum_free=MIN_FREE_SPACE, version_file=Path("/VERSION")):
    root, active = Path(root), Path(active)
    if shutil.disk_usage(root).free < minimum_free:
        raise Invalid("Insufficient free space for an isolated stage")
    permit()
    # Never pass branch names as options, remote origin URLs from job payloads,
    # or candidate scripts to the shell. Every repo write is below a scratch dir.
    temporary = Path(tempfile.mkdtemp(prefix="stage-incomplete-", dir=root))
    destination = root / STAGE
    try:
        g = lambda *cmd: runner([*GIT_SAFE, *cmd], temporary, offroad)
        g("init", "--quiet")
        g("remote", "add", "origin", REPO)
        g("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--depth=1", "origin", "refs/heads/"+branch)
        permit(fetched=temporary)
        listing = git(temporary, "ls-tree", "-r", commit)
        if any(line.startswith("160000 ") for line in listing.splitlines()):
            raise Invalid("Submodules are unsupported by isolated staging")
        g("checkout", "--quiet", "--no-recurse-submodules", "-b", branch, commit)
        permit(finalized=temporary)
        if not compatible_agnos(active, temporary, version_file):
            raise Invalid("Candidate changes operating-system or repository configuration")
        # Use the already installed LFS implementation with a fixed bucket configuration.
        if git(temporary, "ls-files", ":(attr:filter=lfs)"):
            lfs = active / "lfs.py"
            if (not lfs.is_file() or lfs.is_symlink()
                    or git(active, "hash-object", str(lfs)) != git(active, "rev-parse", "HEAD:lfs.py")):
                raise Invalid("Trusted installed LFS client unavailable")
            runner([sys.executable, str(lfs), "pull"], temporary, offroad, timeout=600)
        if (temporary / ".overlay_consistent").exists():
            raise Invalid("Candidate unexpectedly contains a native update marker")
        permit(finalized=temporary)
        # Do not remove the previously verified stage until its replacement exists.
        old = root / "private-stage.previous"
        if old.exists():
            shutil.rmtree(old)
        if destination.exists():
            destination.rename(old)
        promoted = False
        try:
            temporary.rename(destination)
            promoted = True
            permit(finalized=destination)
        except BaseException:
            if promoted:
                destination.rename(temporary)
            if old.exists():
                old.rename(destination)
            raise
        if old.exists():
            shutil.rmtree(old)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
