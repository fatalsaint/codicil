#!/usr/bin/env python3
"""A missing project-level acceptance objective is detectable at day one
(issue #265).

The absence of a project objective declaring acceptance is statically
knowable, but nothing warned until the first ticket completed and the
blocking project_acceptance_missing decision fired. Doctor and boot now
surface the configuration gap from the start. (The decision itself is
advisory: it never gated ticket dispatch in code.)

Run: python3 tests/test_project_acceptance_265.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import blockers, objectives as obj_mod  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []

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
agent_model = "local/pinned"
[roles.implementer]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""

MILESTONES = """
[[objective]]
id = "m1"
title = "first milestone"
kind = "milestone"
acceptance = ["true"]
"""

WITH_PROJECT = MILESTONES + """
[[objective]]
id = "proj"
title = "the project"
kind = "project"
spec = "SPEC.md"
acceptance = ["true"]
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-pa265-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  FAIL {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp: Path, objectives: str):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    (f.repo / "SPEC.md").write_text("# Spec\nDo the thing.\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    if objectives:
        f.objectives_path.write_text(objectives)
    return f, Controller(f)


def t_gap_detected_from_day_one(tmp):
    f, c = rig(tmp, MILESTONES)
    declared = obj_mod.load(f.objectives_path)
    assert blockers.project_acceptance_gap(declared), \
        "milestones without project acceptance must be a known gap"
    conds = blockers.operational(c.state(), capacity=c.capacity,
                                 policy=c.policy, laws_list=[],
                                 objectives_declared=declared)
    kinds = [d["kind"] for d in conds]
    assert "objectives_without_project_acceptance" in kinds, \
        f"operational() must warn with zero done tickets: {kinds}"


def t_no_gap_with_project_acceptance(tmp):
    f, c = rig(tmp, WITH_PROJECT)
    declared = obj_mod.load(f.objectives_path)
    assert not blockers.project_acceptance_gap(declared), \
        "a project objective with acceptance closes the gap"
    conds = blockers.operational(c.state(), capacity=c.capacity,
                                 policy=c.policy, laws_list=[],
                                 objectives_declared=declared)
    kinds = [d["kind"] for d in conds]
    assert "objectives_without_project_acceptance" not in kinds, kinds


def t_no_gap_without_milestones(tmp):
    f, c = rig(tmp, "")
    declared = obj_mod.load(f.objectives_path)
    assert not blockers.project_acceptance_gap(declared), \
        "no declared objectives is not a gap"


def t_doctor_surfaces_warning(tmp):
    f, c = rig(tmp, MILESTONES)
    r = subprocess.run([sys.executable, str(REPO / "bin" / "codic-fleet"),
                        "--codic", str(f.root), "doctor"],
                       capture_output=True, text=True, timeout=120)
    assert "objectives_without_project_acceptance" in r.stdout, \
        f"doctor must surface the gap: {r.stdout[:400]} {r.stderr[:200]}"


def t_decision_stays_advisory(tmp):
    # #265 claim 2 guard: the project_acceptance_missing decision is a
    # visible blocker condition, NOT a dispatch gate. Even while open it
    # must not stop unrelated tickets from claiming.
    f, c = rig(tmp, MILESTONES)
    c.add_ticket("add-T1", "T1", title="t", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"],
                 deps=[], actor={"role": "maintainer", "id": "test"})
    (f.repo / "a.py").write_text("x\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "w")
    commit = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    # complete the ticket so project_acceptance_missing becomes live
    cl = c.claim("cl-1", "T1", worker="w-1",
                 actor={"role": "implementer", "id": "test"})
    ep = cl.result["lease_epoch"]
    c.submit("su-1", "T1", worker="w-1", lease_epoch=ep, commit=commit,
             evidence="ev", actor={"role": "implementer", "id": "test"})
    c.verdict("vd-1", "T1", reviewer="r1", decision="accept", findings=[],
              review_of=commit, actor={"role": "reviewer", "id": "test"})
    c.approve("ap-1", "T1", approver="a1", decision="accept", findings=[],
              review_of=commit, actor={"role": "approver", "id": "test"})
    c.merge_start("ms-1", "T1", actor={"role": "maintainer", "id": "test"})
    c.merge_verified("mv-1", "T1", commit=commit, merge_commit=commit,
                     base=commit, evidence="ev",
                     actor={"role": "maintainer", "id": "test"})
    c.merge_complete("mc-1", "T1", merge_commit=commit,
                     actor={"role": "maintainer", "id": "test"})
    st = c.state()
    assert st.tickets["T1"].status == "done"
    conds = blockers.compute(st, capacity=c.capacity, policy=c.policy,
                             laws_list=[], objectives_declared=obj_mod.load(
                                 f.objectives_path))
    assert any(d["kind"] == "project_acceptance_missing" for d in conds), \
        "the decision condition must exist once work is done"
    # unrelated ticket still claimable while that condition is open
    c.add_ticket("add-T2", "T2", title="next", role="implementer",
                 question="Q?", acceptance="true", files=["b.py"],
                 deps=[], actor={"role": "maintainer", "id": "test"})
    from codic import eligibility
    ids = [t.id for t in eligibility.claimable(c.state())]
    assert "T2" in ids, \
        "an open acceptance decision must not block unrelated dispatch"


if __name__ == "__main__":
    for fn in [t_gap_detected_from_day_one, t_no_gap_with_project_acceptance,
               t_no_gap_without_milestones, t_doctor_surfaces_warning,
               t_decision_stays_advisory]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
