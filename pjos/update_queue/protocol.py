"""Signed, fixed-purpose protocol. No remote command or configuration fields."""
import base64
import json
import re
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

REPO = "https://github.com/pjtnt11/openpilot.git"
BRANCH = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]{0,119}\Z")
PARAMS = Path("/data/params/d")
STATE = Path("/data/pjos-update")
LEGACY_STAGE = "stage-openpilot-v1"
NATIVE_SELECT = "select-native-openpilot-v1"
MAX_TTL = 3600
SHA = re.compile(r"[0-9a-f]{40}\Z")
DEVICE = re.compile(r"[a-f0-9]{8}\Z")


class Invalid(ValueError):
    pass


def exact(value, fields):
    if type(value) is not dict or set(value) != set(fields):
        raise Invalid("Unexpected fields")


def commit(value):
    if type(value) is not str or SHA.fullmatch(value) is None:
        raise Invalid("Expected a full commit SHA")
    return value


def branch(value):
    if (type(value) is not str or not BRANCH.fullmatch(value) or ".." in value
            or any(not part or part.startswith(".") or part.endswith((".", ".lock"))
                   for part in value.split("/"))):
        raise Invalid("Invalid fork branch")
    return value


def payload(value, device, now=None, *, fresh=True, kind=LEGACY_STAGE):
    exact(value, ("kind", "id", "device", "branch", "commit", "issued_at", "expires_at"))
    if kind not in (LEGACY_STAGE, NATIVE_SELECT) or value["kind"] != kind:
        raise Invalid("Unexpected request kind")
    if type(device) is not str or not DEVICE.fullmatch(device) or value["device"] != device:
        raise Invalid("Wrong device")
    try:
        if str(uuid.UUID(value["id"])) != value["id"] or uuid.UUID(value["id"]).version != 4:
            raise Invalid("Invalid request id")
    except (AttributeError, TypeError, ValueError):
        raise Invalid("Invalid request id") from None
    if kind == NATIVE_SELECT:
        if value["branch"] != "":
            branch(value["branch"])
        if value["commit"] != "":
            raise Invalid("Native updates follow a branch")
    else:
        branch(value["branch"])
        commit(value["commit"])
    start, end = value["issued_at"], value["expires_at"]
    if type(start) is not int or type(end) is not int or not 0 < end - start <= MAX_TTL:
        raise Invalid("Invalid validity window")
    if fresh:
        now = time.time() if now is None else now
        if not start <= now < end:
            raise Invalid("Request is expired or not yet valid")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def signature(encoded):
    if type(encoded) is not str or len(encoded) != 88:
        raise Invalid("Invalid signature")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise Invalid("Invalid signature") from None
    if len(data) != 64 or base64.b64encode(data).decode("ascii") != encoded:
        raise Invalid("Invalid signature")
    return data


def verify(envelope, public_key, device, now=None, *, fresh=True, kind=LEGACY_STAGE):
    exact(envelope, ("request", "signature"))
    request = envelope["request"]
    data = payload(request, device, now, fresh=fresh, kind=kind)
    sig = signature(envelope["signature"])
    with tempfile.TemporaryDirectory(prefix="pjos-update-verify-") as tmp:
        src = Path(tmp) / "payload"
        dst = Path(tmp) / "signature"
        src.write_bytes(data)
        dst.write_bytes(sig)
        result = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(public_key),
             "-rawin", "-in", str(src), "-sigfile", str(dst)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False, timeout=5,
        )
    if result.returncode:
        raise Invalid("Invalid owner signature")
    return request
