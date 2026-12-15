#!/usr/bin/env python3
"""Claim-time scope arbitration ends the proposed-scope deadlock (#259).

PA ruling (2026-12-13): DECLARED scope is NOT an actively held
reservation; unclaimed proposed tickets must not mutually prevent first
admission. The correction must preserve:
  1. atomic, deterministic claim-time scope arbitration;
  2. exclusive ownership of conflicting ACTIVE write scopes;
  3. necessary reservations through review, correction and integration;
  4. automatic reconsideration of blocked tickets when reservations clear;
  5. protection against conflicting simultaneous claims, stale
     reservations and starvation.

Reproduces the actual fleet deadlock: five proposed tickets
(T18/T19/T21/T23/T28) mutually declaring native/operation-manifest.json
(T23 also tests/provenance.rs; T19/T28 both src/model/q38fn/generate.rs),
each parked `blocked_reservation` against the other four declared
contracts. Under the old semantics the recheck counted proposed
declarations as holdings, so nothing could ever clear and the first
claim was unreachable.

Run: python3 tests/test_claim_arbitration_259.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import planning  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w-a"}
ARCH = {"role": "architect", "id": "arch-1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "a1"}
MERGE = {"role": "integrator", "id": "int-1"}

MANIFEST = "native/operation-manifest.json"
# the fleet's five tickets, contracts as declared (untouched)
TICKETS = {
    "T18": [MANIFEST],
    "T19": [MANIFEST, "src/model/q38fn/generate.rs"],
    "T21": [MANIFEST],
    "T23": [MANIFEST, "tests/provenance.rs"],
    "T28": [MANIFEST, "src/model/q38fn/generate.rs"],
}

CAP = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
[models.rev]
family = "r"
provider = "p"
cost = "free"
[models.app]
family = "a"
provider = "p"
cost = "free"
[roles.implementer]
models = ["cheap"]
[roles.architect]
models = ["cheap"]
[roles.reviewer]
models = ["rev"]
independent_of = ["implementer"]
[roles.approver]
models = ["app"]
independent_of = ["implementer", "reviewer"]
[roles.integrator]
models = ["cheap"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""

FAILURES: list[str] = []


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-259-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  ERR  {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def rig(tmp, *, parked=True):
    """Five tickets, contracts untouched (the fleet posture: no
    amendments, no ledger manipulation), each parked
    blocked_reservation exactly as the incident recorded."""
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    c = Controller(f)
    assert c.capacity.qualification_enforced, "architect configured => gate on"
    for tid, files in TICKETS.items():
        c.add_ticket(f"add-{tid}", tid, title=f"M1 {tid}", role="implementer",
                     question=f"do {tid}?", acceptance="gates green",
                     files=list(files), deps=[], actor=MAINT)
    if parked:
        for tid in TICKETS:
            c.ticket_qualify(f"q-{tid}", tid, by="arch-1",
                             outcome="blocked_reservation",
                             reason=f"scope held by the other four proposed "
                                    f"tickets' declared contracts",
                             actor=ARCH)
    return f, c


def qualify_all(c):
    """What the architect records once the recheck clears the park."""
    for tid in TICKETS:
        c.ticket_qualify(f"qr-{tid}", tid, by="arch-1", outcome="qualified",
                         actor=ARCH)


def claim(c, tid, worker=None, op=None):
    w = worker or f"w-{tid.lower()}"
    return c.claim(op or f"cl-{tid}", tid, worker=w, actor=IMPL,
                   session=f"sess-{tid}").result["lease_epoch"]


# -- the deadlock itself -----------------------------------------------------------

def t_five_way_park_still_counts_declarations_broadly(tmp):
    # The OLD conflict semantics, kept for scope_request-style questions:
    # every pair of the five sees the others. This is what made the
    # recheck unreachable; the fix is what the RECHECK consults.
    f, c = rig(tmp)
    state = c.state()
    for tid in TICKETS:
        hit = planning.reservation_conflict(
            state, list(TICKETS[tid]), exclude=tid)   # broad (old)
        assert hit and hit[0] in TICKETS and hit[0] != tid
        # ...and every one of the five is still parked:
        assert planning.qualification_block(state.get(tid))


def t_recheck_clears_the_five_way_park(tmp):
    """(0) The ruling: mutual proposed declarations are no holdings.
    Every parked ticket's blocked_reservation requalifies immediately."""
    f, c = rig(tmp)
    state = c.state()
    for tid in TICKETS:
        assert planning.qual_requalify(state, state.get(tid)), tid


