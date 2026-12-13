#!/usr/bin/env python3
"""#247 + #244: invalidation must actually invalidate.

#247 - a contract amendment records verdict_invalidated and re-runs the
review under the new digest, but the rejected-revision dedup still keyed on
the sha EVER: a revision rejected under the OLD digest could never be
resubmitted under the new one. Fleet T17 (revision 9308a701): a PA ruling
delivered through the contract channel sanctioned the rejected content,
every fresh attempt correctly settled the tree unchanged, and collect
refused the submit -> infra attempt.fail -> new claim -> infinite loop,
one full implementer session per cycle.

#244 - planning.qual_requalify called blocked_dependency mechanically
re-checkable via deps_done, which is VACUOUSLY true for an empty deps
list; `ticket qualify` exposed no way to name the blocker, so every
blocked_dependency without deps re-dispatched a full architect session
every ~5 min forever (fleet T53, T52).

Run: python3 tests/test_invalidation_loops_247_244.py
"""
from __future__ import annotations

import os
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

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
REV = {"role": "reviewer", "id": "test"}
APP = {"role": "approver", "id": "test"}
ARCH = {"role": "architect", "id": "arch"}
BIN = str(REPO / "bin" / "codic")

FAILURES: list[str] = []

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.i]
family = "mistral"
provider = "p"
cost = "free"
[models.r]
family = "qwen"
provider = "p"
cost = "free"
[models.a]
family = "llama"
provider = "p"
cost = "free"
[roles.implementer]
models = ["i"]
[roles.reviewer]
models = ["r"]
independent_of = ["implementer"]
[roles.approver]
models = ["a"]
independent_of = ["implementer", "reviewer"]
[harness]
idle_grace_secs = 0
correction_grace_secs = 0
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-247-"))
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


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    r = tmp / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    return f, Controller(f)


def add(c, tid, question, acceptance="true", deps=None, files=None):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question=question, acceptance=acceptance,
                 files=files or ["x.txt"],
                 deps=deps or [], actor=MAINT)


def claim(c, tid, n=1):
    cl = c.claim(f"cl-{tid}-{n}", tid, worker=f"w{tid}-{n}", actor=IMPL)
    return cl.result["lease_epoch"]


def _complete(c, tid, n=9):
    """Drive a ticket to done with fake shas (the controller does not
    validate git objects on this path; the gates are empty in CAP)."""
    ep = claim(c, tid, n)
    sha = f"{tid}-c1"
    c.submit(f"sub-{tid}-{n}", tid, worker=f"w{tid}-{n}", lease_epoch=ep,
             commit=sha, evidence="ev", actor=IMPL)
    c.verdict(f"vd-{tid}-{n}", tid, reviewer=f"r{n}", decision="accept",
              findings=[], review_of=sha, model_id="r", actor=REV)
    c.approve(f"ap-{tid}-{n}", tid, approver=f"a{n}", decision="accept",
              findings=[], review_of=sha, model_id="a", actor=APP)
    c.merge_start(f"ms-{tid}-{n}", tid, actor=MAINT)
    c.merge_complete(f"mc-{tid}-{n}", tid, merge_commit=sha, actor=MAINT)
    assert c.state().get(tid).status == "done", c.state().get(tid).status


def reject_cycle(c, tid, sha):
    """claim -> submit sha -> review reject. Returns after requeue."""
    ep = claim(c, tid)
    c.submit(f"sub-{tid}-{ep}", tid, worker=f"w{tid}-{ep}", lease_epoch=ep,
             commit=sha, evidence="ev first", actor=IMPL)
    c.verdict(f"vd-{tid}-{ep}", tid, reviewer="r1", decision="reject",
              findings=[{"note": "old-contract shape"}], review_of=sha,
              model_id="r", actor=REV)
    assert c.state().get(tid).status == "proposed"


# -- (a) same digest: the #154 refusal still stands -------------------------

def t_same_digest_still_refuses(tmp):
    f, c = rig(tmp)
    add(c, "T9", "old question")
    sha = "a" * 40
    reject_cycle(c, "T9", sha)
    ep2 = claim(c, "T9", 2)
    try:
        c.submit("sub-T9-2", "T9", worker="wT9-2", lease_epoch=ep2,
                 commit=sha, evidence="ev again", actor=IMPL)
        raise AssertionError("same-digest resubmit of a rejected revision "
                             "was accepted - #154 protection lost")
    except Rejection as e:
        assert "already-rejected" in str(e), e


