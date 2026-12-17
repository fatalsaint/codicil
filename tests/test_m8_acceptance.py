#!/usr/bin/env python3
"""M8 project cohesion: milestone/project acceptance, not ticket counting.

Run: python3 tests/test_m8_acceptance.py

Asserts: an objective with acceptance is not met by done tickets alone; the
controller creates one gate at a real boundary; the gate runs pinned commands in
the integrated repository and an independent integrator decides; acceptance
runs end-to-end and project gates wait for milestone gates; a rejection applies
corrective proposals and a later gate re-assesses the changed scope; failed
evidence does not loop the same scope; a stale scope cancels acceptance; and
acceptance configuration round-trips through objectives.toml.
"""
from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import objectives as obj_mod  # noqa: E402
from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "a1"}
INTEG = {"role": "integrator", "id": "i1"}
PLANNER = {"role": "planner", "id": "planner"}
BIN = str(REPO / "bin" / "codic")

CAP = """
[pool]
global = 6
[providers.p]
available = true
quota = "available"
[models.i]
family = "i"
provider = "p"
cost = "free"
[models.r]
family = "r"
provider = "p"
cost = "free"
[models.a]
family = "a"
provider = "p"
cost = "free"
[models.g]
family = "g"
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
[roles.integrator]
models = ["g"]
"""

POLICY = '[amendment]\nauto = "all"\nscope_files = ["*"]\n'


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m8-"))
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


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def project(tmp: Path, objectives: str, *, spec: str = "# Spec\n") -> Codic:
    f = Codic(tmp / ".codic")
    f.ensure()
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "product.py").write_text("print('ok')\n")
    (f.repo / "SPEC.md").write_text(spec)
    git(f.repo, "init", "-q")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "seed")
    f.capacity_path.write_text(CAP)
    f.policy_path.write_text(POLICY)
    f.objectives_path.write_text(objectives)
    return f


def control(tmp: Path, acceptance=None) -> str:
    p = tmp / "control.json"
    p.write_text(json.dumps({"worker": {"*": "submit"},
                             "review": {"*": "accept"},
                             "approver": {"*": "accept"},
                             "acceptance": acceptance or {"*": "accept"}}))
    return str(p)


def runner(f: Codic, ctrl: str) -> Runner:
    return Runner(Controller(f), MockBackend(f.sessions_dir),
                  control=ctrl, cwd=str(f.root), max_workers=3, bin_path=BIN)


def run_until(r: Runner, pred, ticks=600):
    for i in range(ticks):
        r.tick()
        st = r.c.state()
        if pred(st):
            return st
        time.sleep(0.02)
    return r.c.state()


def add(c: Controller, tid, *, files=("product.py",), objective="m1"):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=list(files), deps=[],
                 priority=0, actor=MAINT, objective=objective)


def full_cycle(c: Controller, tid, commit="c1"):
    cl = c.claim(f"c-{tid}", tid, worker="w1", actor=IMPL, session=f"w-{tid}")
    ep = cl.result["lease_epoch"]
    c.submit(f"s-{tid}", tid, worker="w1", lease_epoch=ep, commit=commit,
             evidence=f"ev-{tid}", actor=IMPL)
    c.verdict(f"v-{tid}", tid, reviewer="r1", decision="accept", findings=[],
              review_of=commit, model_id="r", actor=REV)
    c.approve(f"a-{tid}", tid, approver="a1", decision="accept", findings=[],
              review_of=commit, model_id="a", actor=APP)
    c.merge_start(f"ms-{tid}", tid, actor=MAINT)
    c.merge_complete(f"mc-{tid}", tid, merge_commit=commit, actor=MAINT)


MILESTONE = """
[[objective]]
id = "m1"
title = "Milestone one"
tickets = ["T1"]
kind = "milestone"
acceptance = ["true"]
role = "integrator"
"""

PROJECT = MILESTONE + """
[[objective]]
id = "project"
title = "Product"
kind = "project"
deps = ["m1"]
spec = "SPEC.md"
acceptance = ["python3 product.py"]
role = "integrator"
"""


def prog(f: Codic, c: Controller, oid: str) -> dict:
    return next(p for p in obj_mod.report(c.state(), obj_mod.load(f.objectives_path))
                if p["id"] == oid)


