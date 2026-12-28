#!/usr/bin/env python3
"""Phase 5: the closed-grammar precondition evaluator (policy-authority.md §4).

Conjunction only; fixed predicate allowlist; fail closed with named
predicates and the policy revision used. With zero declared preconditions
the generic lifecycle needs no verdict, qualification, or integration fact.
Revoked fact classes stop counting; audited overrides bypass one named
predicate.

Run: python3 tests/test_preconditions.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import policy as policy_mod, preconditions  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "maint"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "rev1"}
SUPRO = {"role": "supervisor", "id": "sup1"}


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-pc-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  ERR  {name}: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


DECLARED = '[preconditions]\nmode = "declared"\n'


def ctl(tmp: Path, extra: str = "") -> tuple[Codic, Controller]:
    f = Codic(tmp / ".codic")
    f.ensure()
    base = f.policy_path.read_text() if f.policy_path.exists() else ""
    f.policy_path.write_text(base + extra)
    return f, Controller(f)


def ticket(c, tid="T1"):
    c.add_ticket(f"add-{tid}", tid, title="t", role="implementer",
                 question="Q?", acceptance="A", files=["a.py"], deps=[],
                 priority=0, actor=MAINT)


def claim_submit(c, tid="T1"):
    ticket(c, tid)
    c.claim(f"cl-{tid}", tid, worker="w1", actor=IMPL)


def refused(fn, want):
    try:
        fn()
    except Rejection as e:
        assert want in str(e), f"want {want!r} in {str(e)!r}"
        return
    raise AssertionError(f"expected rejection containing {want!r}")


def t_grammar_closed(tmp):
    for bad, want in (
        ('[preconditions]\nmode = "declared"\n[[preconditions.rule]]\n'
         'transition = "done"\npredicate = "my_custom_rule"\n',
         "allowlist"),
        ('[preconditions]\nmode = "declared"\n[[preconditions.rule]]\n'
         'transition = "done"\npredicate = "check_passed"\nor = ["a","b"]\n',
         "conjunction only"),
        ('[preconditions]\nmode = "declared"\n[[preconditions.rule]]\n'
         'transition = "whenever"\npredicate = "check_passed"\n',
         "transition"),
        ('[preconditions]\nmode = "declared"\n[[preconditions.rule]]\n'
         'transition = "done"\npredicate = "check_passed"\n'
         'name = "x"\nbound = "vibes"\n', "bound"),
        ('[preconditions]\nmode = "declared"\n[[preconditions.rule]]\n'
         'transition = "done"\npredicate = "check_passed"\n'
         'name = "x"\nextra_arg = 3\n', "unknown args"),
        ('[preconditions]\nmode = "expressions"\n', "mode"),
    ):
        tmp2 = Path(tempfile.mkdtemp(prefix="codic-pc-g-"))
        try:
            f = Codic(tmp2 / ".codic")
            f.ensure()
            base = f.policy_path.read_text() if f.policy_path.exists() else ""
            f.policy_path.write_text(base + bad)
            try:
                policy_mod.Policy.load(f.policy_path)
                raise AssertionError(f"accepted: {bad!r}")
            except policy_mod.PolicyError as e:
                assert want in str(e), f"want {want!r} in {e}"
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)


def t_zero_rules_free_lifecycle(tmp):
    f, c = ctl(tmp, DECLARED)
    claim_submit(c)
    # no qualification, no review, no approval, no integration fact
    r = c.work_complete("done1", "T1", actor=IMPL)
    assert r.result["status"] == "done"


def t_declared_done_requires_verdict(tmp):
    f, c = ctl(tmp, DECLARED +
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "verdict_recorded"\nkind = "review"\n'
               'decision = "accept"\nbound = "current_revision"\n')
    c.policy_apply("p1", digest="d", reason="activate", actor=MAINT)
    claim_submit(c)
    refused(lambda: c.work_complete("done1", "T1", actor=IMPL),
            "verdict_recorded")
    refused(lambda: c.work_complete("done1", "T1", actor=IMPL),
            "policy rev 1")
    c.verdict_record("v1", "T1", kind="review", decision="accept", actor=REV)
    r = c.work_complete("done2", "T1", actor=IMPL)
    assert r.result["status"] == "done"


def t_independence(tmp):
    f, c = ctl(tmp, DECLARED +
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "verdict_recorded"\nkind = "review"\n'
               'decision = "accept"\nbound = "current_revision"\n'
               'independent = true\n')
    claim_submit(c)
    state = c.state()
    t = state.tickets["T1"]
    assert t.leased_to == "w1"
    rule = {"transition": "done", "predicate": "verdict_recorded",
            "kind": "review", "decision": "accept",
            "bound": "current_revision", "independent": True}
    # a verdict by the implementer identity never satisfies independent,
    # even if it reached the fact store (defense in depth: the recording
    # verb also refuses this)
    state.facts["verdict-99"] = {
        "type": "verdict", "ticket": "T1", "kind": "review",
        "decision": "accept", "by": "w1", "seq": 1,
        "bound": {"contract_digest": t.contract_digest,
                  "commit": t.commit or "", "evidence": t.evidence or ""}}
    ok, refusals = preconditions.evaluate(state, t, "done", [rule])
    assert not ok and "verdict_recorded" in refusals[0]
    # an independent reviewer's verdict does
    c.verdict_record("v1", "T1", kind="review", decision="accept",
                     actor={"role": "reviewer", "id": "revX"})
    r = c.work_complete("done1", "T1", actor=IMPL)
    assert r.result["status"] == "done"


def t_bound_to_contract(tmp):
    f, c = ctl(tmp, DECLARED +
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "verdict_recorded"\nkind = "review"\n'
               'decision = "accept"\nbound = "current_contract"\n')
    claim_submit(c)
    c.verdict_record("v1", "T1", kind="review", decision="accept", actor=REV)
    # amendment rebinds the contract: the old verdict no longer counts
    c.amend_ticket("am1", "T1", question="Q2?", actor=MAINT)
    refused(lambda: c.work_complete("done1", "T1", actor=IMPL),
            "verdict_recorded")


def t_revocation_effect(tmp):
    f, c = ctl(tmp, DECLARED +
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "verdict_recorded"\nkind = "review"\n'
               'decision = "accept"\nbound = "current_revision"\n')
    claim_submit(c)
    c.verdict_record("v1", "T1", kind="review", decision="accept", actor=REV)
    c.work_complete("done1", "T1", actor=IMPL)
    # second ticket: revoke the fact class first - the earlier verdict time
    # is before the revocation, so new tickets cannot use that cohort
    ticket(c, "T2")
    c.claim("cl-T2", "T2", worker="w1", actor=IMPL)
    c.verdict_record("v2", "T2", kind="review", decision="accept", actor=REV)
    c.policy_revoke("r1", scope="verdict:review", reason="cohort bad",
                    actor=MAINT)
    # v2 predates the revocation and is now ineligible
    refused(lambda: c.work_complete("done2", "T2", actor=IMPL),
            "verdict_recorded")


def t_override_bypass(tmp):
    f, c = ctl(tmp, DECLARED +
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "check_passed"\nname = "suite"\n'
               'bound = "current_revision"\n')
    claim_submit(c)
    refused(lambda: c.work_complete("done1", "T1", actor=IMPL), "check_passed")
    c.override_record("o1", "T1", precondition="check_passed",
                      reason="suite host offline; maintainer call",
                      actor=MAINT)
    r = c.work_complete("done2", "T1", actor=IMPL)
    assert r.result["status"] == "done"


def t_v2compat_generic_complete_refused(tmp):
    f, c = ctl(tmp)   # default v2-compat
    claim_submit(c)
    refused(lambda: c.work_complete("done1", "T1", actor=IMPL),
            "declared policy mode")


def t_check_and_scope_facts(tmp):
    f, c = ctl(tmp, DECLARED +
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "scope_check_passed"\nbound = "current_revision"\n'
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "check_passed"\nname = "gates"\n'
               'bound = "current_revision"\n')
    claim_submit(c)
    refused(lambda: c.work_complete("d0", "T1", actor=IMPL), "scope_check")
    c.scope_check_record("s1", "T1", ok=True, actor=SUPRO)
    refused(lambda: c.work_complete("d1", "T1", actor=IMPL), "check_passed")
    c.check_record("c1", "T1", name="gates", ok=True, actor=SUPRO)
    assert c.work_complete("d2", "T1", actor=IMPL).result["status"] == "done"



def main():
    tests = [
        ("anything outside the grammar is refused at load", t_grammar_closed),
        ("zero declared rules: free generic lifecycle", t_zero_rules_free_lifecycle),
        ("declared done names predicate and policy revision",
         t_declared_done_requires_verdict),
        ("independent verdicts respect separation of duty", t_independence),
        ("contract amendment invalidates bound verdicts", t_bound_to_contract),
        ("revocation marks fact classes ineligible", t_revocation_effect),
        ("audited override bypasses one named predicate", t_override_bypass),
        ("v2-compat mode keeps the V2 flow", t_v2compat_generic_complete_refused),
        ("scope-check and check facts satisfy declarations", t_check_and_scope_facts),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (preconditions)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
