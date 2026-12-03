"""codic.objectives — objective progress derived from accepted work (SPEC 8).

Objective advancement is DERIVED from tickets that are done (accepted and
integrated), never from a reviewer remembering a flag and never from a stored
counter that can drift. A ticket counts toward its objective exactly once
because a ticket is either done or it is not, so advancement is idempotent
under replay and under repeated reconciliation.

An objective is either declared in objectives.toml or discovered implicitly
from tickets that carry an `objective` id. Stagnation is reported when an
objective is unmet and no linked work is active or eligible — i.e. the only
remaining work is blocked, held, quarantined or missing, which genuinely needs
a maintainer. Resource waits and active work are NOT stagnation.
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ACTIVE = ("implementing", "review_ready", "approval_ready", "merge_ready", "merging")


class ObjectiveError(Exception):
    pass


@dataclass
class Objective:
    id: str
    title: str = ""
    tickets: list = field(default_factory=list)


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
        out.append(Objective(id=str(o["id"]), title=str(o.get("title", "")),
                             tickets=[str(t) for t in o.get("tickets", [])]))
    return out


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
        if t.id not in o.tickets:
            o.tickets.append(t.id)
    return [by_id[k] for k in sorted(by_id)]


def progress(state, obj: Objective) -> dict:
    from . import model
    total = len(obj.tickets)
    done, active, eligible, missing = [], [], [], []
    for tid in obj.tickets:
        t = state.get(tid)
        if t is None:
            missing.append(tid)
            continue
        if t.status == "done":
            done.append(tid)
        elif t.status in ACTIVE:
            active.append(tid)
        elif model.is_ready(state, t):
            eligible.append(tid)
    remaining = total - len(done)
    met = total > 0 and remaining == 0
    # stagnant: unmet, nothing in flight, nothing claimable — the remaining
    # work is blocked/held/quarantined/missing and needs a maintainer
    stagnant = (not met) and not active and not eligible and remaining > 0
    return {"id": obj.id, "title": obj.title, "total": total,
            "done": sorted(done), "remaining": remaining, "met": met,
            "active": sorted(active), "eligible": sorted(eligible),
            "missing": sorted(missing), "stagnant": stagnant}


def report(state, declared: list[Objective]) -> list[dict]:
    return [progress(state, o) for o in discover(state, declared)]