# -- (b) digest-changing amendment unblocks the resubmit --------------------

def t_amendment_unblocks_resubmit(tmp):
    f, c = rig(tmp)
    add(c, "T9", "old question: refuse X")
    sha = "b" * 40
    reject_cycle(c, "T9", sha)
    # PA ruling through the contract channel: the new contract sanctions
    # exactly what the old-digest verdict rejected
    c.amend_ticket("am-T9", "T9", question="new question: accept X",
                   actor=MAINT)
    t = c.state().get("T9")
    assert t.status == "proposed", t.status
    ep2 = claim(c, "T9", 2)
    c.submit("sub-T9-2", "T9", worker="wT9-2", lease_epoch=ep2,
             commit=sha, evidence="ev under new contract", actor=IMPL)
    assert c.state().get("T9").status == "review_ready", \
        "ruling-sanctioned revision still deduped - the T17 deadlock lives"
    # the review reruns against the new digest and re-binds
    c.verdict("vd-T9-2", "T9", reviewer="r2", decision="accept", findings=[],
              review_of=sha, model_id="r", actor=REV)
    assert c.state().get("T9").status == "approval_ready"


# -- (c) non-invalidating amendment keeps the pointer -----------------------

def t_priority_only_amend_keeps_refusal(tmp):
    f, c = rig(tmp)
    add(c, "T9", "old question")
    sha = "c" * 40
    reject_cycle(c, "T9", sha)
    c.amend_ticket("am-T9-prio", "T9", priority=7, actor=MAINT)
    ep2 = claim(c, "T9", 2)
    try:
        c.submit("sub-T9-2", "T9", worker="wT9-2", lease_epoch=ep2,
                 commit=sha, evidence="ev", actor=IMPL)
        raise AssertionError("priority-only amendment dropped the verdict - "
                             "invalidation boundary widened past the ruling")
    except Rejection as e:
        assert "already-rejected" in str(e), e


# -- (d) empty-deps blocked_dependency parks instead of looping -------------

def t_vacuous_blocked_parks(tmp):
    f, c = rig(tmp)
    add(c, "T9", "needs another ticket first")
    c.ticket_qualify("q-T9", "T9", by="arch", outcome="blocked_dependency",
                     reason="needs the platform ticket to exist first",
                     actor=ARCH)
    st = c.state()
    t = st.get("T9")
    assert t.deps == [], t.deps
    assert planning.qual_requalify(st, t) is False, \
        "empty deps re-qualified - the forever-architect loop survives"
    # misplacement guards
    for outcome, deps in (("qualified", ["T-other"]), ("blocked_dependency",
                                                          ["T9"])):
        try:
            c.ticket_qualify(f"q-bad-{outcome}", "T9", by="arch",
                             outcome=outcome, reason="x",
                             blocked_by=deps, actor=ARCH)
            raise AssertionError(f"blocked_by accepted for {outcome}/self")
        except Rejection:
            pass
    # an amendment (new digest) still re-dispatches through the digest arm,
    # independent of qual_requalify
    c.amend_ticket("am-T9", "T9", question="same question edited",
                   actor=MAINT)
    st = c.state()
    q = st.get("T9").qualification or {}
    from codic import contracts
    assert q.get("digest") != contracts.digest(st.get("T9").contract), \
        "amendment must leave the digest mismatch that re-opens qualifying"


# -- (e) --blocked-by records the blocker structurally -----------------------

