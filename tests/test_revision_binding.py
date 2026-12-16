#!/usr/bin/env python3
"""Revision-bound facts and acceptance integrity (migration-validation 6.7).

Historical facts are immutable; eligibility is computed. A fact satisfies a
requirement only when its recorded binding matches what the requirement
demands NOW (docs/design/revision-binding.md). This suite proves:

  * an amendment invalidates contract-bound verdicts;
  * a new commit invalidates commit-bound facts;
  * an evidence change rebinds under current_evidence_pair;
  * an integration fact bound to a superseded target commit is refused
    (Fleet records the current target; Core never touches git);
  * every refusal explains counted vs stale-bound facts.

Run: python3 tests/test_revision_binding.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "maint"}
IMPL = {"role": "implementer", "id": "w1"}
IMPL2 = {"role": "implementer", "id": "w2"}
REV = {"role": "reviewer", "id": "rev1"}
INTG = {"role": "integrator", "id": "int1"}
SUPRO = {"role": "supervisor", "id": "sup1"}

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


def submit(c, tid="T1", commit="c1", evidence="e1", n=0):
    out = c.claim(f"cl-{n}", tid, worker=f"w-{n}", actor=IMPL)
    c.submit(f"sb-{n}", tid, worker=f"w-{n}",
             lease_epoch=out.result["lease_epoch"],
             commit=commit, evidence=evidence, actor=IMPL)


def refused(fn, want):
    try:
        fn()
    except Rejection as e:
        assert want in str(e), f"want {want!r} in {str(e)!r}"
        return
    raise AssertionError(f"expected rejection containing {want!r}")


# -- amendment invalidates contract-bound verdicts --------------------------

def t_amendment_invalidates_contract_bound(tmp):
    f, c = ctl(tmp, DECLARED +
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "verdict_recorded"\nkind = "review"\n'
               'decision = "accept"\nbound = "current_contract"\n')
    ticket(c)
    submit(c)
    c.verdict_record("v1", "T1", kind="review", decision="accept", actor=REV)
    c.amend_ticket("am-1", "T1", question="Q amended?", actor=MAINT)
    refused(lambda: c.work_complete("d1", "T1", actor=IMPL2),
            "verdict_recorded")
    # the refusal counts the stale fact it refused, it does not hide it
    refused(lambda: c.work_complete("d2", "T1", actor=IMPL2),
            "1 matching fact(s) refused as stale-bound")
    c.verdict_record("v2", "T1", kind="review", decision="accept", actor=REV)
    assert c.work_complete("d3", "T1", actor=IMPL2).result["status"] == "done"


# -- new commit invalidates commit-bound facts --------------------------------

def t_new_commit_invalidates_revision_bound(tmp):
    f, c = ctl(tmp, DECLARED +
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "verdict_recorded"\nkind = "review"\n'
               'decision = "accept"\nbound = "current_revision"\n')
    ticket(c)
    submit(c, commit="c1")
    c.verdict_record("v1", "T1", kind="review", decision="accept", actor=REV)
    c.requeue("rq-1", "T1", reason="found more work", actor=MAINT)
    submit(c, commit="c2", n=1)
    refused(lambda: c.work_complete("d1", "T1", actor=IMPL2),
            "1 matching fact(s) refused as stale-bound")
    c.verdict_record("v2", "T1", kind="review", decision="accept", actor=REV)
    assert c.work_complete("d2", "T1", actor=IMPL2).result["status"] == "done"


# -- evidence-pair rebind ------------------------------------------------------

def t_evidence_pair_rebind(tmp):
    f, c = ctl(tmp, DECLARED +
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "verdict_recorded"\nkind = "review"\n'
               'decision = "accept"\nbound = "current_evidence_pair"\n')
    ticket(c)
    submit(c, commit="c1", evidence="run log v1")
    c.verdict_record("v1", "T1", kind="review", decision="accept", actor=REV)
    # same commit, fresh evidence: the pair moved, the verdict no longer binds
    c.requeue("rq-1", "T1", reason="evidence demanded", actor=MAINT)
    submit(c, commit="c1", evidence="run log v2", n=1)
    refused(lambda: c.work_complete("d1", "T1", actor=IMPL2),
            "1 matching fact(s) refused as stale-bound")
    c.verdict_record("v2", "T1", kind="review", decision="accept", actor=REV)
    assert c.work_complete("d2", "T1", actor=IMPL2).result["status"] == "done"


# -- stale integration target refused ------------------------------------------

def t_stale_integration_target(tmp):
    f, c = ctl(tmp, DECLARED +
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "integration_recorded"\ntarget = "main"\n')
    ticket(c)
    submit(c, commit="c1")
    # Fleet records the target commit, then the target moves under us.
    c.target_record("tg-1", "T1", name="main", commit="TGT-A", actor=INTG)
    c.target_record("tg-2", "T1", name="main", commit="TGT-B", actor=INTG)
    refused(lambda: c.work_complete("d1", "T1", actor=IMPL2),
            "integration_recorded")
    # an integration check bound to the superseded target is refused...
    c.integration_record("in-1", "T1", target="main", commit="c1",
                         target_commit="TGT-A", actor=INTG)
    refused(lambda: c.work_complete("d2", "T1", actor=IMPL2),
            "bound to a stale target")
    # ...and re-running against the current target satisfies it
    c.integration_record("in-2", "T1", target="main", commit="c1",
                         target_commit="TGT-B", actor=INTG)
    assert c.work_complete("d3", "T1", actor=IMPL2).result["status"] == "done"


# -- refusal explains counted vs stale ------------------------------------------

def t_refusal_names_counted_vs_stale(tmp):
    f, c = ctl(tmp, DECLARED +
               '[[preconditions.rule]]\ntransition = "done"\n'
               'predicate = "check_passed"\nname = "gates"\n'
               'bound = "current_revision"\n')
    ticket(c)
    submit(c, commit="c1")
    c.check_record("ck-1", "T1", name="gates", ok=True, actor=SUPRO)
    c.requeue("rq-1", "T1", reason="new commit", actor=MAINT)
    submit(c, commit="c2", n=1)
    # the earlier PASS is real but stale-bound: the refusal counts it
    refused(lambda: c.work_complete("d1", "T1", actor=IMPL2),
            "1 matching fact(s) refused as stale-bound")
    # a failed check on the current revision is not counted as stale
    c.check_record("ck-2", "T1", name="gates", ok=False, actor=SUPRO)
    refused(lambda: c.work_complete("d2", "T1", actor=IMPL2),
            "no passed check gates (1 matching")
    c.check_record("ck-3", "T1", name="gates", ok=True, actor=SUPRO)
    assert c.work_complete("d3", "T1", actor=IMPL2).result["status"] == "done"


if __name__ == "__main__":
    for name, fn in [
        ("amendment invalidates contract-bound verdict",
         t_amendment_invalidates_contract_bound),
        ("new commit invalidates revision-bound fact",
         t_new_commit_invalidates_revision_bound),
        ("evidence-pair rebind per policy", t_evidence_pair_rebind),
        ("stale integration target refused", t_stale_integration_target),
        ("refusal names counted vs stale", t_refusal_names_counted_vs_stale),
    ]:
        tmp = Path(tempfile.mkdtemp(prefix="codic-rb-"))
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
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
