"""Device authorization and persistent progress for signed update requests."""
from contextlib import closing, contextmanager
import json
import subprocess
from pathlib import Path
import sqlite3
import time

from .protocol import NATIVE_SELECT, REPO, STATE, Invalid


def git(path, *args):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(path), *args],
        stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True, timeout=8,
    ).strip()


def offroad_observation(params, sm):
    """Requires a fresh, valid sample of *both* state and electrical ignition."""
    deadline = time.monotonic() + 2
    seen = set()
    required = {"deviceState", "pandaStates"}
    # A new subscriber cannot establish message frequency from a single
    # sample. Wait for all_checks, but fail closed immediately on ignition,
    # on-road state or an invalid sample even while the streams warm up.
    while time.monotonic() < deadline:
        sm.update(200)
        if not params.get_bool("IsOffroad") or any(sm.updated[s] and not sm.valid[s] for s in required):
            return False
        if sm.updated["deviceState"] and sm["deviceState"].started:
            return False
        if sm.updated["pandaStates"]:
            pandas = list(sm["pandaStates"])
            if not pandas or any(str(p.pandaType) == "unknown" or p.ignitionLine or p.ignitionCan for p in pandas):
                return False
        seen.update(s for s in required if sm.updated[s])
        if seen == required and sm.all_checks(sorted(required)):
            now = time.monotonic_ns()
            return all(0 <= now - sm.logMonoTime[s] <= 2_000_000_000 for s in required)
    return False


class Gate:
    def __init__(self, root, device, offroad, clock=time.time, *, verifier):  # noqa: TID251 - signed UTC timestamps
        self.root, self.device = Path(root), device
        self.offroad, self.clock = offroad, clock
        self.verifier = verifier
        self.db_path = self.root / "trusted.sqlite"
        with self.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, body TEXT NOT NULL,
                          status TEXT NOT NULL, expires INT NOT NULL, attempts INT NOT NULL DEFAULT 0)""")

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.db_path, isolation_level="IMMEDIATE")) as conn, conn:
            yield conn

    def accept(self, envelope):
        req = self.verifier(envelope)
        body = json.dumps(envelope, sort_keys=True, separators=(",", ":"))
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute("SELECT id,body,status,expires FROM jobs ORDER BY rowid DESC LIMIT 1").fetchone()
            row = db.execute("SELECT status,body FROM jobs WHERE id=?", (req["id"],)).fetchone()
            if row:
                if latest[0] != req["id"]:
                    raise Invalid("Request predates previous authorization")
                if row[1] != body:
                    # The queue can renew a short-lived proof after a long offline
                    # interval. Never reset progress, revive an older job or allow
                    # any part of the signed action to change with the window.
                    previous = json.loads(row[1])["request"]
                    renewed = dict(previous, issued_at=req["issued_at"], expires_at=req["expires_at"])
                    if (renewed != req or previous["issued_at"] >= req["issued_at"]
                            or previous["expires_at"] >= req["expires_at"]):
                        raise Invalid("A request identifier cannot be reused")
                    db.execute("UPDATE jobs SET body=?,expires=? WHERE id=?", (body, req["expires_at"], req["id"]))
                return row[0]
            if latest:
                previous = json.loads(latest[1])["request"]
                if previous["issued_at"] >= req["issued_at"]:
                    raise Invalid("Request predates previous authorization")
                # A legacy private stage is complete once copied. It cannot boot.
                pending = latest[2] in ("queued", "selected", "checking") or (
                    latest[2] == "staged" and previous["kind"] == NATIVE_SELECT)
                if pending:
                    if req["kind"] == previous["kind"] == NATIVE_SELECT and req["branch"]:
                        # Retire the old authorization and publish the new one in
                        # the same transaction as manager's restart claim check.
                        db.execute("UPDATE jobs SET status='superseded' WHERE id=?", (latest[0],))
                    elif latest[3] > self.clock():
                        raise Invalid("Another update is pending")
            db.execute("INSERT INTO jobs(id,body,status,expires) VALUES (?,?,'queued',?)", (req["id"], body, req["expires_at"]))
        return "queued"

    def active(self):
        with self.db() as db:
            row = db.execute("SELECT body,status,expires FROM jobs ORDER BY rowid DESC LIMIT 1").fetchone()
        if row is None or row[2] <= self.clock() or row[1] not in ("queued", "selected", "checking", "staged"):
            return None
        envelope = json.loads(row[0])
        self.verifier(envelope)
        return envelope, row[1]

    def require(self, envelope, active, branch, *, fetched=None, finalized=None):
        req = self.verifier(envelope)
        local = self.active()
        if local is None or local[0] != envelope:
            raise Invalid("Missing active owner authorization")
        if not self.offroad():
            raise Invalid("Ignition/off-road status not confirmed")
        if branch != req["branch"]:
            raise Invalid("Selected branch differs from signed request")
        if git(active, "remote", "get-url", "origin") != REPO:
            raise Invalid("Wrong configured repository")
        if fetched is not None and git(fetched, "rev-parse", "--verify", "FETCH_HEAD^{commit}") != req["commit"]:
            raise Invalid("Branch advanced or no longer matches approved commit")
        if finalized is not None:
            if (git(finalized, "rev-parse", "--verify", "HEAD^{commit}") != req["commit"]
                    or git(finalized, "branch", "--show-current") != req["branch"]):
                raise Invalid("Staged branch or commit does not match")
        return req

    def attempt(self, envelope):
        req = self.verifier(envelope)
        with self.db() as db:
            row = db.execute("UPDATE jobs SET attempts=attempts+1 WHERE id=? AND status='queued' AND attempts<3",
                             (req["id"],))
            return row.rowcount == 1

    @staticmethod
    def restart_available(root, req, *, claim=False):
        """Only the latest authenticated native stage gets one restart, even after lease renewal."""
        if req["kind"] != NATIVE_SELECT:
            return False
        # Manager must never wait for the collector's database lock or create
        # an empty database. Native jobs don't use the legacy fetch counter.
        path = (root / "trusted.sqlite").as_uri()
        with closing(sqlite3.connect(path + "?mode=rw", uri=True, timeout=0)) as db, db:
            if claim:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT body FROM jobs WHERE rowid=(SELECT max(rowid) FROM jobs)
                                AND id=? AND status='staged' AND attempts=0""", (req["id"],)).fetchone()
            if row is None or json.loads(row[0])["request"] != req:
                return False
            if claim:
                db.execute("UPDATE jobs SET attempts=1 WHERE id=?", (req["id"],))
            return True

    def state(self, envelope, status):
        req = self.verifier(envelope)
        allowed = {"staged": {"queued"}, "running": {"queued", "staged"}, "rejected": {"queued", "staged"}}
        if req["kind"] == NATIVE_SELECT:
            allowed = {
                "selected": {"queued"}, "checking": {"selected"},
                "staged": {"selected", "checking"},
                "running": {"queued", "selected", "checking", "staged"},
                "rejected": {"queued", "selected", "checking", "staged"},
            }
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status, body FROM jobs WHERE id=?", (req["id"],)).fetchone()
            if not row or json.loads(row[1]) != envelope or (row[0] != status and row[0] not in allowed[status]):
                raise Invalid("Invalid local state transition")
            db.execute("UPDATE jobs SET status=? WHERE id=?", (status, req["id"]))


def staged_commit(root=STATE):
    path = Path(root) / "private-stage"
    if not path.is_dir() or path.is_symlink() or (path / ".overlay_consistent").exists():
        return None
    try:
        return git(path, "branch", "--show-current"), git(path, "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        return None
