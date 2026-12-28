#!/usr/bin/env python3
"""M4 maintainer laws, policy, authority, objectives and amendments.

Run: python3 tests/test_m4.py

Asserts the SPEC-4/8 guarantees: standing spend authority (metered models need
it, unknown cost is never free), a monetary budget separate from concurrency,
a repair-attempt limit that bounds UNSUCCESSFUL repairs (not lifetime
dispatches), immutable law-revision audit, idempotent objective advancement
from accepted+integrated work with stagnation detection, validated amendments
that invalidate verdicts bound to a superseded contract, maintainer
prioritization, and deduplicated blocker reporting.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet import spend as fleet_spend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic import laws, model  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "a1"}

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
spend_authorized = true
[models.free]
family = "f"
provider = "p"
cost = "free"
[models.rev]
family = "rf"
provider = "p"
cost = "free"
[models.app]
family = "af"
provider = "p"
cost = "free"
[models.paid]
family = "pf"
provider = "p"
cost = "prepaid"
[models.mystery]
family = "mf"
provider = "p"
cost = "unknown"
[roles.implementer]
models = ["free"]
[roles.reviewer]
models = ["rev"]
independent_of = ["implementer"]
[roles.approver]
models = ["app"]
independent_of = ["implementer", "reviewer"]
[roles.paidrole]
models = ["paid"]
[roles.mysteryrole]
models = ["mystery"]
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m4-"))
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


def ctl(tmp, *, policy=None, objectives=None):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    if policy is not None:
        f.policy_path.write_text(policy)
    if objectives is not None:
        f.objectives_path.write_text(objectives)
    c = fleet_install(Controller(f))
    fleet_spend.install(c)   # monetary admission lives in Fleet
    return f, c


def add(c, tid, role="implementer", objective=""):
    # #259: distinct scopes - concurrent claims over one shared path are
    # now refused by claim-time arbitration, and nothing here tests that.
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role=role, question="Q?",
                 acceptance="true", files=[f"src/{tid}.py"], deps=[], priority=0,
                 actor=MAINT, objective=objective)


def full_cycle(c, tid):
    o = c.claim(f"c-{tid}", tid, worker="w1", actor=IMPL, session=f"w-{tid}")
    c.submit(f"s-{tid}", tid, worker="w1", lease_epoch=o.result["lease_epoch"],
             commit="c1", evidence="e", actor=IMPL)
    c.verdict(f"v-{tid}", tid, reviewer="r1", decision="accept", findings=[],
              review_of="c1", model_id="rev", actor=REV)
    c.approve(f"a-{tid}", tid, approver="a1", decision="accept", findings=[],
              review_of="c1", model_id="app", actor=APP)
    c.merge_start(f"ms-{tid}", tid, actor=MAINT)
    c.merge_complete(f"mc-{tid}", tid, merge_commit="m1", actor=MAINT)


# -- standing spend authority ---------------------------------------------
def t_authority_deny(tmp):
    f, c = ctl(tmp)   # no policy file -> metered denied
    add(c, "1", role="paidrole")
    try:
        c.claim("c1", "1", worker="w1", actor=IMPL)
        raise AssertionError("metered model must need standing spend authority")
    except Rejection as e:
        assert "authority" in str(e), str(e)


def t_authority_allow(tmp):
    f, c = ctl(tmp, policy='[authority]\nspend_classes = ["prepaid"]\n'
                            '[budget]\nmetered = "allow"\n')
    add(c, "1", role="paidrole")
    out = c.claim("c1", "1", worker="w1", actor=IMPL)
    assert out.result["model"] == "paid", out.result


def t_unknown_cost_not_free(tmp):
    f, c = ctl(tmp, policy='[authority]\nspend_classes = ["prepaid", "unknown"]\n'
                           '[budget]\nmetered = "allow"\n')
    add(c, "1", role="mysteryrole")
    try:
        c.claim("c1", "1", worker="w1", actor=IMPL)
        raise AssertionError("unknown cost must never be treated as free")
    except Rejection as e:
        assert "unknown" in str(e), str(e)


def t_budget_cap(tmp):
    f, c = ctl(tmp, policy='[authority]\nspend_classes = ["prepaid"]\n'
                           '[budget]\nmetered = "allow"\ncap_claims = 1\n')
    add(c, "1", role="paidrole"); add(c, "2", role="paidrole")
    c.claim("c1", "1", worker="w1", actor=IMPL)          # 1 metered claim reserved
    try:
        c.claim("c2", "2", worker="w2", actor=IMPL)      # would exceed cap 1
        raise AssertionError("budget cap must stop the second metered claim")
    except Rejection as e:
        assert "budget" in str(e), str(e)


# -- repair-attempt limit --------------------------------------------------
def t_repair_limit(tmp):
    f, c = ctl(tmp)
    (f.laws_dir / "max.md").write_text(
        "---\nid: MAX-001\nrevision: 1\nkind: mechanical\nenforcement: max_attempts 2\n---\nx\n")
    add(c, "1")
    for i in range(2):
        o = c.claim(f"c-{i}", "1", worker="w1", actor=IMPL)
        c.attempt_fail(f"f-{i}", "1", worker="w1", lease_epoch=o.result["lease_epoch"],
                       reason="boom", actor=IMPL)
    try:
        c.claim("c-x", "1", worker="w1", actor=IMPL)
        raise AssertionError("third attempt over the repair limit must fail closed")
    except Rejection as e:
        assert "max_attempts" in str(e), str(e)


# -- law audit -------------------------------------------------------------
def t_law_audit(tmp):
    f, c = ctl(tmp)
    (f.laws_dir / "max.md").write_text(
        "---\nid: MAX-001\nrevision: 4\nkind: mechanical\nenforcement: max_attempts 5\n---\nx\n")
    loaded = laws.load(f.laws_dir)
    c.apply_law("la", law_rev=4, digest="d", actor=MAINT, laws_summary=laws.summary(loaded))
    st = c.state()
    assert st.law_rev == 4
    assert st.law_set == [{"id": "MAX-001", "revision": 4, "kind": "mechanical",
                           "rule": "max_attempts"}], st.law_set


# -- objectives ------------------------------------------------------------
def t_objective_advance(tmp):
    f, c = ctl(tmp, objectives='[[objective]]\nid = "ship"\ntickets = ["1"]\n')
    add(c, "1", objective="ship")
    import importlib
    obj_mod = importlib.import_module("codic.objectives")
    decl = obj_mod.load(f.objectives_path)
    prog = obj_mod.report(c.state(), decl)[0]
    assert prog["met"] is False and prog["done"] == []
    full_cycle(c, "1")
    prog = obj_mod.report(c.state(), decl)[0]
    assert prog["met"] is True and prog["done"] == ["1"], prog
    # idempotent: recomputing never double-counts
    assert obj_mod.report(c.state(), decl)[0]["done"] == ["1"]


def t_objective_stagnant(tmp):
    f, c = ctl(tmp, objectives='[[objective]]\nid = "ship"\ntickets = ["1","2"]\n')
    add(c, "1", objective="ship"); add(c, "2", objective="ship")
    full_cycle(c, "1")
    c.hold("h", "2", reason="blocked on maintainer", actor=MAINT)   # 2 held, not eligible
    import importlib
    obj_mod = importlib.import_module("codic.objectives")
    prog = obj_mod.report(c.state(), obj_mod.load(f.objectives_path))[0]
    assert prog["met"] is False and prog["stagnant"] is True, prog


# -- amendments ------------------------------------------------------------
def t_amend_invalidates_verdict(tmp):
    f, c = ctl(tmp)
    add(c, "1")
    o = c.claim("c", "1", worker="w1", actor=IMPL, session="w-1")
    c.submit("s", "1", worker="w1", lease_epoch=o.result["lease_epoch"],
             commit="c1", evidence="e", actor=IMPL)
    c.verdict("v", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", model_id="rev", actor=REV)
    assert c.state().get("1").status == "approval_ready"
    out = c.amend_ticket("am", "1", acceptance="changed", actor=MAINT)
    t = c.state().get("1")
    assert out.result["verdict_invalidated"] is True
    assert t.status == "proposed" and t.review == {}, (t.status, t.review)
    assert t.contract_rev == 2 and len(t.contract_history) == 1


def t_amend_authority(tmp):
    f, c = ctl(tmp, policy='[amendment]\nauto = "in_scope"\nscope_files = ["src/*"]\n')
    add(c, "1")
    # a non-maintainer within scope is auto-authorized (no repeated ask)
    c.amend_ticket("am1", "1", files=["src/a.py"], actor={"role": "implementer", "id": "w1"})
    assert c.state().get("1").contract_rev == 2
    # out of scope needs a maintainer
    try:
        c.amend_ticket("am2", "1", files=["deploy/prod.tf"],
                       actor={"role": "implementer", "id": "w1"})
        raise AssertionError("out-of-scope amendment must need maintainer authority")
    except Rejection as e:
        assert "authority" in str(e), str(e)


# -- prioritization --------------------------------------------------------
def t_priority(tmp):
    f, c = ctl(tmp)
    add(c, "1"); add(c, "2")
    import importlib
    elig = importlib.import_module("codic.eligibility")
    before = [t.id for t in elig.claimable(c.state())]
    c.set_priority("p", "2", priority=100, actor=MAINT)
    after = [t.id for t in elig.claimable(c.state())]
    assert after[0] == "2", (before, after)


# -- blockers --------------------------------------------------------------
def t_blockers(tmp):
    f, c = ctl(tmp)   # no policy: paidrole has no authority
    add(c, "1", role="paidrole")          # authority blocker (ready, no authorized model)
    add(c, "2")
    c.quarantine("q", "2", reason="orphan worker", actor=MAINT)   # quarantine blocker
    import importlib
    blk = importlib.import_module("codic.blockers")
    obj_mod = importlib.import_module("codic.objectives")
    out = blk.compute(c.state(), capacity=c.capacity, policy=c.policy,
                      laws_list=laws.load(f.laws_dir),
                      objectives_declared=obj_mod.load(f.objectives_path))
    kinds = {(b["kind"], b["subject"]) for b in out}
    assert ("authority", "ticket 1") in kinds, out
    assert ("quarantine", "ticket 2") in kinds, out
    # deduped: each subject appears once
    assert len(out) == len({(b["kind"], b["subject"]) for b in out})


if __name__ == "__main__":
    for name, fn in [
        ("authority denies metered without grant", t_authority_deny),
        ("authority allows granted class", t_authority_allow),
        ("unknown cost never free", t_unknown_cost_not_free),
        ("budget cap on metered claims", t_budget_cap),
        ("repair limit bounds unsuccessful repairs", t_repair_limit),
        ("law revision audit", t_law_audit),
        ("objective advancement idempotent", t_objective_advance),
        ("objective stagnation", t_objective_stagnant),
        ("amendment invalidates verdict", t_amend_invalidates_verdict),
        ("amendment authority scope", t_amend_authority),
        ("maintainer prioritization", t_priority),
        ("blockers deduplicated", t_blockers),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print("ALL PASSED")
