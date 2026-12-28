#!/usr/bin/env python3
"""Unrelated-project validation (migration-validation 6.5).

A small project with zero Ninox vocabulary must work two ways:

  (a) Core-only: tickets, knowledge, context, and coordination used directly,
      with NO Fleet import at all — Core is a complete control plane;
  (b) Core+Fleet with default (generic) policy: unattended autonomous
      operation drives a ticket to done with no manual step.

Any need for Ninox-specific code in Core or Fleet is a defect; this suite
proves the generic kernel stands on its own.

Run: python3 tests/test_validation_unrelated.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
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
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "p1"}

# generic capacity: role->model wiring only, no Ninox/provider vocabulary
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
[coding_agent]
default = "omp"
[coding_agents.omp]
launch = "omp"
model_flag = "--model"
herdr_kind = "omp"
"""

NIXON_TERMS = ("ninox", "sol", "ling", "qwen", "gpu", "halogen", "192.168")


# -- (a) Core-only, zero Fleet import -----------------------------------------

def t_core_only_no_fleet(tmp):
    # run in a clean interpreter so the import assertion is meaningful
    script = """
import sys
sys.path.insert(0, '__LIB__')
from pathlib import Path
from codic.controller import Controller
from codic.paths import Codic
from codic import context as ctx
f = Codic(Path('__TMP__') / '.codic'); f.ensure()
c = Controller(f)                      # Core only: no codic_fleet.install
MAINT = {'role': 'maintainer', 'id': 'm'}
IMPL = {'role': 'implementer', 'id': 'w1'}
REV = {'role': 'reviewer', 'id': 'r1'}
APP = {'role': 'approver', 'id': 'p1'}
c.add_ticket('a1', '1', title='t', role='implementer', question='Q?',
             acceptance='A', files=['a.py'], deps=[], actor=MAINT)
out = c.claim('cl1', '1', worker='w1', actor=IMPL)
c.submit('sb1', '1', worker='w1', lease_epoch=out.result['lease_epoch'],
         commit='c1', evidence='e', actor=IMPL)
c.verdict('v1', '1', reviewer='r1', decision='accept', findings=[],
          review_of='c1', actor=REV)
c.approve('ap1', '1', approver='p1', decision='accept', findings=[],
          review_of='c1', actor=APP)
c.knowledge_add('k1', {'id': 'k1', 'kind': 'finding', 'title': 'note',
                       'body': 'coordination works'}, actor=MAINT)
b = ctx.build_bundle(c.state(), view='ticket', ticket='1', budget=6000)
assert b['items'], 'context bundle must be non-empty'
assert 'codic_fleet' not in sys.modules, 'Core pulled in Fleet'
print('CORE_ONLY_OK')
""".replace("__LIB__", str(REPO / "lib")).replace("__TMP__", str(tmp))
    r = subprocess.run([sys.executable, "-c", script], capture_output=True,
                       text=True)
    assert "CORE_ONLY_OK" in r.stdout, (r.stdout, r.stderr)


# -- (b) Core+Fleet, default generic policy, autonomous to done ---------------

def t_fleet_default_policy_autonomous(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(GENERIC_CAP)
    c = fleet_install(Controller(f))
    c.add_ticket("a1", "1", title="t", role="implementer", question="Q?",
                 acceptance="A", files=["a.py"], deps=[], actor=MAINT)
    ctrl = tmp / "control.json"
    ctrl.write_text(json.dumps({"worker": {"*": "submit"},
                                "review": {"*": "accept"},
                                "approver": {"*": "accept"}}))
    r = Runner(c, MockBackend(f.sessions_dir), control=str(ctrl),
               cwd=str(f.root), max_workers=2,
               bin_path=str(REPO / "bin" / "codic"))
    for _ in range(200):
        r.tick()
        if c.state().tickets["1"].status == "done":
            break
        time.sleep(0.02)
    assert c.state().tickets["1"].status == "done", \
        c.state().tickets["1"].status


def t_no_ninox_vocabulary(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(GENERIC_CAP)
    checked = 0
    for path in (f.policy_path, f.capacity_path):
        if not path.exists():
            continue
        checked += 1
        text = path.read_text().lower()
        for term in NIXON_TERMS:
            assert term not in text, f"{path.name} leaks Ninox term {term!r}"
    assert checked >= 1, "no config to check"


if __name__ == "__main__":
    for name, fn in [
        ("Core-only coordination, zero Fleet import", t_core_only_no_fleet),
        ("Core+Fleet default policy runs to done autonomously",
         t_fleet_default_policy_autonomous),
        ("project config has no Ninox vocabulary", t_no_ninox_vocabulary),
    ]:
        tmp = Path(tempfile.mkdtemp(prefix="codic-unrel-"))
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
