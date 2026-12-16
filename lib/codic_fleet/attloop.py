"""codic_fleet.attloop — repeated-failure dispatch policy (moved out of Core).

The consecutive attempt-failure chain is a durable, journal-derived fact:
Ticket.fail_chain folds from attempt.fail / attempt.chain_clear events in
Core (issue #158). What Core does NOT carry is the policy: how many failures
pause dispatch, and what human decision the pause raises. That is execution
policy and lives here.

A loop is bounded per contract digest: an amendment re-opens attempts, and a
maintainer `attempts clear` records a durable re-arm. The runner consults
blocked() before claiming; blockers surfaces the paused ticket as one high
decision instead of a quota-burning loop.
"""
from __future__ import annotations

LOOP_LIMIT = 3      # consecutive attempt failures before dispatch pauses


def blocked(t) -> dict | None:
    """The pause note for ticket `t`, or None when dispatch may proceed.

    A pause applies only while the contract digest is unchanged: an
    amendment re-opens attempts (issue #185 - the decision text promised
    this, the code did not deliver it, and amended tickets stayed silently
    paused because the next bump that would reset the count could never
    happen while dispatch was blocked)."""
    note = getattr(t, "fail_chain", None) or {}
    if int(note.get("count") or 0) < LOOP_LIMIT:
        return None
    if note.get("digest") and getattr(t, "contract_digest", "") and \
            note["digest"] != t.contract_digest:
        return None
    return note


def attempt_loop_blocker(state, *, capacity, policy) -> list:
    """Fleet's blocker for a paused ticket, registered on codic.blockers.EXTRA
    at composition. Issue #158: repeated attempt failures on an unchanged
    contract (protocol loops, correctly-refused unsatisfiable acceptance)
    stop being quota burn: dispatch is paused and the repeated reason
    becomes a human decision."""
    from codic import blockers
    out = []
    for t in state.tickets.values():
        al = blocked(t)
        if al and t.status == "proposed":
            out.append(blockers._condition(
                "attempt_loop", f"ticket {t.id}", "high",
                f"{int(al['count'])} consecutive attempt failures on the "
                f"same contract; dispatch paused; last reason: "
                f"{al.get('reason', '')}",
                tickets=[t.id],
                evidence={"consecutive": int(al["count"]),
                          "contract_digest": al.get("digest", ""),
                          "last_reason": al.get("reason", ""),
                          "at": al.get("at", "")},
                actions=[{"label": "amend the contract (a new digest "
                                   "re-opens attempts)",
                          "command": f"codic ticket amend {t.id} "
                                     f"--question \"...\""},
                         {"label": "or clear the counter to retry unchanged",
                          "command": f"codic attempts clear {t.id}"}],
                seed={"at": al.get("at", "")}))
    return out
