#!/usr/bin/env python3
"""Phase 5: policy identity and authority (policy-authority.md §2, §3).

Privileged verbs default deny. Agents cannot apply/revoke policy, cannot
self-grant, cannot record verdicts on tickets they lease. Overrides require
maintainer authority, name the bypassed precondition, and are journaled.
Revocation marks fact classes ineligible going forward and never edits
facts.

Run: python3 tests/test_policy_authority.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller, Rejection  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "maint"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "rev1"}
SUP = {"role": "supervisor", "id": "sup1"}


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-pa-"))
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


def ctl(tmp: Path) -> tuple[Codic, Controller]:
    f = Codic(tmp / ".codic")
    f.ensure()
    return f, Controller(f)


def ticket(c, tid="T1"):
    c.add_ticket(f"add-{tid}", tid, title="t", role="implementer",
                 question="Q?", acceptance="A", files=["a.py"], deps=[],
                 priority=0, actor=MAINT)


def refused(fn, want):
    try:
        fn()
    except Rejection as e:
        assert want in str(e), f"want {want!r} in {str(e)!r}"
        return
    raise AssertionError(f"expected rejection containing {want!r}")


def t_policy_apply_identity(tmp):
    f, c = ctl(tmp)
    refused(lambda: c.policy_apply("p0", digest="d", reason="x", actor=IMPL),
            "no grant")
    r = c.policy_apply("p1", digest="abc", reason="tighten review",
                       actor=MAINT)
    assert r.result["policy_rev"] == 1
    c.policy_apply("p2", digest="def", reason="again", actor=MAINT)
    assert c.state().policy_rev == 2
    types = [ev.type for ev in Journal(f.events_dir).read()]
    assert types.count("policy.apply") == 2


def t_policy_revoke(tmp):
    f, c = ctl(tmp)
    refused(lambda: c.policy_revoke("r0", scope="verdict:review",
                                    reason="x", actor=REV), "no grant")
    c.policy_revoke("r1", scope="verdict:review",
                    reason="reviewer cohort compromised", actor=MAINT)
    assert c.state().revocations and \
        c.state().revocations[-1]["scope"] == "verdict:review"


def t_verdict_grants(tmp):
    f, c = ctl(tmp)
    ticket(c)
    # supervisor has no verdict grant
    refused(lambda: c.verdict_record("v0", "T1", kind="review",
                                     decision="accept", actor=SUP),
            "no grant")
    # implementer may not record a review verdict
    refused(lambda: c.verdict_record("v1", "T1", kind="review",
                                     decision="accept", actor=IMPL),
            "no grant")
    c.verdict_record("v2", "T1", kind="review", decision="accept",
                     actor=REV)
    facts = [x for x in c.state().facts.values() if x["type"] == "verdict"]
    assert facts and facts[0]["kind"] == "review"


def t_self_certification(tmp):
    f, c = ctl(tmp)
    ticket(c)
    c.claim("cl", "T1", worker="w1", actor=IMPL)
    # the lease holder (id w1) cannot record a verdict on their own lease,
    # whatever role-grant they hold
    refused(lambda: c.verdict_record("v1", "T1", kind="review",
                                     decision="accept",
                                     actor={"role": "reviewer", "id": "w1"}),
            "self-certification")


def t_override(tmp):
    f, c = ctl(tmp)
    ticket(c)
    refused(lambda: c.override_record("o0", "T1", precondition="check_passed",
                                      reason="x", actor=IMPL), "no grant")
    refused(lambda: c.override_record("o1", "T1", precondition="",
                                      reason="x", actor=MAINT),
            "name the precondition")
    c.override_record("o2", "T1", precondition="check_passed",
                      reason="gate host down", actor=MAINT)
    facts = [x for x in c.state().facts.values() if x["type"] == "override"]
    assert facts and facts[0]["precondition"] == "check_passed"


def t_grants_from_policy_file(tmp):
    f, c = ctl(tmp)
    ticket(c)
    # baseline: supervisor cannot record verdicts
    refused(lambda: c.verdict_record("v0", "T1", kind="review",
                                     decision="accept", actor=SUP),
            "no grant")
    # a maintainer-edited policy file grants it (agents cannot edit files;
    # this is the file-authority boundary)
    pol = f.policy_path
    base = pol.read_text() if pol.exists() else ""
    pol.write_text(base +
                   '\n[authority.grants]\nsupervisor = ["verdict.record:review"]\n')
    c2 = Controller(f)
    c2.verdict_record("v1", "T1", kind="review", decision="accept", actor=SUP)
    # and the grant is scoped: the same supervisor still cannot approve
    refused(lambda: c2.verdict_record("v2", "T1", kind="approval",
                                      decision="accept", actor=SUP),
            "no grant")


def t_invalid_grants_refused(tmp):
    from codic import policy as policy_mod
    f, c = ctl(tmp)
    f.policy_path.write_text('[authority.grants]\nimplementer = ["make_me_admin"]\n')
    try:
        policy_mod.Policy.load(f.policy_path)
        raise AssertionError("invented verb accepted")
    except policy_mod.PolicyError as e:
        assert "baseline" in str(e)


def main():
    tests = [
        ("policy apply is journaled with identity", t_policy_apply_identity),
        ("revocation is a maintainer act", t_policy_revoke),
        ("verdict grants are role and kind scoped", t_verdict_grants),
        ("lease holders cannot self-certify", t_self_certification),
        ("overrides are maintainer-only, named, journaled", t_override),
        ("grants come from the policy file, scoped", t_grants_from_policy_file),
        ("invented verbs are refused at load", t_invalid_grants_refused),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (policy authority)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
