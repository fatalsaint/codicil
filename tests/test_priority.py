#!/usr/bin/env python3
"""Ticket priority classes, effective inheritance and scheduler ordering.

Run: python3 tests/test_priority.py
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import cli, eligibility, projections  # noqa: E402
from codic_fleet import cli as fcli
from codic_fleet.agent_worker import _build_planner_prompt  # noqa: E402
from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.model import State, Ticket  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
from codic_fleet import spend as fleet_spend  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "a1"}
BIN = str(REPO / "bin" / "codic")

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
[models.paid]
family = "pf"
provider = "p"
cost = "prepaid"
[roles.implementer]
models = ["free"]
[roles.reviewer]
models = ["rev"]
[roles.approver]
models = ["app"]
[roles.integrator]
models = ["app"]
[roles.paidrole]
models = ["paid"]
[priority]
default = "normal"
[priority.classes]
low = -10
normal = 5
high = 50
urgent = 500
"""

FAILURES: list[str] = []


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-prio-"))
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


def ctl(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    c = Controller(f)
    fleet_install(c)
    return f, c


def add(c, tid, *, priority=None, deps=(), role="implementer"):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role=role, question="Q?",
                 acceptance="true", files=[f"src/{tid}.py"], deps=list(deps),
                 priority=priority, actor=MAINT)


def reject(fn, needle=""):
    try:
        fn()
    except Rejection as e:
        assert needle in str(e), str(e)
        return
    raise AssertionError(f"expected rejection containing {needle!r}")


def t_config_and_default(tmp):
    f, c = ctl(tmp)
    cap = c.capacity
    assert cap.priority_default == "normal", cap.priority_default
    assert cap.priority_classes == {"low": -10, "normal": 5, "high": 50,
                                    "urgent": 500}, cap.priority_classes
    assert cap.priority_value(None) == 5
    assert cap.priority_value("urgent") == 500
    assert cap.priority_value(50) == 50
    assert cap.priority_class_name(50) == "high"
    add(c, "A")
    t = c.state().get("A")
    assert t.priority == 5, t.priority
    assert t.priority_class == "normal", t.priority_class


def t_priority_fifo(tmp):
    f, c = ctl(tmp)
    add(c, "A", priority="low")
    add(c, "B", priority="high")
    add(c, "C", priority="high")
    ids = [t.id for t in eligibility.claimable(c.state())]
    assert ids == ["B", "C", "A"], ids


def t_effective_inheritance(tmp):
    f, c = ctl(tmp)
    add(c, "A")
    add(c, "B", priority="urgent", deps=["A"])
    add(c, "C", priority="urgent", deps=["B"])
    add(c, "D")
    st = c.state()
    eff = eligibility.effective_priorities(st)
    assert eff["A"] == 500, eff
    assert eff["B"] == 500, eff
    assert eff["C"] == 500, eff
    assert eff["D"] == 5, eff
    ids = [t.id for t in eligibility.claimable(st)]
    assert ids == ["A", "D"], ids


def t_journal_and_surfaces(tmp):
    f, c = ctl(tmp)
    add(c, "A")
    add(c, "B", priority="urgent", deps=["A"])
    adds = [e for e in Journal(f.events_dir).read() if e.type == "ticket.add"]
    assert adds[0].payload["priority_class"] == "normal", adds[0].payload
    c.set_priority("sp", "A", priority="high", actor=MAINT)
    changed = [e for e in Journal(f.events_dir).read()
               if e.type == "ticket.priority"]
    assert changed[-1].payload == {"priority": 50, "priority_class": "high"},         changed[-1].payload
    st = c.state()
    projections.render(f, st, capacity=c.capacity)
    board = f.board_path.read_text()
    assert "priority high=50" in board, board
    assert "effective urgent=500" in board, board
    md = (f.tickets_dir / "A.md").read_text()
    assert 'effective_priority: 500' in md, md
    assert 'effective_priority_class: "urgent"' in md, md

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert fcli.cmd_status(f, SimpleNamespace()) == 0
    status = json.loads(buf.getvalue())
    ranked = {r["id"]: r for r in status["priorities"]["tickets"]}
    assert ranked["A"]["declared"] == 50, ranked
    assert ranked["A"]["effective"] == 500, ranked
    assert ranked["A"]["effective_class"] == "urgent", ranked

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert cli.cmd_ticket_show(f, SimpleNamespace(id="A")) == 0
    shown = json.loads(buf.getvalue())
    assert shown["priority"] == 50 and shown["priority_class"] == "high", shown
    assert shown["effective_priority"] == 500, shown
    assert shown["effective_priority_class"] == "urgent", shown