def t_done_tickets_are_not_acceptance(tmp):
    f = project(tmp, MILESTONE)
    c = Controller(f)
    add(c, "T1")
    full_cycle(c, "T1")
    p = prog(f, c, "m1")
    assert p["met"] is False, p
    assert p["accepted"] is False and p["gated"] is True, p
    assert p["all_done"] is True and p["ready"] is True, p
    assert p["gate"] is None, p
    planning = importlib.import_module("codic.planning")
    assert planning.exhausted(c.state(), [p]) is False, \
        "a ready acceptance gate is controller work, not exhaustion"
    obj = next(o for o in obj_mod.load(f.objectives_path) if o.id == "m1")
    state = c.state()
    scope = obj_mod.scope_digest(state, obj)
    c.add_ticket("gate", "gate-m1-1", title="Accept m1", role="integrator",
                 question="cohesive?", acceptance="independent evidence",
                 files=[], deps=["T1"], priority=0, actor=MAINT, objective="m1",
                 kind="acceptance", gate_for="m1", scope_digest=scope,
                 spec=str(f.repo / "SPEC.md"), commands=["true"], attempt=1)
    cl = c.claim("c-gate", "gate-m1-1", worker="i1", actor=INTEG,
                 session="gate-m1-1")
    c.acceptance_evidence("ae", "gate-m1-1", worker="i1",
                          lease_epoch=cl.result["lease_epoch"], commit="c1",
                          evidence="commands passed", ok=True, actor=INTEG)
    c.acceptance_decide("acc", "gate-m1-1", worker="i1",
                        lease_epoch=cl.result["lease_epoch"], decision="accept",
                        reason="integrated product works", evidence="commands passed",
                        commit="c1", actor=INTEG)
    p = prog(f, c, "m1")
    assert p["met"] is True and p["accepted"] is True, p
    assert c.state().get("gate-m1-1").status == "done"


def t_failed_commands_cannot_be_accepted(tmp):
    f = project(tmp, MILESTONE)
    c = Controller(f)
    add(c, "T1")
    full_cycle(c, "T1")
    obj = next(o for o in obj_mod.load(f.objectives_path) if o.id == "m1")
    c.add_ticket("gate", "gate-m1-1", title="Accept m1", role="integrator",
                 question="cohesive?", acceptance="evidence", files=[],
                 deps=["T1"], priority=0, actor=MAINT, objective="m1",
                 kind="acceptance", gate_for="m1",
                 scope_digest=obj_mod.scope_digest(c.state(), obj),
                 spec=str(f.repo / "SPEC.md"), commands=["false"], attempt=1)
    cl = c.claim("c-gate", "gate-m1-1", worker="i1", actor=INTEG, session="gate")
    c.acceptance_evidence("ae", "gate-m1-1", worker="i1",
                          lease_epoch=cl.result["lease_epoch"], commit="c1",
                          evidence="exit: 1", ok=False, actor=INTEG)
    out = c.acceptance_decide(
        "acc", "gate-m1-1", worker="i1", lease_epoch=cl.result["lease_epoch"],
        decision="accept", reason="agent says fine", evidence="exit: 1",
        commit="c1", actor=INTEG)
    assert out.result["decision"] == "reject", out.result
    t = c.state().get("gate-m1-1")
    assert t.status == "cancelled"
    assert "commands did not pass" in str(t.findings), t.findings
    assert prog(f, c, "m1")["met"] is False


def t_gates_scheduled_at_boundary_project_last(tmp):
    f = project(tmp, PROJECT)
    c = Controller(f)
    add(c, "T1")
    r = runner(f, control(tmp))
    st = run_until(r, lambda s: (s.get("gate-m1-1") or type("X", (), {"status": ""})).status == "done")
    assert st.get("gate-m1-1") and st.get("gate-m1-1").status == "done", st.tickets
    st = run_until(r, lambda s: (s.get("gate-project-1") or type("X", (), {"status": ""})).status == "done")
    assert st.get("gate-project-1") and st.get("gate-project-1").status == "done"
    assert prog(f, c, "m1")["met"] and prog(f, c, "project")["met"]
    gates = [t for t in st.tickets.values() if t.contract.get("kind") == "acceptance"]
    assert len(gates) == 2, gates
    assert (st.get("gate-project-1").created_seq
            > st.get("gate-m1-1").created_seq), "project gate follows milestone acceptance"
    ev = (f.evidence_dir / gates[0].evidence).read_text()
    assert "# Acceptance evidence" in ev and "$ true" in ev, ev
    assert "timeout bound" in ev, "gate evidence must name its effective bound (#144)"


