"""codic.objectives — milestone/project acceptance from evidence (SPEC 8).

Objective advancement is DERIVED, never a stored counter. A linked ticket that
is `done` is necessary but not sufficient: an objective that declares
`acceptance` is met only when an independent acceptance gate at the current
scope is accepted. A project objective additionally depends on its milestones.

A gate is an ordinary journal ticket (`kind="acceptance"`, `gate_for=<id>`) so
it is visible, scheduled, evidenced and auditable like other work. It is
excluded from the objective's ticket counts. A cancelled linked ticket is
retired (#280): reported under `cancelled`, excluded from progress
accounting and gate deps, but kept in linked history and the scope
digest. The controller creates at most one
gate per boundary; a failed gate is not recreated for the same scope, which
prevents reassessment loops. Corrective work changes the scope digest and
therefore permits a new gate after that work integrates.

`scope_digest` covers the linked ticket contracts, the objective's acceptance
commands/spec/role, and the accepted gates of its dependencies. Any change that
could alter the product or the acceptance question invalidates prior approval.
"""
from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import model
from .fs import sha256_bytes

ACTIVE = ("implementing", "review_ready", "approval_ready", "merge_ready", "merging")
OPEN = ("proposed", "implementing", "review_ready", "approval_ready",
        "merge_ready", "merging")


class ObjectiveError(Exception):
    pass


@dataclass
class Objective:
    id: str
    title: str = ""
    tickets: list = field(default_factory=list)
    kind: str = "milestone"                 # milestone | project
    acceptance: list = field(default_factory=list)   # bounded shell commands
    resources: list = field(default_factory=list)    # acceptance resource needs
    deps: list = field(default_factory=list)         # objective ids (project)
    spec: str = ""                                   # path, relative to the repo
    spec_path: str = ""                              # resolved path, for content identity
    spec_digest: str = ""                            # content identity at load
    role: str = "integrator"                         # gate assessment role
    max_attempts: int = 3
    acceptance_timeout: int = 0                      # 0 = the integration bound


def _validate(o: Objective) -> None:
    if o.kind not in ("milestone", "project"):
        raise ObjectiveError(f"objective {o.id}: kind must be milestone or project")
    if o.max_attempts < 1:
        raise ObjectiveError(f"objective {o.id}: max_attempts must be >= 1")
    if o.acceptance_timeout < 0:
        raise ObjectiveError(f"objective {o.id}: acceptance_timeout must be >= 0")
    if not all(isinstance(c, str) and c.strip() for c in o.acceptance):
        raise ObjectiveError(f"objective {o.id}: acceptance must be non-empty commands")
    if o.kind == "project" and not o.acceptance:
        raise ObjectiveError(f"objective {o.id}: a project needs acceptance commands")
    if o.kind == "project" and not o.spec:
        raise ObjectiveError(f"objective {o.id}: a project needs a spec path")


def load(path: Path) -> list[Objective]:
    path = Path(path)
    if not path.exists():
        return []
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    out: list[Objective] = []
    for o in raw.get("objective", []):
        if "id" not in o:
            raise ObjectiveError("objective needs an id")
        acc = o.get("acceptance", [])
        if isinstance(acc, str):
            acc = [acc] if acc.strip() else []
        obj = Objective(
            id=str(o["id"]), title=str(o.get("title", "")),
            tickets=[str(t) for t in o.get("tickets", [])],
            kind=str(o.get("kind", "milestone")),
            acceptance=[str(c) for c in acc],
            resources=[str(r) for r in o.get("resources", [])],
            deps=[str(d) for d in o.get("deps", [])],
            spec=str(o.get("spec", "")),
            role=str(o.get("role", "integrator")),
            max_attempts=int(o.get("max_attempts", 3)),
            acceptance_timeout=int(o.get("acceptance_timeout", 0)))
        _validate(obj)
        if obj.spec:
            sp = Path(obj.spec)
            if not sp.is_absolute():
                sp = path.parent.parent / sp
            try:
                obj.spec_path = str(sp)
                obj.spec_digest = sha256_bytes(sp.read_bytes()) if sp.is_file() else ""
            except OSError:
                obj.spec_digest = ""
        out.append(obj)
    ids = {o.id for o in out}
    for o in out:
        missing = [d for d in o.deps if d not in ids]
        if missing:
            raise ObjectiveError(f"objective {o.id}: unknown deps {missing}")
    _check_cycles({o.id: o for o in out})
    return out


