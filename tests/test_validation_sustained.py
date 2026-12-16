#!/usr/bin/env python3
"""Unattended sustained-operation validation (migration-validation 6.10).

A disposable project runs unattended through a batch of dependent tickets with
session rotation (a worker fails and is replaced on a new lease epoch) and a
mid-run Fleet crash + reconcile, reaching completion with no manual step beyond
what today's fleet already requires (I7). The control file stands in for the
harness's automated agent behavior — the same contract a real agent honors.

Planner triggers fire only in real (Herdr) execution and are exercised in the
real-agent validation; this automated rehearsal covers the autonomous loop,
rotation, and recovery deterministically.

Run: python3 tests/test_validation_sustained.py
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

from codic.controller import Controller            # noqa: E402
from codic.paths import Codic                      # noqa: E402
from codic_fleet import install as fleet_install   # noqa: E402
from codic_fleet.backend import MockBackend        # noqa: E402
from codic_fleet.runner import Runner              # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "maint"}

GENERIC_CAP = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.m]
family = "f"
provider = "p"
cost = "free"
agent_model = "m"
agent = "omp"
[models.mr]
family = "r"
provider = "p"
cost = "free"
agent_model = "mr"
agent = "omp"
[models.ma]
family = "a"
provider = "p"
cost = "free"
agent_model = "ma"
agent = "omp"
[roles.implementer]
models = ["m"]
[roles.reviewer]
models = ["mr"]
independent_of = ["implementer"]
[roles.approver]
models = ["ma"]
independent_of = ["implementer", "reviewer"]
[integration]
branch = "main"
[harness]
backend = "mock"
lease_ttl_secs = 60
[coding_agent]
default = "omp"
[coding_agents.omp]
launch = "omp"
model_flag = "--model"
herdr_kind = "omp"
"""


def add(c, tid, deps=None):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="A", files=[f"{tid}.py"],
                 deps=deps or [], actor=MAINT)


def t_sustained_rotation_and_recovery(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(GENERIC_CAP)
    c = fleet_install(Controller(f, lease_ttl_secs=60))
    add(c, "A")
    add(c, "B", deps=["A"])
    add(c, "C")
    # A's first worker dies (fail) and is replaced on epoch 2 (session
    # rotation); everything else submits and accepts normally.
    ctrl = tmp / "control.json"
    ctrl.write_text(json.dumps({
        "worker": {"A": {"1": "fail", "2": "submit"}, "*": "submit"},
        "review": {"*": "accept"}, "approver": {"*": "accept"}}))
    r = Runner(c, MockBackend(f.sessions_dir), control=str(ctrl),
               cwd=str(f.root), max_workers=2,
               bin_path=str(REPO / "bin" / "codic"))
    crashed = False
    for i in range(800):
        r.tick()
        st = c.state()
        if not crashed and i >= 10 and st.tickets["A"].attempts >= 1:
            # Fleet dies and restarts: rebuild controller, reconcile.
            c = fleet_install(Controller(f, lease_ttl_secs=60))
            r = Runner(c, MockBackend(f.sessions_dir), control=str(ctrl),
                       cwd=str(f.root), max_workers=2,
                       bin_path=str(REPO / "bin" / "codic"))
            crashed = True
        st = c.state()
        if all(st.tickets[t].status == "done" for t in ("A", "B", "C")):
            break
        time.sleep(0.01)
    st = c.state()
    for t in ("A", "B", "C"):
        assert st.tickets[t].status == "done", f"{t}={st.tickets[t].status}"
    assert crashed, "crash/recovery injection did not trigger"
    # session rotation happened: A ran on more than one lease epoch
    assert st.tickets["A"].attempts >= 2, st.tickets["A"].attempts


if __name__ == "__main__":
    for name, fn in [
        ("sustained run: rotation + crash recovery to done",
         t_sustained_rotation_and_recovery),
    ]:
        tmp = Path(tempfile.mkdtemp(prefix="codic-sust-"))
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
