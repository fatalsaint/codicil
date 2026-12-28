#!/usr/bin/env python3
"""#231: under strict_family_separation the dispatch-time family exclusion
hardcoded {impl_family, review.family}, ignoring [roles.*] independent_of.
With two families that is unsatisfiable: sol-authored work forces a qwen
review, then no family remains for the approver (T26 held at
approval_ready while the decision blamed capacity). The submit-time guard
(_check_independence) already honored independent_of; dispatch must match
it: exclude only the families of the parties the role names.

Run: python3 tests/test_approver_independent_of_231.py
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

from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.events import Event  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
IMPLW = {"role": "implementer", "id": "w-1"}
REVW = {"role": "reviewer", "id": "r-1"}
BIN = str(REPO / "bin" / "codic")

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.a1]
family = "fa"
provider = "p"
cost = "free"
agent_model = "a1"
agent = "omp"
[models.a2]
family = "fa"
provider = "p"
cost = "free"
agent_model = "a2"
agent = "omp"
[models.b1]
family = "fb"
provider = "p"
cost = "free"
agent_model = "b1"
agent = "omp"
[models.b2]
family = "fb"
provider = "p"
cost = "free"
agent_model = "b2"
agent = "omp"
[roles.implementer]
models = ["a1"]
[roles.reviewer]
models = {reviewer_models}
independent_of = {reviewer_indep}
[roles.approver]
models = ["a2", "b2"]
independent_of = {approver_indep}
[policy]
strict_family_separation = true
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


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-231-"))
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
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


def setup(tmp: Path, *, reviewer_models='["b1"]',
          reviewer_indep='["implementer"]',
          approver_indep='["implementer"]'):
    repo = tmp / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("seed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "seed")
    f = Codic(repo / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP.format(
        reviewer_models=reviewer_models, reviewer_indep=reviewer_indep,
        approver_indep=approver_indep))
    return f, fleet_install(Controller(f))


def to_approval_ready(c):
    c.add_ticket("add-1", "1", title="t1", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 priority=0, actor=MAINT)
    c.claim("c-1", "1", worker="w-1", actor=IMPL, model_id="a1",
            session="impl-1-a1")
    c.submit("sub-1", "1", worker="w-1", lease_epoch=1, commit="c1",
             evidence="e1", actor=IMPLW)
    assert c.state().get("1").status == "review_ready"
    c.verdict("ver-1", "1", reviewer="r-1", decision="accept",
              findings=["ok"], review_of="c1", model_id="b1", actor=REVW)
    assert c.state().get("1").status == "approval_ready"


def runner(f, tmp):
    p = tmp / "control.json"
    p.write_text(json.dumps({"worker": {"*": "submit"},
                             "review": {"*": "accept"},
                             "approver": {"*": "accept"}}))
    return Runner(fleet_install(Controller(f)), MockBackend(f.sessions_dir),
                  control=str(p), cwd=str(f.root.parent), bin_path=BIN)


def started(c, kind):
    """worker.start events of this kind from the journal."""
    out = []
    for p in c.f.events_dir.glob("*.json"):
        e = Event.from_dict(json.loads(p.read_text()))
        if e.type == "worker.start" and str((e.payload or {}).get("kind")) == kind:
            out.append(str((e.payload or {}).get("model") or ""))
    return out


def open_decisions(c):
    return [d for d in c.state().decisions.values()
            if d.get("status") == "open"]


# -- (a) approver independent_of [implementer]: fb is eligible again -------

def t_approver_routes_after_two_family_review(tmp):
    f, c = setup(tmp, approver_indep='["implementer"]')
    to_approval_ready(c)
    r = runner(f, tmp)
    r.tick()
    models = started(c, "approve")
    assert models, "approver never dispatched (two-family deadlock)"
    assert models[0] == "b2", \
        f"must skip implementer family fa and take b2, got {models[0]}"


# -- (b) full union stays held, but says family - not capacity -------------

def t_union_holds_with_truthful_reason(tmp):
    f, c = setup(tmp, approver_indep='["implementer", "reviewer"]')
    to_approval_ready(c)
    r = runner(f, tmp)
    r.tick()
    r.tick()
    assert not started(c, "approve"), \
        "two-family union must still hold (config choice), not dispatch"
    decs = open_decisions(c)
    fam = [d for d in decs if "strict family separation" in str(d)]
    assert fam, \
        f"decision must name the family-unsatisfiable cause, got: {decs}"


# -- (c) reviewer independent_of []: same-family reviewer dispatches -------

def t_reviewer_empty_indep_allows_same_family(tmp):
    f, c = setup(tmp, reviewer_models='["a2"]', reviewer_indep="[]")
    c.add_ticket("add-1", "1", title="t1", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 priority=0, actor=MAINT)
    c.claim("c-1", "1", worker="w-1", actor=IMPL, model_id="a1",
            session="impl-1-a1")
    c.submit("sub-1", "1", worker="w-1", lease_epoch=1, commit="c1",
             evidence="e1", actor=IMPLW)
    r = runner(f, tmp)
    r.tick()
    models = started(c, "review")
    assert models, "empty independent_of must exclude nothing (#231)"
    assert models[0] == "a2", models


def main():
    tests = [
        ("approver [implementer]: qwen-side family routes, deadlock gone",
         t_approver_routes_after_two_family_review),
        ("full union still holds, but the decision says family not capacity",
         t_union_holds_with_truthful_reason),
        ("reviewer independent_of []: same-family reviewer dispatches",
         t_reviewer_empty_indep_allows_same_family),
    ]
    print("[approver-independent-of-231]")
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