def t_blocked_by_structural(tmp):
    f, c = rig(tmp)
    add(c, "T53", "blocked work")
    add(c, "T52", "the platform ticket")
    r = subprocess.run(
        [sys.executable, BIN, "--codic", str(f.root), "ticket", "qualify",
         "T53", "--by", "arch", "--outcome", "blocked_dependency",
         "--blocked-by", "T52", "--reason", "T52 must finish first",
         "--op", "q-T53-cli"],
        capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "CODIC_ROOT": str(f.root),
             "HOME": str(tmp)})
    assert r.returncode == 0, r.stdout[:300] + r.stderr[:300]
    c2 = Controller(f)
    t = c2.state().get("T53")
    assert t.deps == [], t.deps
    assert (t.qualification or {}).get("blockers") == ["T52"], t.qualification
    assert planning.qual_requalify(c2.state(), t) is False  # dep open
    # dep completes for real -> the blocker verifiably cleared
    ep = claim(c2, "T52")
    c2.submit("sub-T52", "T52", worker="wT52-1", lease_epoch=ep,
              commit="d" * 40, evidence="ev", actor=IMPL)
    c2.verdict("vd-T52", "T52", reviewer="r5", decision="accept",
               findings=[], review_of="d" * 40, model_id="r", actor=REV)
    c2.approve("ap-T52", "T52", approver="a5", decision="accept",
               findings=[], review_of="d" * 40, model_id="a", actor=APP)
    c2.merge_start("ms-T52", "T52", actor=MAINT)
    c2.merge_complete("mc-T52", "T52", merge_commit="d" * 40, actor=MAINT)
    c3 = Controller(f)
    assert c3.state().get("T52").status == "done"
    assert planning.qual_requalify(c3.state(), c3.state().get("T53")) is True, \
        "named dep done must re-open qualification mechanically"


# -- (f) blockers never erase declared deps; re-qualify replaces blockers ----

def t_blockers_preserve_declared_deps(tmp):
    f, c = rig(tmp)
    add(c, "Tdep1", "declared prerequisite")
    add(c, "Tdep2", "blocker the architect names")
    add(c, "Tdep3", "blocker named on re-qualification")
    add(c, "T9", "needs both prerequisites", deps=["Tdep1"])
    c.ticket_qualify("q-T9", "T9", by="arch", outcome="blocked_dependency",
                     reason="blocked by Tdep2 while Tdep1 lands",
                     blocked_by=["Tdep2"], actor=ARCH)
    t = c.state().get("T9")
    assert t.deps == ["Tdep1"], \
        f"qualify erased the declared dep: {t.deps}"
    assert (t.qualification or {}).get("blockers") == ["Tdep2"]
    assert planning.qual_requalify(c.state(), t) is False
    _complete(c, "Tdep2")
    assert planning.qual_requalify(c.state(), t) is False, \
        "declared prerequisite still open must not re-qualify"
    _complete(c, "Tdep1")
    st = c.state()
    assert planning.qual_requalify(st, st.get("T9")) is True
    # a later qualification replaces ITS blockers, deps stay untouched
    c.ticket_qualify("q-T9-2", "T9", by="arch", outcome="blocked_dependency",
                     reason="now blocked by Tdep3",
                     blocked_by=["Tdep3"], actor=ARCH)
    st = c.state()
    t = st.get("T9")
    assert t.deps == ["Tdep1"], t.deps
    assert (t.qualification or {}).get("blockers") == ["Tdep3"], \
        "re-qualification must replace stale blockers"
    assert planning.qual_requalify(st, t) is False


# -- (g) dependency cycles are refused at record time ------------------------

def t_cycle_refused(tmp):
    f, c = rig(tmp)
    add(c, "T9", "work A")
    add(c, "TB", "work B that depends on A", deps=["T9"])
    try:
        c.ticket_qualify("q-T9", "T9", by="arch",
                         outcome="blocked_dependency",
                         reason="blocked by the thing it blocks",
                         blocked_by=["TB"], actor=ARCH)
        raise AssertionError("A -> B -> A cycle accepted - claim-time guard "
                             "would silently park both forever")
    except Rejection as e:
        assert "cycle" in str(e), e


