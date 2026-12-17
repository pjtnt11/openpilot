"""Independent device authorization and temporary pin; no remote reboot or shell."""
from contextlib import closing, contextmanager
import json
import subprocess
from pathlib import Path
import sqlite3
import time

from .protocol import NATIVE_SELECT, REPO, STATE, Invalid, verify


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
    while time.monotonic() < deadline and seen != required:
        sm.update(200)
        seen.update(s for s in required if sm.updated[s])
    if seen != required or not sm.all_checks(sorted(required)):
        return False
    now = time.monotonic_ns()
    if any(not 0 <= now - sm.logMonoTime[s] <= 2_000_000_000 for s in required):
        return False
    pandas = list(sm["pandaStates"])
    if not pandas or any(str(p.pandaType) == "unknown" or p.ignitionLine or p.ignitionCan for p in pandas):
        return False
    return not sm["deviceState"].started and params.get_bool("IsOffroad")


class Gate:
    def __init__(self, root, device, public_key, offroad, clock=time.time, *, verifier=None):
        self.root, self.device, self.key = Path(root), device, public_key
        self.offroad, self.clock = offroad, clock
        self.verifier = verifier or (lambda envelope: verify(envelope, self.key, self.device, self.clock()))
        self.db_path = self.root / "trusted.sqlite"
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, body TEXT NOT NULL,"
                       " status TEXT NOT NULL, expires INT NOT NULL, attempts INT NOT NULL DEFAULT 0)")

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.db_path, isolation_level="IMMEDIATE")) as conn, conn:
            yield conn

    def accept(self, envelope):
        req = self.verifier(envelope)
        body = json.dumps(envelope, sort_keys=True, separators=(",", ":"))
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status,body FROM jobs WHERE id=?", (req["id"],)).fetchone()
            if row:
                if row[1] != body:
                    raise Invalid("A request identifier cannot be reused")
                return row[0]
            latest = db.execute("SELECT body FROM jobs ORDER BY rowid DESC LIMIT 1").fetchone()
            if latest and json.loads(latest[0])["request"]["issued_at"] >= req["issued_at"]:
                raise Invalid("Request predates previous authorization")
            if db.execute("SELECT 1 FROM jobs WHERE expires>? AND status IN ('queued','selected','checking','staged')", (self.clock(),)).fetchone():
                raise Invalid("Another update is pending")
            db.execute("INSERT INTO jobs(id,body,status,expires) VALUES (?,?,'queued',?)", (req["id"], body, req["expires_at"]))
        return "queued"

    def active(self):
        with self.db() as db:
            row = db.execute("SELECT body,status FROM jobs WHERE expires>? AND status IN ('queued','selected','checking','staged') ORDER BY rowid DESC LIMIT 1",
                             (self.clock(),)).fetchone()
        if row is None:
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