def t_rejection_proposes_corrective_then_reassesses(tmp):
    f = project(tmp, MILESTONE)
    c = Controller(f)
    add(c, "T1")
    corrective = {"add": [{"id": "T2", "title": "repair cohesion",
                           "role": "implementer", "question": "fix gap",
                           "acceptance": "true", "files": ["product.py"],
                           "deps": [], "priority": 0, "objective": "m1"}]}
    ctrl = control(tmp, {
        "gate-m1-1": {"decision": "reject", "reason": "no executable workflow",
                      "corrective": corrective},
        "*": "accept"})
    r = runner(f, ctrl)
    st = run_until(r, lambda s: (s.get("gate-m1-2") or type("X", (), {"status": ""})).status == "done")
    assert st.get("gate-m1-1").status == "cancelled", st.tickets
    assert st.get("gate-m1-2").created_seq > st.get("gate-m1-1").created_seq
    assert st.get("T2") and st.get("T2").status == "done", st.tickets
    assert st.get("gate-m1-2") and st.get("gate-m1-2").status == "done"
    assert prog(f, c, "m1")["met"] is True
    assert "no executable workflow" in str(st.get("gate-m1-1").findings)


def t_failed_evidence_does_not_loop(tmp):
    f = project(tmp, MILESTONE.replace('["true"]', '["false"]'))
    c = Controller(f)
    add(c, "T1")
    r = runner(f, control(tmp))
    st = run_until(r, lambda s: (s.get("gate-m1-1") or type("X", (), {"status": ""})).status == "cancelled")
    assert st.get("gate-m1-1").status == "cancelled", st.tickets
    for _ in range(20):
        r.tick()
        time.sleep(0.01)
    st = c.state()
    gates = [t for t in st.tickets.values() if t.contract.get("kind") == "acceptance"]
    assert len(gates) == 1, [g.id for g in gates]
    assert st.get("gate-project-1") is None, "no project gate while a milestone is unaccepted"
    p = prog(f, c, "m1")
    assert p["met"] is False and p["ready"] is False and p["attempts"] == 1, p
    blockers = importlib.import_module("codic.blockers")
    laws = importlib.import_module("codic.laws")
    declared = obj_mod.load(f.objectives_path)
    needs, sig = c.needs_planning(st)
    assert needs is True, "a failed gate with no new work must trigger planning"
    human = blockers.compute(st, capacity=c.capacity, policy=c.policy,
                             laws_list=laws.load(f.laws_dir),
                             objectives_declared=declared)
    assert ("acceptance_failed", "objective m1") not in {
        (b["kind"], b["subject"]) for b in human}, human
    operational = blockers.operational(
        st, capacity=c.capacity, policy=c.policy,
        laws_list=laws.load(f.laws_dir), objectives_declared=declared)
    assert any(o["kind"] == "planning_pending" for o in operational), operational
    c.plan_trigger("pt", sig=sig, actor=PLANNER)
    st = c.state()
    human = blockers.compute(st, capacity=c.capacity, policy=c.policy,
                             laws_list=laws.load(f.laws_dir),
                             objectives_declared=declared)
    assert ("acceptance_failed", "objective m1") in {
        (b["kind"], b["subject"]) for b in human}, human
    assert c.needs_planning(c.state())[0] is False, "same failure must not re-trigger"


def t_scope_change_cancels_stale_acceptance(tmp):
    f = project(tmp, MILESTONE)
    c = Controller(f)
    add(c, "T1")
    full_cycle(c, "T1")
    obj = next(o for o in obj_mod.load(f.objectives_path) if o.id == "m1")
    scope = obj_mod.scope_digest(c.state(), obj)
    c.add_ticket("gate", "gate-m1-1", title="Accept m1", role="integrator",
                 question="cohesive?", acceptance="evidence", files=[],
                 deps=["T1"], priority=0, actor=MAINT, objective="m1",
                 kind="acceptance", gate_for="m1", scope_digest=scope,
                 spec=str(f.repo / "SPEC.md"), commands=["true"], attempt=1)
    cl = c.claim("c-gate", "gate-m1-1", worker="i1", actor=INTEG, session="gate")
    c.acceptance_evidence("ae", "gate-m1-1", worker="i1",
                          lease_epoch=cl.result["lease_epoch"], commit="c1",
                          evidence="old commands", ok=True, actor=INTEG)
    add(c, "T2")   # scope changes while the gate is open
    out = c.acceptance_decide(
        "acc", "gate-m1-1", worker="i1", lease_epoch=cl.result["lease_epoch"],
        decision="accept", reason="old product", evidence="old commands", commit="c1",
        actor=INTEG)
    assert out.result["stale"] is True and out.result["decision"] == "reject", out.result
    t = c.state().get("gate-m1-1")
    assert t.status == "cancelled" and "scope changed" in str(t.findings), t.findings
    assert prog(f, c, "m1")["met"] is False