# -- the ruling's regression duty --------------------------------------------------

def t_a_first_claim_succeeds(tmp):
    f, c = rig(tmp)
    state = c.state()
    for tid in TICKETS:
        assert planning.qual_requalify(state, state.get(tid))
    qualify_all(c)
    epoch = claim(c, "T18")           # (a) one eligible ticket claims
    t = c.state().get("T18")
    assert t.status == "implementing" and t.lease_epoch == epoch


def t_b_conflicts_stay_blocked_while_active(tmp):
    """(b) While T18's reservation is ACTIVE the overlapping tickets are
    refused at claim, with the holder named - through review, approval
    and merge (invariant 3), not just during implementation."""
    f, c = rig(tmp)
    qualify_all(c)
    epoch = claim(c, "T18")
    for tid in ("T19", "T21", "T23", "T28"):
        try:
            claim(c, tid)
            raise AssertionError(f"{tid} claimed over an active holder")
        except Rejection as e:
            assert "T18" in str(e), (tid, e)
    # submit: the reservation is held through the review rounds too
    c.submit("sb-T18", "T18", worker="w-t18", lease_epoch=epoch,
             commit="c" * 40, evidence="run log: gates green\n", actor=IMPL)
    assert c.state().get("T18").status == "review_ready"
    try:
        claim(c, "T21")
        raise AssertionError("review-state holder did not block")
    except Rejection as e:
        assert "T18" in str(e), e
    c.verdict("vd-T18", "T18", reviewer="r1", decision="accept", findings=[],
              review_of="c" * 40,
              model_id="rev", actor=REV)
    c.approve("ap-T18", "T18", approver="a1", decision="accept", findings=[],
              review_of="c" * 40,
              model_id="app", actor=APP)
    assert c.state().get("T18").status == "merge_ready"
    try:
        claim(c, "T21")
        raise AssertionError("pending-integration holder did not block")
    except Rejection as e:
        assert "T18" in str(e), e


def t_c_release_progresses_the_next_ticket(tmp):
    """(c) Automatic reconsideration on release, two ways: a repair
    requeue frees the scope for the next ticket, and a completed
    integration does the same after the full lifecycle."""
    f, c = rig(tmp)
    qualify_all(c)
    epoch = claim(c, "T18")
    try:
        claim(c, "T21")
        raise AssertionError("active holder did not block")
    except Rejection:
        pass
    # repair requeue releases (#259: proposed tickets hold nothing)
    c.attempt_fail("af-T18", "T18", worker="w-t18", lease_epoch=epoch,
                   reason="infra", actor=IMPL)
    assert c.state().get("T18").status == "proposed"
    claim(c, "T21")                       # next ticket proceeds automatically
    assert c.state().get("T21").status == "implementing"
    # and the released ticket is now correctly blocked AGAIN with the NEW
    # active holder named: ownership moved, nothing leaked
    hit = planning.reservation_conflict(
        c.state(), list(TICKETS["T18"]), exclude="T18", active_only=True)
    assert hit and hit[0] == "T21", hit
    assert not planning.qual_requalify(c.state(), c.state().get("T18"))
    try:
        claim(c, "T18", op="cl-T18-retry")
        raise AssertionError("T18 reclaimed over active T21")
    except Rejection as e:
        assert "T21" in str(e), e


