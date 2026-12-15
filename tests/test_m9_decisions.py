#!/usr/bin/env python3
"""M9 human decisions: operational vs human, stable journaled ids, notifications.

Run: python3 tests/test_m9_decisions.py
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

from codic import blockers, laws, objectives  # noqa: E402
from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
CONT = {"role": "controller", "id": "test"}
PLANNER = {"role": "planner", "id": "test"}
BIN = str(REPO / "bin" / "codic")

CAP = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.i]
family = "i"
provider = "p"
cost = "free"
[models.g]
family = "g"
provider = "p"
cost = "free"
[roles.implementer]
models = ["i"]
[roles.integrator]
models = ["g"]
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m9-"))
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


def ctl(tmp: Path, objectives_text: str = "", extra: str = "") -> tuple[Codic, Controller]:
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP + extra)
    f.objectives_path.write_text(objectives_text)
    return f, Controller(f)


def add(c: Controller, tid: str):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 priority=0, actor=MAINT)


def human(c: Controller, f: Codic) -> list[dict]:
    return blockers.compute(
        c.state(), capacity=c.capacity, policy=c.policy,
        laws_list=laws.load(f.laws_dir),
        objectives_declared=objectives.load(f.objectives_path))


def operational(c: Controller, f: Codic) -> list[dict]:
    return blockers.operational(
        c.state(), capacity=c.capacity, policy=c.policy,
        laws_list=laws.load(f.laws_dir),
        objectives_declared=objectives.load(f.objectives_path))


def t_planner_pending_is_not_human(tmp):
    f, c = ctl(tmp, '[[objective]]\nid = "o"\ntickets = ["9"]\n')
    assert human(c, f) == [], "planner-resolvable exhaustion must not be human"
    ops = operational(c, f)
    assert any(x["kind"] == "planning_pending" for x in ops), ops
    assert not blockers.sync(c, human(c, f), actor=CONT)
    assert c.state().decisions == {}
    needs, sig = c.needs_planning(c.state())
    assert needs is True
    c.plan_trigger("pt", sig=sig, actor=PLANNER)
    hs = human(c, f)
    assert any(x["kind"] == "objective_stagnation" for x in hs), hs
    assert blockers.sync(c, hs, actor=CONT)
    rec = c.state().decisions[hs[0]["id"]]
    assert rec["severity"] == "warning" and rec["opened_at"]
    assert human(c, f)[0]["created_at"] == rec["opened_at"]


def t_stable_id_ack_and_resolution(tmp):
    f, c = ctl(tmp)
    add(c, "1")
    c.quarantine("q", "1", reason="orphan worker", actor=MAINT)
    first = human(c, f)
    assert len(first) == 1 and first[0]["severity"] == "critical", first
    did = first[0]["id"]
    assert human(c, f)[0]["id"] == did, "decision identity must be stable"
    blockers.sync(c, first, actor=CONT)
    rec = c.state().decisions[did]
    assert rec["status"] == "open" and rec["opened_at"]
    c.decision_ack("ack", did, action=first[0]["action"], actor=MAINT)
    assert c.state().decisions[did]["ack_action"] == first[0]["action"]
    c.resume("r", "1", actor=MAINT)
    blockers.sync(c, human(c, f), actor=CONT)
    rec = c.state().decisions[did]
    assert rec["status"] == "resolved" and rec["resolved_at"], rec
    kinds = [e.type for e in c.journal.read()]
    assert "decision.open" in kinds and "decision.ack" in kinds
    assert "decision.resolve" in kinds


def wait_file(path: Path, timeout=5.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if path.exists() and path.stat().st_size > 0:
                json.loads(path.read_text())
                return True
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    return False


def runner(f: Codic) -> Runner:
    return Runner(Controller(f), MockBackend(f.sessions_dir),
                  cwd=str(f.root), max_workers=2, bin_path=BIN)


def t_notification_once_and_resource_incident(tmp):
    out = tmp / "notify.json"
    f, c = ctl(tmp, extra=f'\n[notifications]\ncommand = "cat > {out}"\ntimeout_secs = 5\n')
    add(c, "1")
    c.quarantine("q", "1", reason="orphan", actor=MAINT)
    r = runner(f)
    r.tick()
    assert wait_file(out), "notification hook did not run"
    event = json.loads(out.read_text())
    assert event["event"] == "decision"
    assert event["decision"]["id"].startswith("dec-quarantine-")
    assert event["decision"]["severity"] == "critical"
    n = len(c.state().notifications)
    r.tick()
    assert len(c.state().notifications) == n, "notification must dedupe"

    # A failed delivery is recorded before launch and never disrupts the fleet.
    f.capacity_path.write_text(CAP + '\n[notifications]\ncommand = "false"\n')
    add(c, "2")
    c.quarantine("q2", "2", reason="second orphan", actor=MAINT)
    r.tick()
    assert any(k.startswith("decision:") for k in c.state().notifications)

    # A resource quarantine is a critical incident notification.
    out2 = tmp / "incident.json"
    f.capacity_path.write_text(CAP + f'\n[resources.gpu0]\nexclusive = true\n'
                               f'\n[notifications]\ncommand = "cat > {out2}"\n')
    c2 = Controller(f)
    c2.resource_quarantine("rq", "gpu0", reason="restore failed", actor=MAINT)
    r2 = runner(f)
    r2.tick()
    assert wait_file(out2), "resource incident notification did not run"
    incident = json.loads(out2.read_text())
    assert incident["event"] == "resource_incident", incident
    assert incident["decision"]["severity"] == "critical"


def t_project_completion_notification(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "SPEC.md").write_text("# Spec\n")
    (f.repo / "product.py").write_text("print('ok')\n")
    subprocess.run(["git", "init", "-q"], cwd=f.repo)
    for args in (["add", "-A"],):
        subprocess.run(["git", "-C", str(f.repo), "-c", "user.email=t@e",
                        "-c", "user.name=t", *args], capture_output=True)
    subprocess.run(["git", "-C", str(f.repo), "-c", "user.email=t@e",
                    "-c", "user.name=t", "commit", "-qm", "seed"],
                   capture_output=True)
    out = tmp / "complete.json"
    f.capacity_path.write_text(CAP + f'\n[notifications]\ncommand = "cat > {out}"\n')
    f.policy_path.write_text('[amendment]\nauto = "all"\nscope_files = ["*"]\n')
    f.objectives_path.write_text(
        '[[objective]]\nid = "project"\ntitle = "P"\nkind = "project"\n'
        'spec = "SPEC.md"\nacceptance = ["true"]\nrole = "integrator"\n')
    ctrl = tmp / "control.json"
    ctrl.write_text(json.dumps({"worker": {"*": "submit"},
                                "review": {"*": "accept"},
                                "approver": {"*": "accept"},
                                "acceptance": {"*": "accept"}}))
    r = Runner(Controller(f), MockBackend(f.sessions_dir), control=str(ctrl),
               cwd=str(f.root), max_workers=2, bin_path=BIN)
    for _ in range(200):
        r.tick()
        t = r.c.state().get("gate-project-1")
        if t is not None and t.status == "done":
            break
        time.sleep(0.01)
    assert wait_file(out), "project completion notification did not run"
    event = json.loads(out.read_text())
    assert event["event"] == "project_completion", event
    assert event["objective"] == "project" and event["commit"]


if __name__ == "__main__":
    for name, fn in [
        ("planner pending is operational, not human", t_planner_pending_is_not_human),
        ("stable id, ack and resolution are journaled", t_stable_id_ack_and_resolution),
        ("notifications dedupe and survive failure", t_notification_once_and_resource_incident),
        ("project completion notifies once", t_project_completion_notification),
    ]:
        check(name, fn)
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("\nALL PASSED")