def t_non_preemptive(tmp):
    f, c = ctl(tmp)
    add(c, "A")
    out = c.claim("c-A", "A", worker="w1", actor=IMPL, session="w-A")
    epoch = out.result["lease_epoch"]
    c.set_priority("p1", "A", priority="urgent", actor=MAINT)
    st = c.state()
    t = st.get("A")
    assert t.status == "implementing" and t.lease_epoch == epoch, t.projection()
    assert t.priority == 500, t.priority
    # A priority-only amendment is a priority transition, not a contract
    # amendment: it must not fence the active lease.
    c.amend_ticket("p2", "A", priority="low", actor=MAINT)
    st = c.state()
    t = st.get("A")
    assert t.status == "implementing" and t.lease_epoch == epoch, t.projection()
    assert t.priority == -10, t.priority
    evs = [e.type for e in Journal(f.events_dir).read()]
    assert "ticket.amend" not in evs, evs
    assert evs.count("ticket.priority") == 2, evs
    add(c, "B", priority="high")
    assert [x.id for x in eligibility.claimable(c.state())] == ["B"]


def t_priority_cannot_override(tmp):
    f, c = ctl(tmp)
    add(c, "A")
    add(c, "B", priority="urgent", deps=["A"])
    reject(lambda: c.claim("c-B", "B", worker="w1", actor=IMPL, session="w-B"),
           "blocked on A")
    add(c, "C", priority="urgent", role="paidrole")
    reject(lambda: c.claim("c-C", "C", worker="w1", actor=IMPL, session="w-C"),
           "authority")
    add(c, "D", priority="low")
    out = c.claim("c-D", "D", worker="w1", actor=IMPL, session="w-D")
    assert out.result["ticket"] == "D"


def t_stage_order(tmp):
    f, c = ctl(tmp)

    def t(tid, priority, status, seq):
        return Ticket(id=tid, title=tid, role="implementer", priority=priority,
                      contract={}, contract_digest="", status=status,
                      created_seq=seq)

    st = State(tickets={"A": t("A", 5, "review_ready", 1),
                        "B": t("B", 50, "review_ready", 2),
                        "C": t("C", -10, "approval_ready", 3),
                        "D": t("D", 50, "merge_ready", 4)})
    assert [x.id for x in eligibility.priority_order(
        st, [st.tickets["A"], st.tickets["B"]])] == ["B", "A"]
    assert [x.id for x in eligibility.priority_order(
        st, [st.tickets["C"], st.tickets["D"]])] == ["D", "C"]


def t_runner_review_priority(tmp):
    f, c = ctl(tmp)
    add(c, "A", priority="low")
    add(c, "B", priority="high")
    for tid in ("A", "B"):
        out = c.claim(f"c-{tid}", tid, worker=f"w{tid}", actor=IMPL,
                      session=f"w-{tid}")
        c.submit(f"s-{tid}", tid, worker=f"w{tid}",
                 lease_epoch=out.result["lease_epoch"], commit=f"c{tid}",
                 evidence=f"e{tid}", actor=IMPL)
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.root),
               max_workers=2, bin_path=BIN)
    calls: list[str] = []
    r._launch = lambda session, cmd, env: calls.append(session) or True
    launched = r._dispatch_reviews()
    assert launched == ["B", "A"], (launched, calls)


def t_runner_approval_and_merge_priority(tmp):
    f, c = ctl(tmp)
    add(c, "A", priority="low")
    add(c, "B", priority="high")
    for tid in ("A", "B"):
        out = c.claim(f"c-{tid}", tid, worker=f"w{tid}", actor=IMPL,
                      session=f"w-{tid}")
        c.submit(f"s-{tid}", tid, worker=f"w{tid}",
                 lease_epoch=out.result["lease_epoch"], commit=f"c{tid}",
                 evidence=f"e{tid}", actor=IMPL)
        c.verdict(f"v-{tid}", tid, reviewer="r1", decision="accept",
                  findings=[], review_of=f"c{tid}", model_id="rev", actor=REV)
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.root),
               max_workers=2, bin_path=BIN)
    calls: list[str] = []
    r._launch = lambda session, cmd, env: calls.append(session) or True
    assert r._dispatch_approvals() == ["B", "A"], calls

    for tid in ("A", "B"):
        c.approve(f"a-{tid}", tid, approver="a1", decision="accept",
                  findings=[], review_of=f"c{tid}", model_id="app", actor=APP)

    class FakeMerge:
        def __init__(self):
            self.calls: list[str] = []
            self.landed: set[str] = set()

        def integrate(self, tid, commit, target):
            self.calls.append(tid)
            self.landed.add(commit)
            return SimpleNamespace(ok=True, merge_commit=f"m{tid}", evidence="")

        def contains(self, commit, target):
            return commit in self.landed

    fake = FakeMerge()
    r2 = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.root),
                max_workers=2, bin_path=BIN, merge_backend=fake)
    assert r2._merge() == ["B", "A"], fake.calls
    assert fake.calls == ["B", "A"], fake.calls


