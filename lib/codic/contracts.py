"""codic.contracts — immutable contract identity.

A ticket contract (question, acceptance, files, deps, role) is content-
addressed by a canonical-JSON sha256. The digest is the identity a claim
pins and a verdict binds to; the contract body is stored once, immutably,
under contracts/<id>/<digest>.json and referenced by that digest. Evidence
is likewise referenced by digest, never by mutable path.
"""
from __future__ import annotations

import json
from pathlib import Path

from .fs import sha256_bytes

# Fields that define the contract a worker is held to. Changing any of these
# changes the digest, which invalidates pinned claims and prior verdicts.
# Labels deliberately stay outside this projection: they are display and
# search metadata, not work substance, so relabeling changes no identity.
CONTRACT_KEYS = ("question", "acceptance", "files", "role")
# Acceptance gates carry the evidence question too: a different command list or
# scope must invalidate the gate. Old tickets have no `kind`, so their digests
# and journals are unchanged.
GATE_KEYS = ("kind", "gate_for", "scope_digest", "spec", "commands",
             "attempt", "acceptance_timeout")


def canonical(contract: dict) -> str:
    keys = CONTRACT_KEYS
    if str(contract.get("kind", "")) == "acceptance":
        keys = CONTRACT_KEYS + GATE_KEYS
    proj = {}
    for k in keys:
        v = contract.get(k)
        proj[k] = (list(v) if k == "commands" and isinstance(v, list)
                   else (sorted(v) if isinstance(v, list) else v))
    return json.dumps(proj, sort_keys=True, separators=(",", ":"))


def digest(contract: dict) -> str:
    return sha256_bytes(canonical(contract).encode())


# #269: the substantive core - everything the qualification judges (the
# digest projection minus the question text) plus the execution
# requirements. A procedural amendment (evidence pointers, timing
# discipline: guidance that changes no obligation) must leave this
# projection byte-identical; anything touching acceptance, scope, role,
# kind, gate definition, or resources is substantive and takes the
# invalidation path. Normalizations (missing == empty/false) keep old
# journals and freshly built contracts comparable.
def core_canonical(contract: dict) -> str:
    proj: dict = {}
    for k in ("acceptance", "files", "role"):
        v = contract.get(k)
        proj[k] = sorted(v) if isinstance(v, list) else v
    proj["resources"] = sorted(str(x) for x in (contract.get("resources") or []))
    proj["requires_device"] = bool(contract.get("requires_device"))
    proj["evidence_only"] = bool(contract.get("evidence_only"))
    proj["kind"] = str(contract.get("kind") or "")
    proj["workload"] = str(contract.get("workload") or "")
    proj["workload_timeout"] = int(contract.get("workload_timeout") or 0)
    if str(contract.get("kind", "")) == "acceptance":
        for k in GATE_KEYS:
            v = contract.get(k)
            proj[k] = (list(v) if k == "commands" and isinstance(v, list)
                       else (sorted(v) if isinstance(v, list) else v))
    return json.dumps(proj, sort_keys=True, separators=(",", ":"))


def core_digest(contract: dict) -> str:
    return sha256_bytes(core_canonical(contract).encode())


def store(root_contracts: Path, ticket_id: str, contract: dict) -> str:
    """Persist the contract body; return its digest.

    #210: the digest projects only the identity fields (question,
    acceptance, files, role), so an amendment that changes only an
    execution requirement (resources) re-hashes to the same digest.
    The body must still follow the latest revision: skipping the write
    because the digest path exists left the stored contract silently
    stale while the journal carried the new one."""
    d = digest(contract)
    path = root_contracts / str(ticket_id) / f"{d}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(contract, sort_keys=True, indent=1) + "\n"
    try:
        stale = path.read_text() != body
    except OSError:
        stale = True
    if stale:
        path.write_text(body)
    return d
