"""codic.budgets — the monetary spend-cap ledger (SPEC M4).

A cap ([budget.caps.<name>] in policy.toml) is a bounded, auditable,
revocable ceiling on metered work: limit_usd and/or limit_tokens, scoped to
ticket, profile and models, over a window. Every metered claim that matches
an open cap reserves its estimated cost against the window instance and is
released when the claim does; recorded spend (session-reported or maintainer
recorded) accumulates against the same instance. When a limit is crossed the
instance is exhausted and the runner enforces the cap's on_exhaustion action.

Entries snapshot their limits at creation so a later policy edit never
rewrites open history; the journal remains the only authority, this ledger
is the deterministic fold of it.
"""
from __future__ import annotations


def entry(ledger: dict, key: str) -> dict:
    e = ledger.get(key)
    if e is None:
        e = {"ticket": "", "cap": "", "window": "assignment",
             "limit_usd": 0.0, "limit_tokens": 0, "on_exhaustion": "stop",
             "spent_usd": 0.0, "spent_tokens": 0, "reserved_usd": 0.0,
             "reported_usd": 0.0, "reported_tokens": 0,
             "closed": False, "exhausted": False}
        ledger[key] = e
    return e


def instance_key(name: str, window: str, tid: str, epoch: int, today: str) -> str:
    if window == "ticket":
        return f"{name}|{tid}"
    if window == "day":
        return f"{name}|{today}"
    return f"{name}|{tid}|a{epoch}"   # assignment: one instance per claim


def reserve(ledger: dict, locks: dict, tid: str) -> None:
    """Record a claim's reservations (payload of ticket.claim)."""
    for name, lk in locks.items():
        e = entry(ledger, lk["key"])
        e["ticket"] = str(tid)
        e["cap"] = name
        e["window"] = lk.get("window", "assignment")
        e["limit_usd"] = float(lk.get("limit_usd", 0) or 0)
        e["limit_tokens"] = int(lk.get("limit_tokens", 0) or 0)
        e["on_exhaustion"] = lk.get("on_exhaustion", "stop")
        e["reserved_usd"] += float(lk.get("est", 0) or 0)


def release(ledger: dict, locks: dict) -> None:
    """Free a finished claim's reservations. An assignment-window instance
    closes with the claim; ticket/day instances stay open until exhausted or
    the policy removes them."""
    for lk in locks.values():
        e = ledger.get(str(lk.get("key", "")))
        if not e:
            continue
        e["reserved_usd"] = max(0.0, e["reserved_usd"] - float(lk.get("est", 0) or 0))
        if e.get("window") == "assignment":
            e["closed"] = True


def spend(ledger: dict, key: str, usd: float, tokens: int,
          report_usd=None, report_tokens=None) -> dict:
    """Add recorded spend and re-check the snapshot limits."""
    e = entry(ledger, key)
    e["spent_usd"] = round(e["spent_usd"] + float(usd or 0), 10)
    e["spent_tokens"] += int(tokens or 0)
    # absolute progress markers for the automatic cost reader (deltas are
    # computed against these; manual spend advances them too so a reader
    # never double-counts maintainer-recorded amounts)
    if report_usd is not None:
        e["reported_usd"] = max(e["reported_usd"], float(report_usd))
    else:
        e["reported_usd"] += float(usd or 0)
    if report_tokens is not None:
        e["reported_tokens"] = max(e["reported_tokens"], int(report_tokens))
    else:
        e["reported_tokens"] += int(tokens or 0)
    if (e["limit_usd"] and e["spent_usd"] >= e["limit_usd"]) or \
            (e["limit_tokens"] and e["spent_tokens"] >= e["limit_tokens"]):
        e["exhausted"] = True
    return e