def t_deferred_launch_priority(tmp):
    # After #127 the resource pass launches ONLY workers deferred behind a
    # pre-exec readiness hook, highest priority first. An ordinary dead
    # worker must not be relaunched here: the reconciler fences it and the
    # normal dispatch re-dispatches (on the interactive backend a blind
    # relaunch crashed the runner).
    from datetime import timedelta
    from codic.controller import _fmt, _parse
    from codic.fs import now_utc
    SUP = {"role": "supervisor", "id": "test"}
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP + """
[resources.gpu]
capacity = 2
[resources.gpu.hooks]
pre_exec = ["true"]
""")
    c = Controller(f)
    fleet_install(c)
    add(c, "A", priority="low")
    add(c, "B", priority="high")
    add(c, "C")  # ordinary ticket: no resource, no hook
    for tid in ("A", "B", "C"):
        c.claim(f"c-{tid}", tid, worker=f"w{tid}", actor=IMPL,
                session=f"w-{tid}", resources=["gpu"] if tid != "C" else [])
    c.resource_acquire("ag-gpu", "gpu", session="w-A",
                       deadline=_fmt(_parse(now_utc()) + timedelta(seconds=60)),
                       actor=SUP)
    c.resource_ready("rdy-gpu", "gpu", actor=SUP)
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.root),
               max_workers=2, bin_path=BIN)
    for tid in ("A", "B", "C"):
        r.intents.record(f"launch-{tid}", kind="worker", ticket=tid,
                         session=f"w-{tid}", cmd=[], cwd=str(f.root), env={})
    calls: list[str] = []
    r._launch = lambda session, cmd, env: calls.append(session) or True
    assert r._resources() == ["launch:B", "launch:A"], calls
    assert calls == ["w-B", "w-A"], \
        f"deferred launches keep priority order; C must not be relaunched: {calls}"


def t_proposal_and_planner(tmp):
    f, c = ctl(tmp)
    c.propose("prop", adds=[{
        "id": "P", "title": "planned", "role": "implementer",
        "question": "Q?", "acceptance": "true", "files": ["p.py"],
        "deps": [], "priority": "urgent", "objective": "",
    }], amends=[], actor=MAINT)
    t = c.state().get("P")
    assert t.priority == 500 and t.priority_class == "urgent", t.projection()
    plan = [e for e in Journal(f.events_dir).read() if e.type == "plan.apply"][-1]
    assert plan.payload["adds"][0]["priority_class"] == "urgent", plan.payload
    prompt = _build_planner_prompt("SPEC", ["implementer"], "",
                                   c.capacity.priority_classes,
                                   c.capacity.priority_default)
    assert "urgent=500" in prompt, prompt
    assert "Default: normal" in prompt, prompt
    assert "priority only orders" in prompt.lower(), prompt


def t_priority_validation(tmp):
    f, c = ctl(tmp)
    reject(lambda: add(c, "X", priority="does-not-exist"), "unknown priority")
    bad = CAP.replace("high = 50", 'high = "high"')
    f.capacity_path.write_text(bad)
    from codic.capacity import Capacity, CapacityError
    try:
        Capacity.load(f.capacity_path)
    except CapacityError as e:
        assert "integer" in str(e), str(e)
    else:
        raise AssertionError("non-integer priority class must be refused")


if __name__ == "__main__":
    for name, fn in [
        ("configurable classes and normal default", t_config_and_default),
        ("highest priority then FIFO", t_priority_fifo),
        ("transitive effective priority through dependents", t_effective_inheritance),
        ("journal and declared/effective surfaces", t_journal_and_surfaces),
        ("priority changes are non-preemptive", t_non_preemptive),
        ("priority cannot override gates", t_priority_cannot_override),
        ("priority order reaches later lifecycle stages", t_stage_order),
        ("runner dispatches reviews highest priority first", t_runner_review_priority),
        ("runner approves and merges highest priority first",
         t_runner_approval_and_merge_priority),
        ("deferred implementation launches keep priority order",
         t_deferred_launch_priority),
        ("planner/proposal assign classes", t_proposal_and_planner),
        ("priority config and input validation", t_priority_validation),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  {x}")
        sys.exit(1)
    print("ALL PASSED")