def _check_cycles(by_id: dict[str, Objective]) -> None:
    seen: set[str] = set()
    stack: set[str] = set()

    def visit(oid: str) -> None:
        if oid in stack:
            raise ObjectiveError(f"objective dependency cycle at {oid}")
        if oid in seen:
            return
        seen.add(oid)
        stack.add(oid)
        for d in by_id[oid].deps:
            if d in by_id:
                visit(d)
        stack.discard(oid)

    for oid in sorted(by_id):
        visit(oid)


def discover(state, declared: list[Objective]) -> list[Objective]:
    """Declared objectives plus any objective id that appears on a ticket but
    was not declared, so tagging a ticket always surfaces its objective."""
    by_id = {o.id: o for o in declared}
    for t in state.tickets.values():
        if not t.objective:
            continue
        o = by_id.get(t.objective)
        if o is None:
            o = Objective(id=t.objective, title=t.objective)
            by_id[t.objective] = o
        if t.id not in o.tickets and not is_gate(t):
            o.tickets.append(t.id)
    return [by_id[k] for k in sorted(by_id)]


def is_gate(t) -> bool:
    return str(t.contract.get("kind", "")) == "acceptance" and bool(
        t.contract.get("gate_for"))


def linked_tickets(state, obj: Objective) -> list:
    """Implementation/qualification tickets belonging to the objective, either
    by the ticket's objective field or by the declaration's tickets list. Gate
    tickets are excluded or a gate would count as its own milestone work."""
    by_id = {t.id: t for t in state.tickets.values()
             if not is_gate(t) and t.objective == obj.id}
    for tid in obj.tickets:
        t = state.get(tid)
        if t is not None and not is_gate(t):
            by_id[t.id] = t
    return [by_id[k] for k in sorted(by_id)]


def gates(state, obj: Objective) -> list:
    return sorted((t for t in state.tickets.values()
                   if is_gate(t) and str(t.contract.get("gate_for")) == obj.id),
                  key=lambda t: (t.created_seq, t.id))


def _accepted_gate(state, obj: Objective, by_id: dict[str, Objective] | None = None):
    cur = scope_digest(state, obj, by_id or {obj.id: obj})
    for t in reversed(gates(state, obj)):
        if t.status == "done" and t.contract.get("scope_digest") == cur:
            return t
    return None


def scope_digest(state, obj: Objective, by_id: dict[str, Objective] | None = None) -> str:
    """Content identity of the acceptance question at this instant."""
    by_id = by_id or {obj.id: obj}
    deps = []
    for d in obj.deps:
        dep = by_id.get(d)
        gate = _accepted_gate(state, dep, by_id) if dep is not None else None
        deps.append({"id": d,
                     "gate": (gate.contract.get("scope_digest", "")
                              if gate is not None else "")})
    spec_digest = obj.spec_digest
    if obj.spec:
        try:
            sp = Path(obj.spec_path or obj.spec)
            spec_digest = sha256_bytes(sp.read_bytes()) if sp.is_file() else ""
        except OSError:
            spec_digest = ""
    blob = {
        "objective": obj.id, "kind": obj.kind, "title": obj.title,
        "acceptance": list(obj.acceptance), "resources": list(obj.resources),
        "spec": obj.spec, "spec_digest": spec_digest, "role": obj.role,
        "max_attempts": obj.max_attempts, "deps": deps,
        "tickets": [{"id": t.id, "contract": t.contract_digest,
                     "deps": sorted(str(d) for d in t.deps)}
                    for t in sorted(linked_tickets(state, obj), key=lambda x: x.id)],
    }
    return sha256_bytes(json.dumps(blob, sort_keys=True,
                                   separators=(",", ":")).encode())


