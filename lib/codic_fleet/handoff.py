"""#248: authenticated supervisor handoff + authoritative admission query.

Three primitives for device-lane admission enforcement:

1. HANDOFF. The supervisor launches device pre-exec hooks with a signed
   payload (``CODIC_HANDOFF`` + ``CODIC_HANDOFF_SIG``) naming ticket, lease
   epoch, resource, issuer and the quarantine/drain state *at issue time*.
   The HMAC key lives with the controller's state (``state/handoff.key``,
   0600). A hook (or an off-box gate) verifies it with ``codic handoff
   verify``: the signature must match, and the payload must agree with the
   authoritative journal NOW - a stale or future lease epoch, a quarantine
   that changed since issue, or a resource that got fenced or drained
   since issue is refused with the reason recorded in the reply. A worker
   that cannot read the key cannot forge a handoff; a leaked one cannot be
   replayed once the epoch turns over.

2. QUERY. ``codic query admission RESOURCE`` answers from journal replay
   only - it never takes the writer lock and never appends - and fails
   CLOSED: missing or unreadable journal answers ``admission-unknown``
   with a non-zero exit, so a recovery path that consults it cannot
   restore service on a state it cannot read.

3. SERVE. ``codic serve --socket PATH`` runs the read-only query surface
   as a unix-socket responder. Deployment shape (see ``deploy/``): the
   controller identity owns ``.codic`` state at 0600; workers are granted
   only the socket, which reports state and cannot mutate it. Peer uid is
   read with ``SO_PEERCRED`` and echoed into every reply for attribution.

The handoff is deliberately NOT an identity system: the journal's actor
field stays a claim, not an authentication (see events.py). This module
keys trust to a secret only the controller identity can read.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timezone

from codic import resources as res_mod

ISSUER = "supervisor:runner"
FIELDS = ("ticket", "epoch", "resource", "issuer", "issued_at",
          "ticket_quarantined", "resource_phase", "drained",
          "drain_by", "drain_reason")


def _canonical(payload: dict) -> bytes:
    # fixed key order and separators: the signer and the verifier must
    # agree byte-for-byte, so the payload is never re-serialized ad hoc
    return json.dumps(payload, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def ensure_key(f) -> bytes:
    """The handoff key is created on first use by the controller identity,
    readable only by it, and survives restarts so handoffs stay verifiable
    across a runner bounce."""
    path = f.handoff_key_path
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        raw = secrets.token_hex(32)
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass     # first-use race: whoever won owns the canonical key
        else:
            with os.fdopen(fd, "w") as fh:
                fh.write(raw + "\n")
    return bytes.fromhex(path.read_text().strip())


def sign(key: bytes, payload: dict) -> str:
    return hmac.new(key, _canonical(payload), hashlib.sha256).hexdigest()


def build(state, *, ticket, resource, issuer: str = ISSUER) -> dict:
    """The authoritative state at handoff issue time."""
    t = state.tickets.get(str(ticket or ""))
    e = state.resource_ledger.get(str(resource)) or {}
    return {"ticket": str(ticket or ""),
            "epoch": int(t.lease_epoch) if t else 0,
            "resource": str(resource),
            "issuer": str(issuer),
            "issued_at": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            "ticket_quarantined": bool(t is not None and t.quarantined),
            "resource_phase": str(e.get("phase", "free")),
            "drained": bool(e.get("drained")),
            "drain_by": str(e.get("drain_by", "")),
            "drain_reason": str(e.get("drain_reason", ""))}


def env_for(key: bytes, state, *, ticket, resource,
            issuer: str = ISSUER) -> dict:
    """Hook environment additions for one supervised hook run. Every field
    is also present plainly (CODIC_EPOCH etc.) so a hook need not decode
    the blob; the blob + signature is what the gate verifies."""
    payload = build(state, ticket=ticket, resource=resource, issuer=issuer)
    blob = base64.b64encode(_canonical(payload)).decode()
    quar = {k: payload[k] for k in ("ticket_quarantined", "resource_phase",
                                    "drained", "drain_by", "drain_reason")}
    return {"CODIC_HANDOFF": blob,
            "CODIC_HANDOFF_SIG": sign(key, payload),
            "CODIC_TICKET": payload["ticket"],
            "CODIC_EPOCH": str(payload["epoch"]),
            "CODIC_RESOURCE": payload["resource"],
            "CODIC_ISSUER": payload["issuer"],
            "CODIC_QUARANTINE": json.dumps(quar, sort_keys=True)}


def verify(f, handoff_b64: str, sig: str, state=None):
    """(ok, reason, payload). Checks run against the journal-replayed state,
    never a cached mirror; every refusal names its reason."""
    try:
        payload = json.loads(base64.b64decode(handoff_b64 or "", validate=True))
        assert isinstance(payload, dict) and set(payload) == set(FIELDS)
    except Exception:
        return False, "malformed", {}
    try:
        key = bytes.fromhex(f.handoff_key_path.read_text().strip())
    except Exception:
        return False, "no-key", payload
    if not hmac.compare_digest(sign(key, payload), (sig or "").strip()):
        return False, "signature", payload
    tid = str(payload.get("ticket") or "")
    if not tid:
        return False, "no-ticket", payload
    if state is None:
        from codic.controller import Controller      # lazy: cli imports both
        state = Controller(f).state()
    t = state.tickets.get(tid)
    if t is None:
        return False, "unknown-ticket", payload
    ep, cur = int(payload.get("epoch") or 0), int(t.lease_epoch)
    if ep != cur:
        return False, ("stale-epoch" if ep < cur else "future-epoch"), payload
    if bool(payload.get("ticket_quarantined")) != bool(t.quarantined):
        return False, "quarantine-drift", payload
    e = state.resource_ledger.get(str(payload.get("resource") or "")) or {}
    phase = str(e.get("phase", "free"))
    if phase in res_mod.FENCED and str(payload.get("resource_phase") or "") \
            not in res_mod.FENCED:
        return False, "fenced-since-issue", payload
    if bool(e.get("drained")) != bool(payload.get("drained")):
        return False, "drain-drift", payload
    return True, "ok", payload


def admission(state, resource: str) -> dict:
    """Authoritative, read-only admission view of one resource: the live
    ledger phase plus drain metadata, every holder's ticket with its lease
    epoch and quarantine, and the admit decision. Consumers fail closed:
    this function only ever says admit/deny from real state - the UNKNOWN
    case (journal unreadable) is the CALLER's exit code 2, see the CLI."""
    e = state.resource_ledger.get(str(resource)) or {}
    holders = []
    for sess, tid in sorted((e.get("holders") or {}).items()):
        t = state.tickets.get(str(tid))
        holders.append({"session": sess, "ticket": str(tid),
                        "lease_epoch": int(t.lease_epoch) if t else None,
                        "quarantined": bool(t is not None and t.quarantined)})
    phase = str(e.get("phase", "free"))
    drained = bool(e.get("drained"))
    deny = ""
    if drained:
        deny = (f"admission suspended by {e.get('drain_by') or 'maintainer'}"
                f"{': ' + str(e.get('drain_reason')) if e.get('drain_reason') else ''}")
    elif phase in res_mod.FENCED:
        deny = f"resource fenced: {phase}" + (
            f" ({e.get('reason')})" if e.get("reason") else "")
    return {"resource": str(resource),
            "phase": phase,
            "drained": drained,
            "drain_by": str(e.get("drain_by", "")),
            "drain_reason": str(e.get("drain_reason", "")),
            "quarantined": phase == res_mod.QUARANTINED,
            "holders": holders,
            "admit": not deny,
            "reason": deny or "admit"}