def t_mutual_blockers_refused(tmp):
    # Both tickets EXIST; the graph must include each ticket's stored
    # qualification blockers, not just declared deps, or A -> B -> A slips
    # through record time and parks both at the claim-time cycle guard.
    f, c = rig(tmp)
    add(c, "TA", "work A")
    add(c, "TB", "work B")
    c.ticket_qualify("q-TA", "TA", by="arch", outcome="blocked_dependency",
                     reason="waiting on B", blocked_by=["TB"], actor=ARCH)
    try:
        c.ticket_qualify("q-TB", "TB", by="arch", outcome="blocked_dependency",
                         reason="waiting on A", blocked_by=["TA"], actor=ARCH)
        raise AssertionError("A <-> B mutual blockers accepted - neither can "
                             "ever re-qualify")
    except Rejection as e:
        assert "cycle" in str(e), e
    st = c.state()
    assert (st.get("TA").qualification or {}).get("blockers") == ["TB"]
    assert (st.get("TB").qualification or {}).get("blockers") in (None, []), \
        "the refused qualification must not have stored a blocker"


def t_late_blocker_cycle_refused(tmp):
    # A blocks on an id that does not exist yet (legitimate: "needs X to
    # EXIST"). When X is later added as a ticket that depends on A, the cycle
    # becomes real - the add must be refused, not silently parked forever.
    f, c = rig(tmp)
    add(c, "TA", "work A")
    c.ticket_qualify("q-TA", "TA", by="arch", outcome="blocked_dependency",
                     reason="needs the platform ticket to exist first",
                     blocked_by=["TP"], actor=ARCH)   # TP unknown: allowed
    try:
        add(c, "TP", "the platform work", deps=["TA"])
        raise AssertionError("adding TP -> TA -> TP cycle accepted")
    except Rejection as e:
        assert "cycle" in str(e), e
    st = c.state()
    assert "TP" not in st.tickets, "the refused add must not create the ticket"
    # an add that does NOT close the cycle stays allowed
    add(c, "TC", "unrelated work", deps=["TA"])
    assert "TC" in c.state().tickets


def t_amended_dep_cycle_refused(tmp):
    # Both dep-write paths the planner and maintainer use must run the same
    # acyclic check: amend_ticket(deps=...) and propose(amends=[{deps}]).
    # Repro: TA blocks on TB (stored blocker edge TA -> TB); amending TB to
    # depend on TA closes TB -> TA -> TB.
    f, c = rig(tmp)
    add(c, "TA", "work A", files=["ta.txt"])
    add(c, "TB", "work B", files=["tb.txt"])
    c.ticket_qualify("q-TA", "TA", by="arch", outcome="blocked_dependency",
                     reason="waiting on B", blocked_by=["TB"], actor=ARCH)
    try:
        c.amend_ticket("am-TB", "TB", deps=["TA"], actor=MAINT)
        raise AssertionError("direct amend closed the blocker cycle")
    except Rejection as e:
        assert "cycle" in str(e), e
    try:
        c.propose("p-cycle", adds=[], amends=[{"id": "TB", "deps": ["TA"]}],
                  actor=MAINT)
        raise AssertionError("proposal amend closed the blocker cycle")
    except Rejection as e:
        assert "cycle" in str(e), e
    st = c.state()
    assert st.get("TB").deps == [], "the refused amendments must not stick"
    # the same amend WITHOUT closing a cycle still works
    add(c, "TC", "work C")
    c.amend_ticket("am-TC", "TC", deps=["TB"], actor=MAINT)
    assert c.state().get("TC").deps == ["TB"]


def main():
    tests = [
        ("#247 same digest: rejected revision resubmit still refused",
         t_same_digest_still_refuses),
        ("#247 digest change: ruling-sanctioned revision resubmits",
         t_amendment_unblocks_resubmit),
        ("#247 priority-only amend keeps the verdict pointer",
         t_priority_only_amend_keeps_refusal),
        ("#244 empty-deps blocked_dependency parks, no architect loop",
         t_vacuous_blocked_parks),
        ("#244 --blocked-by names the blocker; completion re-qualifies",
         t_blocked_by_structural),
        ("#244 blockers never erase declared deps; re-qualify replaces",
         t_blockers_preserve_declared_deps),
        ("#244 dependency cycles refused at record time",
         t_cycle_refused),
        ("#244 mutual blockers refused (blockers are graph edges)",
         t_mutual_blockers_refused),
        ("#244 add closing a blocker cycle is refused",
         t_late_blocker_cycle_refused),
        ("#244 amended deps run the acyclic check (direct and propose)",
         t_amended_dep_cycle_refused),
    ]
    print("[invalidation-loops-247-244]")
    for name, fn in tests:
        check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
