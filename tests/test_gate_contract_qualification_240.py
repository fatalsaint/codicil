#!/usr/bin/env python3
"""#240 (issue #239): mechanical gate-contract kinds dead-ended at claim.

With qualification enforced ([architect] set, strict contract_kind),
Controller.claim demanded planning.qualification_block for EVERY ticket -
while ticket_qualify REFUSES gate kinds: "mechanical, not qualified". The
gate ticket (kind acceptance) could never be claimed without a manual
qual-override per ticket. ticket_scope and the #181 qualification
auto-bypass already excluded ("acceptance", "validation"); claim and the
implement dispatch's qualification block missed the exemption. The fleet
ran this as `Local ops patch 2026-12-12 (gate-m0-1)`.

Run: python3 tests/test_gate_contract_qualification_240.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import objectives as obj_mod  # noqa: E402
from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "a1"}
INTEG = {"role": "integrator", "id": "i1"}
BIN = str(REPO / "bin" / "codic")

FAILURES: list[str] = []

# qualification ENFORCED: architect configured, required unset (= true),
# strict contract kind. Gate kinds must still live.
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
[roles.architect]
models = ["g"]
[policy]
contract_kind = "strict"
"""

MILESTONE = """
[[objective]]
id = "m1"
title = "Milestone one"
tickets = ["T1"]
kind = "milestone"
acceptance = ["true"]
role = "integrator"
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-240-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  ERR  {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    f.objectives_path.write_text(MILESTONE)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    return f, Controller(f)


def add_impl(c):
    c.add_ticket("add-T1", "T1", title="tT1", role="implementer",
                 question="Q?", acceptance="true", files=["product.py"],
                 deps=[], priority=0, actor=MAINT, objective="m1")


def add_gate(f, c):
    obj = next(o for o in obj_mod.load(f.objectives_path) if o.id == "m1")
    scope = obj_mod.scope_digest(c.state(), obj)
    c.add_ticket("add-gate", "gate-m1-1", title="Accept m1",
                 role="integrator", question="cohesive?",
                 acceptance="evidence", files=[], deps=["T1"], priority=0,
                 actor=MAINT, objective="m1", kind="acceptance",
                 gate_for="m1", scope_digest=scope,
                 spec=str(f.repo / "README.md"), commands=["true"], attempt=1)


def control(tmp: Path) -> str:
    p = tmp / "control.json"
    p.write_text(json.dumps({"worker": {"*": "submit"},
                             "review": {"*": "accept"},
                             "approver": {"*": "accept"},
                             "acceptance": {"*": "accept"}}))
    return str(p)


def finish_impl(f, c):
    """T1 to done via the SANCTIONED escape: a maintainer qual-override -
    the point of #240 is that gate kinds never need one."""
    c.qual_override("qo-T1", "T1", by="test", reason="proceed", actor=MAINT)
    cl = c.claim("c-T1", "T1", worker="w1", actor=IMPL, session="w-T1")
    ep = cl.result["lease_epoch"]
    c.submit("s-T1", "T1", worker="w1", lease_epoch=ep, commit="c1",
             evidence="ev-T1", actor=IMPL)
    c.verdict("v-T1", "T1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", model_id="r", actor=REV)
    c.approve("a-T1", "T1", approver="a1", decision="accept", findings=[],
              review_of="c1", model_id="a", actor=APP)
    c.merge_start("ms-T1", "T1", actor=MAINT)
    c.merge_complete("mc-T1", "T1", merge_commit="c1", actor=MAINT)


# -- (a) gate tickets claim; ordinary tickets still demand qualification ----

def t_claim_exemption_and_control(tmp):
    f, c = rig(tmp)
    add_impl(c)
    try:
        c.claim("c-T1", "T1", worker="w1", actor=IMPL, session="w-T1")
        raise AssertionError("unqualified implementation ticket claimed "
                             "while qualification is enforced")
    except Rejection as e:
        assert "not implementation-eligible" in str(e), e
    finish_impl(f, c)
    add_gate(f, c)
    from codic.cli import _ready_ids
    assert "gate-m1-1" in _ready_ids(c), \
        "`claim --next` must keep gate kinds on the queue (#240)"
    cl = c.claim("c-gate", "gate-m1-1", worker="i1", actor=INTEG,
                 session="gate-m1-1")      # pre-fix: Rejection here
    assert cl.result["lease_epoch"] >= 1


# -- (b) the full mechanical lifecycle runs under enforcement ---------------

def t_mechanical_lifecycle_under_enforcement(tmp):
    f, c = rig(tmp)
    add_impl(c)
    finish_impl(f, c)
    add_gate(f, c)
    cl = c.claim("c-gate", "gate-m1-1", worker="i1", actor=INTEG,
                 session="gate-m1-1")
    ep = cl.result["lease_epoch"]
    sha = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    c.acceptance_evidence("ae-1", "gate-m1-1", worker="i1", lease_epoch=ep,
                          commit=sha, evidence="e", ok=True, actor=INTEG)
    c.acceptance_decide("ad-1", "gate-m1-1", worker="i1", lease_epoch=ep,
                        decision="accept", reason="r", evidence="e",
                        commit=sha, actor=INTEG)
    p = next(x for x in obj_mod.report(c.state(),
                                       obj_mod.load(f.objectives_path))
             if x["id"] == "m1")
    assert p["accepted"] is True, p


# -- (c) dispatch: no qualification block note for gate tickets -------------

def t_dispatch_notes(tmp):
    f, c = rig(tmp)
    add_impl(c)
    add_gate(f, c)
    r = Runner(c, MockBackend(f.sessions_dir), control=control(tmp),
               cwd=str(f.root), max_workers=2, bin_path=BIN)
    rep = r.tick()
    if isinstance(rep, (str, bytes)):
        rep = json.loads(rep)
    blocked = rep.get("blocked", {})
    for stage, notes in blocked.items():
        assert "gate-m1-1" not in str(notes), \
            f"gate ticket blocked in '{stage}': {notes}"
    joined = str(blocked.get("scope", "")) + str(blocked.get("implement", ""))
    assert "T1" in joined, "the ordinary ticket must still be qual-gated"
    assert "qualif" in joined.lower() or "architect" in joined.lower(), joined


def main():
    tests = [
        ("gate ticket claims under enforced qualification; impl still gated",
         t_claim_exemption_and_control),
        ("claim -> acceptance evidence -> judge -> objective accepted",
         t_mechanical_lifecycle_under_enforcement),
        ("runner tick: no blocked note on the gate ticket, note on impl",
         t_dispatch_notes),
    ]
    print("[gate-contract-qualification-240]")
    for name, fn in tests:
        check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        for fmsg in FAILURES:
            print(f"  - {fmsg}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