def t_objective_config_roundtrip(tmp):
    plan = [
        {"id": "m1", "title": "M", "kind": "milestone", "tickets": ["T1"],
         "acceptance": ["true"], "role": "integrator"},
        {"id": "project", "title": "P", "kind": "project", "deps": ["m1"],
         "spec": "SPEC.md", "acceptance": ["python3 product.py"],
         "role": "integrator", "max_attempts": 2, "acceptance_timeout": 90},
    ]
    objs = obj_mod.from_plan(plan)
    text = obj_mod.render(objs)
    f = Codic(tmp / ".codic")
    f.ensure()
    f.objectives_path.write_text(text)
    loaded = obj_mod.load(f.objectives_path)
    assert [o.id for o in loaded] == ["m1", "project"]
    assert loaded[1].kind == "project" and loaded[1].max_attempts == 2
    assert loaded[1].acceptance_timeout == 90, "bound must round-trip (#144)"
    assert loaded[0].acceptance_timeout == 0
    assert loaded[1].deps == ["m1"] and loaded[0].acceptance == ["true"]
    try:
        obj_mod.from_plan([{"id": "project", "kind": "project"}])
        raise AssertionError("a project without acceptance commands must be refused")
    except obj_mod.ObjectiveError:
        pass


# -- issue #144: the acceptance bound ----------------------------------------

def t_acceptance_timeout_precedence(tmp):
    f = project(tmp, MILESTONE)
    c = Controller(f)
    add(c, "T1")
    full_cycle(c, "T1")
    r = runner(f, control(tmp))
    created = r._acceptance()
    assert created == ["gate-m1-1"], created
    gate = c.state().get("gate-m1-1")
    assert gate.contract.get("acceptance_timeout") == 0
    # default: the integration bound (CAP has none -> 300)
    assert r._prepare_acceptance(gate, 1, 1, "s-1")
    plan = json.loads((f.state / "acceptance" / "gate-m1-1-e1.plan.json").read_text())
    assert plan["timeout"] == 300, plan
    # capacity [integration].timeout_secs is the inherited bound
    f.capacity_path.write_text(CAP + "\n[integration]\ntimeout_secs = 7\n")
    r2 = runner(f, control(tmp))          # capacity is read at controller init
    assert r2._prepare_acceptance(gate, 1, 1, "s-1")
    plan = json.loads((f.state / "acceptance" / "gate-m1-1-e1.plan.json").read_text())
    assert plan["timeout"] == 7, plan
    # an explicit contract bound wins (the gate ticket the planner would pin)
    # #273: the digest must be the live one - a gate whose scope digest is
    # stale is now cancelled before dispatch, so a dummy digest would never
    # reach the timeout path this test exercises.
    c2 = Controller(f)
    obj2 = next(o for o in obj_mod.load(f.objectives_path) if o.id == "m1")
    c2.add_ticket("gate-x", "gate-m1-2", title="g", role="integrator",
                  question="Q?", acceptance="A?", files=[], deps=[],
                  actor=MAINT, objective="m1", kind="acceptance",
                  gate_for="m1", scope_digest=obj_mod.scope_digest(c2.state(), obj2),
                  commands=["true"], acceptance_timeout=45)
    gate2 = c2.state().get("gate-m1-2")
    assert r._prepare_acceptance(gate2, 1, 1, "s-2")
    plan = json.loads((f.state / "acceptance" / "gate-m1-2-e1.plan.json").read_text())
    assert plan["timeout"] == 45, plan


def t_objective_bound_reaches_gate_and_evidence(tmp):
    milestone = MILESTONE.replace('role = "integrator"',
                                  'role = "integrator"\nacceptance_timeout = 33')
    f = project(tmp, milestone)
    c = Controller(f)
    add(c, "T1")
    full_cycle(c, "T1")
    r = runner(f, control(tmp))
    assert r._acceptance() == ["gate-m1-1"]
    gate = c.state().get("gate-m1-1")
    assert gate.contract.get("acceptance_timeout") == 33, gate.contract


