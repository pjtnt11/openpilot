import hashlib
import hmac
from .protocol import Invalid, LEGACY_STAGE, NATIVE_SELECT, exact, payload

# Domain separation keeps this proof distinct from any other use of the shared key.
PROOF_CONTEXT = b"PJ-OS Comma stage v1\x00"


def make_proof(req, token):
    kind = req["kind"]
    body = payload(req, req["device"], fresh=False, kind=kind)
    context = b"PJ-OS Comma native v1\x00" if kind == NATIVE_SELECT else PROOF_CONTEXT
    return hmac.new(token.encode(), context + body, hashlib.sha256).hexdigest()


def verify_shared(envelope, token, device, now):
    exact(envelope, ("request", "proof"))
    req, proof = envelope["request"], envelope["proof"]
    payload(req, device, now, kind=req.get("kind", LEGACY_STAGE))
    if type(proof) is not str or len(proof) != 64 or not proof.isascii() or not hmac.compare_digest(proof, make_proof(req, token)):
        raise Invalid("Invalid PJ-OS update proof")
    return req
