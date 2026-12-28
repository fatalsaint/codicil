#!/usr/bin/env python3
"""M6 pilot: a disposable project exercising the M4/M5 operator surface.

Deterministic (mock backend, no LLM, no Herdr) so it runs anywhere. It seeds a
project with a mechanical law, standing authority, an objective and a small
dependency graph; drives the fleet to done and shows the objective advance;
demonstrates an amendment invalidating a bound verdict, an in-scope planner
proposal auto-accepted under standing authority, the loop-guarded planning
trigger, the recovery report, and a migration dry-run.

Run: python3 scripts/demo_pilot.py
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
from codic import laws, objectives as obj_mod, blockers  # noqa: E402
from codic_fleet import migration  # noqa: E402

MAINT = {"role": "maintainer", "id": "demo"}
PLANNER = {"role": "planner", "id": "planner"}

CAP = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.m]
family = "f"
provider = "p"
cost = "free"
[models.mr]
family = "r"
provider = "p"
cost = "free"
[models.ma]
family = "a"
provider = "p"
cost = "free"
[roles.implementer]
models = ["m"]
[roles.reviewer]
models = ["mr"]
independent_of = ["implementer"]
[roles.approver]
models = ["ma"]
independent_of = ["implementer", "reviewer"]
"""
POLICY = """
[authority]
spend_classes = []
[amendment]
auto = "in_scope"
scope_files = ["src/*"]
"""
OBJECTIVES = """
[[objective]]
id = "ship"
title = "Ship the pilot"
tickets = ["1", "2"]
"""


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="codic-pilot-"))
    try:
        f = Codic(tmp / ".codic")
        f.ensure()
        f.capacity_path.write_text(CAP)
        f.policy_path.write_text(POLICY)
        f.objectives_path.write_text(OBJECTIVES)
        (f.laws_dir / "max.md").write_text(
            "---\nid: MAX-001\nrevision: 1\nkind: mechanical\n"
            "enforcement: max_attempts 3\n---\nAt most three unsuccessful repairs.\n")
        c = Controller(f)

        for tid, deps in [("1", []), ("2", ["1"])]:
            c.add_ticket(f"add-{tid}", tid, title=f"pilot {tid}", role="implementer",
                         question="Q?", acceptance="true", files=[f"src/{tid}.py"],
                         deps=deps, priority=0, actor=MAINT, objective="ship")

        ctrl = tmp / "control.json"
        ctrl.write_text(json.dumps({"worker": {"*": "submit"}, "review": {"*": "accept"},
                                    "approver": {"*": "accept"}}))
        r = Runner(c, MockBackend(f.sessions_dir), control=str(ctrl), cwd=str(tmp),
                   max_workers=3, bin_path=str(REPO / "bin" / "codic"))
        deadline = time.time() + 60
        while time.time() < deadline:
            r.tick()
            if all(c.state().tickets[t].status == "done" for t in ("1", "2")):
                break
            time.sleep(0.02)

        prog = obj_mod.report(c.state(), obj_mod.load(f.objectives_path))[0]
        print(f"objective 'ship': met={prog['met']} done={prog['done']}")
        assert prog["met"], "objective should be met after both tickets integrate"

        # amendment invalidation: a fresh ticket, reviewed, then amended
        c.add_ticket("add-3", "3", title="pilot 3", role="implementer", question="Q?",
                     acceptance="true", files=["src/3.py"], deps=[], priority=0, actor=MAINT)
        o = c.claim("c3", "3", worker="w3", actor={"role": "implementer", "id": "w3"},
                    session="w-3")
        c.submit("s3", "3", worker="w3", lease_epoch=o.result["lease_epoch"],
                 commit="c3", evidence="e3", actor={"role": "implementer", "id": "w3"})
        c.verdict("v3", "3", reviewer="r3", decision="accept", findings=[], review_of="c3",
                  model_id="mr", actor={"role": "reviewer", "id": "r3"})
        print(f"ticket 3 after review: {c.state().get('3').status}")
        c.amend_ticket("am3", "3", acceptance="changed scope", actor=MAINT)
        t3 = c.state().get("3")
        print(f"ticket 3 after amendment: status={t3.status} rev={t3.contract_rev} "
              f"verdict_cleared={t3.review == {}}")
        assert t3.status == "proposed" and t3.contract_rev == 2

        # planner proposal, in-scope, auto-accepted under standing authority
        out = c.propose("plan1", adds=[{"id": "4", "title": "planned", "role": "implementer",
                                        "question": "Q", "acceptance": "A",
                                        "files": ["src/4.py"], "deps": [], "priority": 0}],
                        amends=[], actor=PLANNER)
        print(f"planner in-scope proposal auto-applied: added={out.result['added']}")
        assert out.result["added"] == ["4"]

        # loop-guarded planning trigger
        needs, sig = c.needs_planning()
        print(f"needs_planning (work exists): {needs}")
        assert needs is False

        # recovery report
        bl = blockers.compute(c.state(), capacity=c.capacity, policy=c.policy,
                              laws_list=laws.load(f.laws_dir),
                              objectives_declared=obj_mod.load(f.objectives_path))
        print(f"blockers: {[b['kind'] for b in bl]}")

        # migration dry-run from a tiny V1 export
        v1 = tmp / "v1.json"
        v1.write_text(json.dumps({"tickets": [
            {"id": "100", "title": "legacy open", "role": "implementer",
             "status": "proposed", "deps": [], "files": ["src/legacy.py"]}]}))
        adds, report = migration.plan(c.state(), migration.load_export(v1))
        print(f"migration dry-run: importable={report['importable']} "
              f"would_add={[a['id'] for a in adds]} (journal untouched)")
        assert report["importable"] == 1 and c.state().get("100") is None

        print("\nPILOT OK: objective advanced, amendment invalidated a verdict, "
              "in-scope proposal auto-applied, planning loop-guarded, migration dry")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