def _progress(state, obj: Objective, by_id: dict[str, Objective],
              memo: dict, stack: tuple) -> dict:
    if obj.id in memo:
        return memo[obj.id]
    if obj.id in stack:
        raise ObjectiveError(f"objective dependency cycle at {obj.id}")
    linked = linked_tickets(state, obj)
    # #280: a cancelled linked ticket is retired, not outstanding. Cancel
    # is terminal and maintainer-authored (superseded/consolidated work),
    # so counting it forever stranded the objective at all_done=false
    # with no supported untag path. Retired tickets stay in linked
    # history and in scope_digest (their contracts still bind the scope
    # identity), but they no longer count in progress accounting.
    live = [t for t in linked if t.status != "cancelled"]
    retired = [t for t in linked if t.status == "cancelled"]
    done, active, eligible, missing = [], [], [], []
    for t in live:
        if t.status == "done":
            done.append(t.id)
        elif t.status in ACTIVE:
            active.append(t.id)
        elif model.is_ready(state, t):
            eligible.append(t.id)
    # tickets named by the declaration but absent from the journal are missing
    for tid in obj.tickets:
        if state.get(tid) is None:
            missing.append(tid)
    total = len(live) + len(missing)
    remaining = total - len(done)
    all_done = not missing and total > 0 and remaining == 0
    if total == 0:
        all_done = True                     # a project may be represented by deps

    dep_progress = {}
    deps_met = True
    for d in obj.deps:
        dep = by_id.get(d)
        if dep is None:
            deps_met = False
            continue
        dp = _progress(state, dep, by_id, memo, stack + (obj.id,))
        dep_progress[d] = dp["met"]
        deps_met = deps_met and dp["met"]

    gs = gates(state, obj)
    cur = scope_digest(state, obj, by_id)
    accepted_gate = None
    for g in reversed(gs):
        if g.status == "done" and g.contract.get("scope_digest") == cur:
            accepted_gate = g
            break
    open_gate = next((g for g in reversed(gs) if g.status in OPEN), None)
    last = gs[-1] if gs else None
    gated = bool(obj.acceptance)
    # SPEC 8: successful delivery must not consume a lifetime allowance. The
    # bounded retry counts UNSUCCESSFUL gates at the acceptance question that
    # is actually being asked (the current scope); a new or restored scope is
    # a new question with a fresh budget.
    failed_here = [g for g in gs if g.status == "cancelled"
                   and g.contract.get("scope_digest") == cur]
    last_failed_same = bool(last is not None and last.status == "cancelled"
                            and last.contract.get("scope_digest") == cur)
    attempts_exhausted = len(failed_here) >= obj.max_attempts
    ready = (gated and all_done and deps_met and accepted_gate is None
             and open_gate is None and not last_failed_same
             and not attempts_exhausted)
    met = bool(all_done and deps_met and (accepted_gate is not None if gated else True)
               and (total > 0 or gated))
    stagnant = (not met and deps_met and not active and not eligible
                and open_gate is None and not ready)
    reason = ""
    if not deps_met:
        reason = "objective dependencies are not accepted"
    elif not all_done:
        reason = "linked tickets are not done"
    elif attempts_exhausted and not met:
        reason = (f"acceptance failed {len(failed_here)} times at this scope "
                  f"(max_attempts={obj.max_attempts}); amend criteria or add work")
    elif last_failed_same and not met:
        reason = "acceptance failed at this scope; corrective work is required"
    gate_info = None
    if last is not None:
        gate_info = {"id": last.id, "status": last.status,
                     "scope_digest": last.contract.get("scope_digest", ""),
                     "stale": last.contract.get("scope_digest") != cur,
                     "attempts": len(gs),
                     "findings": list(last.findings)[-3:]}
    out = {"id": obj.id, "title": obj.title, "kind": obj.kind,
           "total": total, "done": sorted(done),
           "cancelled": sorted(t.id for t in retired),
           "outstanding": sorted(t.id for t in live if t.status != "done"),
           "remaining": remaining,
           "met": met, "accepted": accepted_gate is not None,
           "gated": gated, "acceptance": list(obj.acceptance),
           "spec": obj.spec, "deps": list(obj.deps), "deps_met": deps_met,
           "dep_progress": dep_progress,
           "active": sorted(active), "eligible": sorted(eligible),
           "missing": sorted(missing), "all_done": all_done,
           "attempts": len(failed_here), "max_attempts": obj.max_attempts,
           "gate_count": len(gs),
           "ready": ready, "open_gate": open_gate.id if open_gate else None,
           "gate": gate_info, "scope_digest": cur, "blocked_reason": reason,
           "stagnant": stagnant}
    memo[obj.id] = out
    return out


def progress(state, obj: Objective, by_id: dict[str, Objective] | None = None) -> dict:
    by_id = by_id or {obj.id: obj}
    return _progress(state, obj, by_id, {}, ())


def report(state, declared: list[Objective]) -> list[dict]:
    objs = discover(state, declared)
    by_id = {o.id: o for o in objs}
    memo: dict = {}
    return [_progress(state, o, by_id, memo, ()) for o in objs]


