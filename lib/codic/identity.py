"""codic.identity — launch-issued actor identity tokens (policy-authority.md).

The documented trust boundary (core-fleet-interface.md §3): `--actor`/`--role`
arguments are self-asserted, and same-OS-account separation makes no security
claim. The token narrows that gap for launched agents: Fleet issues a signed
token at launch, bound to one actor identity, ticket, and lease epoch, and
the agent acts through the token instead of a self-asserted identity. An
implementer pane holding its token still cannot act as reviewer or
maintainer, because it holds no such token and cannot forge one (the signing
key lives in the private state directory, 0700/0600).

This is an HMAC over a canonical payload with an expiry, not a PKI. It is a
guardrail inside the documented OS-account boundary, not a replacement for
separate accounts.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timedelta, timezone

UTC = "%Y-%m-%dT%H:%M:%SZ"
DEFAULT_TTL_S = 24 * 3600


class TokenError(Exception):
    pass


def key_path(f) -> "os.PathLike":
    return f.root / "launch.key"


def ensure_key(f) -> bytes:
    """Create the per-project signing key on first use, mode 0600."""
    p = key_path(f)
    if p.exists():
        return p.read_bytes()
    key = secrets.token_bytes(32)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_bytes(key)
    os.chmod(tmp, 0o600)
    tmp.rename(p)
    return key


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def issue(f, *, actor_id: str, role: str, ticket: str, epoch: int,
          session: str = "", ttl_s: int = DEFAULT_TTL_S) -> str:
    """Bind an identity to one ticket attempt. Fleet calls this at launch."""
    key = ensure_key(f)
    now = datetime.now(timezone.utc)
    payload = {"id": str(actor_id), "role": str(role), "ticket": str(ticket),
               "epoch": int(epoch), "session": str(session or ""),
               "iat": now.strftime(UTC),
               "exp": (now + timedelta(seconds=int(ttl_s))).strftime(UTC)}
    body = _b64(json.dumps(payload, sort_keys=True).encode())
    sig = _b64(hmac.new(key, body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify(f, token: str, *, ticket: str = "", ttl_check: bool = True) -> dict:
    """Return the bound actor {role, id} plus binding context, or raise.

    A token bound to another ticket never authenticates on this one; that
    is what stops one ticket's agent from acting on another's behalf.
    Verification never creates the key: only issue() (the Fleet side)
    does, so a CLI caller cannot bootstrap its own signing authority.
    """
    p = key_path(f)
    if not p.exists():
        raise TokenError("no launch key exists; no launch has issued a token")
    key = p.read_bytes()
    try:
        body, sig = str(token).rsplit(".", 1)
        want = _b64(hmac.new(key, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(want, sig):
            raise TokenError("launch token signature does not verify")
        payload = json.loads(_unb64(body))
    except TokenError:
        raise
    except Exception:  # noqa: BLE001
        raise TokenError("launch token is malformed")
    if ttl_check:
        try:
            exp = datetime.strptime(str(payload["exp"]), UTC).replace(
                tzinfo=timezone.utc)
        except Exception:  # noqa: BLE001
            raise TokenError("launch token has no valid expiry")
        if datetime.now(timezone.utc) > exp:
            raise TokenError(f"launch token expired at {payload['exp']}")
    if ticket and str(payload.get("ticket", "")) != str(ticket):
        raise TokenError(
            f"launch token is bound to ticket {payload.get('ticket')!r}, "
            f"not {ticket!r}")
    return {"role": str(payload.get("role", "")),
            "id": str(payload.get("id", "")),
            "ticket": str(payload.get("ticket", "")),
            "epoch": int(payload.get("epoch", 0) or 0),
            "session": str(payload.get("session", ""))}
