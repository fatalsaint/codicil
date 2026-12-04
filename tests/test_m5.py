#!/usr/bin/env python3
"""M5 bootstrap and adaptation: proposal validation and planning triggers.

Run: python3 tests/test_m5.py

The controller never runs a planner/architect model; it validates what they
propose and decides when planning is genuinely warranted. Asserts: atomic
proposal application, dependency/acyclicity and write-scope-conflict
validation, standing-authority routing of out-of-scope proposals to the
maintainer, verdict invalidation on a proposed amendment, and a loop-guarded
exhaustion trigger that fires once per distinct unmet state.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller, Rejection  # noqa: E402
from codic import laws  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "a1"}
PLANNER = {"role": "planner", "id": "planner"}

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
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
[roles.implementer]
models = ["free"]
[roles.reviewer]
models = ["rev"]
independent_of = ["implementer"]
[roles.approver]
models = ["app"]
independent_of = ["implementer", "reviewer"]
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m5-"))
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
    return f, Controller(f)


def add(c, tid, files=("src/a.py",), objective=""):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer", question="Q?",
                 acceptance="true", files=list(files), deps=[], priority=0,
                 actor=MAINT, objective=objective)


def mkadd(tid, files=("src/n.py",), deps=()):
    return {"id": tid, "title": f"p{tid}", "role": "implementer", "question": "Q",
            "acceptance": "A", "files": list(files), "deps": list(deps), "priority": 0}


def to_approval(c, tid):
    o = c.claim(f"c-{tid}", tid, worker="w1", actor=IMPL, session=f"w-{tid}")
    c.submit(f"s-{tid}", tid, worker="w1", lease_epoch=o.result["lease_epoch"],
             commit="c1", evidence="e", actor=IMPL)
    c.verdict(f"v-{tid}", tid, reviewer="r1", decision="accept", findings=[],
              review_of="c1", model_id="rev", actor=REV)


# -- proposal validation ---------------------------------------------------
def t_propose_atomic(tmp):
    f, c = ctl(tmp)
    out = c.propose("p", adds=[mkadd("10"), mkadd("11", deps=["10"])], amends=[],
                    actor=MAINT)
    assert sorted(out.result["added"]) == ["10", "11"], out.result
    st = c.state()
    assert st.get("10") and st.get("11") and st.get("11").deps == ["10"]


def t_propose_write_conflict(tmp):
    f, c = ctl(tmp)
    add(c, "1", files=("src/a.py",))
    try:
        c.propose("p", adds=[mkadd("2", files=("src/a.py",))], amends=[], actor=MAINT)
        raise AssertionError("overlapping write scope must be refused")
    except Rejection as e:
        assert "write-conflict" in str(e), str(e)


def t_propose_cycle(tmp):
    f, c = ctl(tmp)
    try:
        c.propose("p", adds=[mkadd("20", deps=["21"]), mkadd("21", deps=["20"])],
                  amends=[], actor=MAINT)
        raise AssertionError("a proposed dependency cycle must be refused")
    except Rejection as e:
        assert "cycle" in str(e), str(e)


def t_propose_authority(tmp):
    f, c = ctl(tmp, policy='[amendment]\nauto = "in_scope"\nscope_files = ["src/*"]\n')
    # in-scope proposal from a planner is auto-accepted (no repeated ask)
    c.propose("p1", adds=[mkadd("10", files=("src/x.py",))], amends=[], actor=PLANNER)
    assert c.state().get("10") is not None
    # out-of-scope proposal goes to the maintainer
    try:
        c.propose("p2", adds=[mkadd("11", files=("deploy/prod.tf",))], amends=[],
                  actor=PLANNER)
        raise AssertionError("out-of-scope proposal must need a maintainer")
    except Rejection as e:
        assert "authority" in str(e) and "11" in str(e), str(e)


def t_propose_amend_invalidates(tmp):
    f, c = ctl(tmp)
    add(c, "1")
    to_approval(c, "1")
    assert c.state().get("1").status == "approval_ready"
    out = c.propose("p", adds=[], amends=[{"id": "1", "acceptance": "changed"}],
                    actor=MAINT)
    t = c.state().get("1")
    assert out.result["amended"] == ["1"]
    assert t.status == "proposed" and t.review == {} and t.contract_rev == 2


# -- planning trigger / loop guard ----------------------------------------
def t_needs_planning_loop_guard(tmp):
    f, c = ctl(tmp, objectives='[[objective]]\nid = "o"\ntickets = ["9"]\n')  # 9 missing
    needs, sig = c.needs_planning()
    assert needs is True and sig, (needs, sig)
    c.plan_trigger("t", sig=sig, actor=MAINT)
    needs2, _ = c.needs_planning()
    assert needs2 is False, "same unmet state must not re-fire the planner"
    # new evidence (a new held ticket changes the signature, still exhausted)
    add(c, "5")
    c.hold("h", "5", reason="waiting", actor=MAINT)
    needs3, sig3 = c.needs_planning()
    assert needs3 is True and sig3 != sig, (needs3, sig3)


def t_not_exhausted_when_work(tmp):
    f, c = ctl(tmp, objectives='[[objective]]\nid = "o"\ntickets = ["1"]\n')
    add(c, "1", objective="o")          # claimable work exists
    needs, sig = c.needs_planning()
    assert needs is False and sig == ""


def t_blockers_needs_planning(tmp):
    f, c = ctl(tmp, objectives='[[objective]]\nid = "o"\ntickets = ["9"]\n')
    import importlib
    blk = importlib.import_module("codic.blockers")
    obj_mod = importlib.import_module("codic.objectives")
    st = c.state()
    declared = obj_mod.load(f.objectives_path)
    human = blk.compute(st, capacity=c.capacity, policy=c.policy,
                        laws_list=laws.load(f.laws_dir),
                        objectives_declared=declared)
    assert not human, f"planner-resolvable exhaustion is not a human decision: {human}"
    ops = blk.operational(st, capacity=c.capacity, policy=c.policy,
                          laws_list=laws.load(f.laws_dir),
                          objectives_declared=declared)
    assert any(o["kind"] == "planning_pending" for o in ops), ops


if __name__ == "__main__":
    for name, fn in [
        ("proposal applies atomically", t_propose_atomic),
        ("proposal write-conflict refused", t_propose_write_conflict),
        ("proposal cycle refused", t_propose_cycle),
        ("proposal authority routing", t_propose_authority),
        ("proposal amend invalidates verdict", t_propose_amend_invalidates),
        ("planning trigger loop guard", t_needs_planning_loop_guard),
        ("not exhausted while work exists", t_not_exhausted_when_work),
        ("planner exhaustion is operational, not human", t_blockers_needs_planning),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print("ALL PASSED")