def gate_candidate(state, obj: Objective, prog: dict) -> dict | None:
    """The next acceptance gate at a real boundary, or None. Idempotent: the
    caller supplies a stable op id derived from the attempt number."""
    if not obj.acceptance or not prog["ready"]:
        return None
    # A MILESTONE objective with nothing delivered yet is not an acceptance
    # boundary: zero linked tickets means no implementation exists to
    # assess, and gating spends the retry budget - and for device-gated
    # projects, exclusive resources - on a question no work has earned.
    # all_done is vacuously true for total == 0 so a project objective can
    # be represented by its deps alone (or stand for the whole product);
    # project gating is unchanged.
    if obj.kind == "milestone" and not linked_tickets(state, obj):
        return None
    # Numbering follows the total gate history so ids are never reused; the
    # retry bound (prog["attempts"], failures at this scope) is separate.
    attempt = int(prog.get("gate_count", prog["attempts"])) + 1
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", obj.id).strip("-") or "objective"
    return {
        "id": f"gate-{safe}-{attempt}",
        "attempt": attempt,
        "scope_digest": prog["scope_digest"],
        "commands": list(obj.acceptance),
        "resources": list(obj.resources),
        "spec": obj.spec,
        "role": obj.role,
        "objective": obj.id,
        # #280: deps must be satisfiable; deps_done requires status done,
        # so a retired (cancelled) linked ticket would gate forever.
        "deps": [t.id for t in linked_tickets(state, obj)
                 if t.status != "cancelled"],
    }


def from_plan(raw: list[dict]) -> list[Objective]:
    out = []
    for o in raw or []:
        if not isinstance(o, dict) or not o.get("id"):
            raise ObjectiveError("planned objective needs an id")
        acc = o.get("acceptance", [])
        if isinstance(acc, str):
            acc = [acc]
        obj = Objective(id=str(o["id"]), title=str(o.get("title", "")),
                        tickets=[str(t) for t in o.get("tickets", [])],
                        kind=str(o.get("kind", "milestone")),
                        acceptance=[str(c) for c in acc],
                        resources=[str(r) for r in o.get("resources", [])],
                        deps=[str(d) for d in o.get("deps", [])],
                        spec=str(o.get("spec", "")),
                        role=str(o.get("role", "integrator")),
                        max_attempts=int(o.get("max_attempts", 3)),
                        acceptance_timeout=int(o.get("acceptance_timeout", 0)))
        _validate(obj)
        out.append(obj)
    by_id = {o.id: o for o in out}
    for o in out:
        missing = [d for d in o.deps if d not in by_id]
        if missing:
            raise ObjectiveError(f"objective {o.id}: unknown deps {missing}")
    _check_cycles(by_id)
    return out


def validate_ticket_refs(objs: list[Objective], known_ids) -> None:
    """#282: every declared ticket id must resolve to a ticket that exists
    in the journal or is added by the same proposal. A typo id ("23" for
    "T23") written through unchecked would surface only later as a
    permanent `missing` entry inflating the objective total, so plan
    application fails closed here, naming the objective and the unknown
    ids, before objectives.toml is written."""
    known = {str(k) for k in known_ids}
    bad = []
    for o in objs:
        unknown = [str(t) for t in o.tickets if str(t) not in known]
        if unknown:
            bad.append(f"objective {o.id} references unknown ticket(s) "
                       f"{unknown}")
    if bad:
        raise ObjectiveError(
            "; ".join(bad) + " (ids must exist in the journal or in this "
            "proposal's adds; fix the plan or create the tickets first)")


def _toml_str(s: str) -> str:
    return json.dumps(str(s))


def render(objs: list[Objective]) -> str:
    lines = ["# objectives.toml -- milestones and the project acceptance gate.",
             "# An objective with `acceptance` is met only when its independent",
             "# acceptance gate is accepted at the current scope.", ""]
    for o in objs:
        lines += ["[[objective]]", f"id = {_toml_str(o.id)}",
                  f"title = {_toml_str(o.title)}"]
        if o.tickets:
            lines.append("tickets = [" + ", ".join(_toml_str(t) for t in o.tickets) + "]")
        lines.append(f"kind = {_toml_str(o.kind)}")
        if o.acceptance:
            lines.append("acceptance = [" + ", ".join(_toml_str(c) for c in o.acceptance) + "]")
        if o.resources:
            lines.append("resources = [" + ", ".join(_toml_str(r) for r in o.resources) + "]")
        if o.deps:
            lines.append("deps = [" + ", ".join(_toml_str(d) for d in o.deps) + "]")
        if o.spec:
            lines.append(f"spec = {_toml_str(o.spec)}")
        if o.role:
            lines.append(f"role = {_toml_str(o.role)}")
        lines.append(f"max_attempts = {int(o.max_attempts)}")
        if o.acceptance_timeout:
            lines.append(f"acceptance_timeout = {int(o.acceptance_timeout)}")
        lines.append("")
    return "\n".join(lines)