def t_successes_do_not_consume_gate_allowance(tmp):
    obj_txt = MILESTONE.replace('role = "integrator"',
                                'role = "integrator"\nmax_attempts = 2')
    f = project(tmp, obj_txt)
    c = Controller(f)
    add(c, "T1")
    full_cycle(c, "T1")

    def load_obj():
        return next(x for x in obj_mod.load(f.objectives_path) if x.id == "m1")

    def prog():
        return obj_mod.progress(c.state(), load_obj())

    def gate(gid, ok):
        o = load_obj()
        c.add_ticket(f"g-{gid}", gid, title="Accept m1", role="integrator",
                     question="cohesive?", acceptance="evidence", files=[],
                     deps=["T1"], priority=0, actor=MAINT, objective="m1",
                     kind="acceptance", gate_for="m1",
                     scope_digest=obj_mod.scope_digest(c.state(), o),
                     spec=str(f.repo / "SPEC.md"), commands=["x"], attempt=1)
        cl = c.claim(f"c-{gid}", gid, worker="i1", actor=INTEG, session=gid)
        ep = cl.result["lease_epoch"]
        c.acceptance_evidence(f"ae-{gid}", gid, worker="i1", lease_epoch=ep,
                              commit="c1", evidence="e", ok=ok, actor=INTEG)
        c.acceptance_decide(f"ad-{gid}", gid, worker="i1", lease_epoch=ep,
                            decision="accept", reason="r", evidence="e",
                            commit="c1", actor=INTEG)

    def amend(cmd):
        f.objectives_path.write_text(obj_txt.replace(
            'acceptance = ["true"]', f'acceptance = ["{cmd}"]'))

    gate("gate-m1-1", ok=True)
    p = prog()
    assert p["met"] is True and p["accepted"] is True, p

    # a failed gate at question B blocks only question B
    amend("true #b")
    gate("gate-m1-2", ok=False)
    p = prog()
    assert p["met"] is False and p["attempts"] == 1, p
    assert p["ready"] is False and p["blocked_reason"], p

    # a different acceptance question is a fresh budget: one success and one
    # failure elsewhere must not consume it
    amend("true #c")
    p = prog()
    assert p["ready"] is True, f"a new scope must reopen gating: {p}"
    gate("gate-m1-3", ok=False)

    # restoring a question reopens it while budget remains; failures of that
    # same question accumulate to the bound
    amend("true #b")
    p = prog()
    assert p["ready"] is True, f"one prior failure leaves budget: {p}"
    gate("gate-m1-4", ok=False)
    p = prog()
    assert p["ready"] is False and "2 times" in p["blocked_reason"], p
    assert prog()["gate"]["attempts"] == 4  # history still shows every gate


def t_empty_objective_is_not_gated(tmp):
    # A milestone objective with acceptance but no linked tickets has
    # delivered nothing: gating an empty scope spends the retry budget -
    # and for device-gated projects, exclusive resources - on a question
    # no work has earned. ready may be vacuously true; the gate candidate
    # must still refuse. (Project objectives are unchanged: they may stand
    # for the whole product or be represented by their deps.)
    objsrc = """
[[objective]]
id = "m1"
title = "Milestone one"
kind = "milestone"
acceptance = ["true"]
role = "integrator"
"""
    f = project(tmp, objsrc)
    c = Controller(f)
    obj = next(o for o in obj_mod.load(f.objectives_path) if o.id == "m1")
    p = prog(f, c, "m1")
    assert p["total"] == 0 and p["ready"] is True, p
    assert obj_mod.gate_candidate(c.state(), obj, p) is None, \
        "an objective with no delivered work must not be gated"


if __name__ == "__main__":
    for name, fn in [
        ("done tickets are not milestone acceptance", t_done_tickets_are_not_acceptance),
        ("failed commands cannot be accepted", t_failed_commands_cannot_be_accepted),
        ("gates at boundary; project gate after milestone", t_gates_scheduled_at_boundary_project_last),
        ("rejection proposes corrective work then reassesses", t_rejection_proposes_corrective_then_reassesses),
        ("failed evidence does not loop; planning fires once", t_failed_evidence_does_not_loop),
        ("scope change cancels stale acceptance", t_scope_change_cancels_stale_acceptance),
        ("objective acceptance config round-trips", t_objective_config_roundtrip),
        ("successes do not consume gate allowance", t_successes_do_not_consume_gate_allowance),
        ("acceptance timeout precedence contract>capacity>default (#144)", t_acceptance_timeout_precedence),
        ("objective bound reaches the gate contract (#144)", t_objective_bound_reaches_gate_and_evidence),
        ("empty objective is never gated", t_empty_objective_is_not_gated),
    ]:
        check(name, fn)
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("\nALL PASSED")