def t_completed_release_frees_the_manifest(tmp):
    f, c = rig(tmp)
    qualify_all(c)
    epoch = claim(c, "T18")
    c.submit("sb-T18", "T18", worker="w-t18", lease_epoch=epoch,
             commit="d" * 40, evidence="gates green\n", actor=IMPL)
    c.verdict("vd-T18", "T18", reviewer="r1", decision="accept", findings=[],
              review_of="d" * 40,
              model_id="rev", actor=REV)
    c.approve("ap-T18", "T18", approver="a1", decision="accept", findings=[],
              review_of="d" * 40,
              model_id="app", actor=APP)
    c.merge_start("ms-T18", "T18", actor=MERGE)
    c.merge_verified("mv-T18", "T18", commit="d" * 40, merge_commit="e" * 40,
                     base="b" * 40, evidence="target verified", actor=MERGE)
    c.merge_complete("mc-T18", "T18", merge_commit="e" * 40, actor=MERGE)
    assert c.state().get("T18").status == "done"
    claim(c, "T19")                       # done releases: next M1 ticket runs
    assert c.state().get("T19").status == "implementing"
    # T28 (generate.rs also declared by active T19) stays refused
    try:
        claim(c, "T28")
        raise AssertionError("T28 claimed over active T19")
    except Rejection as e:
        assert "T19" in str(e), e
    # T23 conflicts only with T19 via the manifest -> also refused, named
    try:
        claim(c, "T23")
        raise AssertionError("T23 claimed over active T19")
    except Rejection as e:
        assert "T19" in str(e), e


# -- surfaces ------------------------------------------------------------------------

def t_dispatch_gate_names_the_holder(tmp):
    """The runner surfaces the same block BEFORE dispatching, so the
    blocked ticket costs a note, not a claim each tick (anti-starvation
    surface)."""
    f, c = rig(tmp)
    qualify_all(c)
    claim(c, "T18")
    r = Runner(c, object(), cwd=str(f.repo))
    note = r._scope_hold(c.state().get("T21"), c.state())
    assert "T18" in note and "held" in note, note
    assert r._scope_hold(c.state().get("T23"), c.state()) == "" or \
        "T18" in r._scope_hold(c.state().get("T23"), c.state())


def t_scope_show_check_reports_a_claim_race(tmp):
    """The architect advisory distinguishes the two: an active hold blocks
    by name; a path merely declared by unclaimed peers is a claim race.
    (A path the ticket itself declares answers 'already held' - that is
    the scope-request question, not this one.)"""
    f, c = rig(tmp)
    c.add_ticket("add-PROV", "PROV", title="provenance only",
                 role="implementer", question="q?", acceptance="a?",
                 files=["tests/provenance.rs"], deps=[], actor=MAINT)
    c.ticket_qualify("q-PROV", "PROV", by="arch-1", outcome="qualified",
                     actor=ARCH)
    cli = [sys.executable, str(REPO / "bin" / "codic"), "--codic", str(f.root)]

    def check_out(tid):
        p = subprocess.run(cli + ["scope", "show", tid, "--check", MANIFEST],
                           capture_output=True, text=True)
        return json.loads(p.stdout)

    out = check_out("PROV")
    got = out["check"][MANIFEST]
    assert "first claim wins" in got, got
    for tid in ("T18", "T19", "T21", "T23", "T28"):
        assert tid in got, got
    qualify_all(c)
    claim(c, "T18")
    out = check_out("PROV")
    got = out["check"][MANIFEST]
    assert isinstance(got, dict) and got["blocked_by"] == "T18", got


def t_non_overlapping_claim_never_arbitrated(tmp):
    # Invariant: arbitration only fires on real overlap. T23's second
    # path is nobody else's; a ticket declaring only that path claims
    # while T18 holds the manifest.
    f, c = rig(tmp)
    c.add_ticket("add-PROV", "PROV", title="provenance only",
                 role="implementer", question="q?", acceptance="a?",
                 files=["tests/provenance.rs"], deps=[], actor=MAINT)
    c.ticket_qualify("q-PROV", "PROV", by="arch-1", outcome="qualified",
                     actor=ARCH)
    qualify_all(c)
    claim(c, "T18")
    claim(c, "PROV")
    assert c.state().get("PROV").status == "implementing"


def t_holds_reservation_statuses(tmp):
    from codic import model
    for status in ("implementing", "review_ready", "approval_ready",
                   "merge_ready", "merging", "integration_conflict"):
        t = model.Ticket(id="x", title="x", role="implementer", priority=0,
                         contract={"files": ["p"]}, contract_digest="d",
                         status=status)
        assert planning.holds_reservation(t), status
    for status in ("proposed", "done", "cancelled"):
        t = model.Ticket(id="x", title="x", role="implementer", priority=0,
                         contract={"files": ["p"]}, contract_digest="d",
                         status=status)
        assert not planning.holds_reservation(t), status


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_") and callable(fn):
            check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for x in FAILURES:
            print(f"  {x}")
        sys.exit(1)
    print("all passed")
