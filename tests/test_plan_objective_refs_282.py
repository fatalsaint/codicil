#!/usr/bin/env python3
"""Plan application must not persist objective ticket references that do
not exist (issue #282).

`plan --from ... --apply` (and boot) accepted an objective whose tickets
list held a typo id ("23" for "T23"): objectives.toml was written, the
proposal applied, and the malformed id surfaced only later as a permanent
`missing` entry inflating the objective total. Both write sites now
validate every objective ticket reference against the journal plus the
proposal's own adds BEFORE writing objectives.toml or proposing, and
fail closed naming the objective and the unknown id(s).

Run: python3 tests/test_plan_objective_refs_282.py
"""
from __future__ import annotations

import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import objectives as obj_mod  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import agent_worker  # noqa: E402
from codic_fleet.cli import cmd_boot, cmd_plan  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
FAILURES: list[str] = []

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
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-282-"))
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


def mkadd(tid):
    return {"id": tid, "title": f"p{tid}", "role": "implementer",
            "question": "Q", "acceptance": "A", "files": [f"src/{tid}.py"],
            "deps": [], "priority": 0}


def rig(tmp: Path):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    f.policy_path.write_text('[amendment]\nauto = "all"\nscope_files = ["*"]\n')
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "product.py").write_text("print('ok')\n")
    git(f.repo, "init", "-q")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "seed")
    c = Controller(f)
    # two tickets already in the journal
    c.propose("seed-propose", adds=[mkadd("T21"), mkadd("T22")], amends=[],
              actor=MAINT)
    return f, c


PLAN_BAD = {
    "add": [mkadd("T24"), mkadd("T25")],
    "objectives": [{"id": "m6", "title": "M6", "kind": "milestone",
                    "tickets": ["T21", "T22", "23", "T24", "T25"],
                    "acceptance": ["true"], "role": "integrator"}],
}

PLAN_GOOD = {
    "add": [mkadd("T24"), mkadd("T25")],
    "objectives": [{"id": "m6", "title": "M6", "kind": "milestone",
                    "tickets": ["T21", "T24"],
                    "acceptance": ["true"], "role": "integrator"}],
}


def run_cmd_plan(f, data):
    real = agent_worker.plan_from_spec
    agent_worker.plan_from_spec = lambda specs, cwd, context="": data
    buf, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            rc = cmd_plan(f, SimpleNamespace(
                from_=["SPEC.md"], apply=True, role="planner", actor_id="",
                op_id="plan-op-282", action=""))
    finally:
        agent_worker.plan_from_spec = real
    return rc, buf.getvalue(), err.getvalue()


def t_validate_ticket_refs_unit(tmp):
    objs = obj_mod.from_plan(PLAN_BAD["objectives"])
    try:
        obj_mod.validate_ticket_refs(objs, {"T21", "T22", "T24", "T25"})
        raise AssertionError("unknown id 23 must be refused")
    except obj_mod.ObjectiveError as e:
        msg = str(e)
        assert "m6" in msg and "23" in msg, msg
    # journal ids and same-proposal adds both resolve
    obj_mod.validate_ticket_refs(objs, {"T21", "T22", "23", "T24", "T25"})
    obj_mod.validate_ticket_refs(
        obj_mod.from_plan(PLAN_GOOD["objectives"]), {"T21", "T24"})


def t_plan_apply_rejects_unknown_ref_without_writing(tmp):
    f, c = rig(tmp)
    rc, out, err = run_cmd_plan(f, PLAN_BAD)
    assert rc == 2, (rc, out, err)
    assert "m6" in err and "23" in err, err
    written = f.objectives_path.read_text() if f.objectives_path.exists() else ""
    assert "m6" not in written, \
        f"objectives.toml must not be written before validation passes:\n{written}"
    st = c.state()
    assert st.get("T24") is None and st.get("T25") is None, \
        "a refused plan must not propose its adds either"


def t_plan_apply_accepts_journal_and_add_refs(tmp):
    f, c = rig(tmp)
    rc, out, err = run_cmd_plan(f, PLAN_GOOD)
    assert rc == 0, (rc, out, err)
    written = f.objectives_path.read_text()
    assert '"m6"' in written and '"T24"' in written, written
    st = c.state()
    assert st.get("T24") is not None and st.get("T25") is not None
    declared = obj_mod.load(f.objectives_path)
    p = next(x for x in obj_mod.report(st, declared) if x["id"] == "m6")
    assert p["missing"] == [], p
    assert sorted(p["outstanding"]) == ["T21", "T24"], p


def t_boot_rejects_unknown_ref_without_writing(tmp):
    f, c = rig(tmp)
    spec = tmp / "SPEC.md"
    spec.write_text("# Spec\n")
    real = agent_worker.plan_from_spec
    agent_worker.plan_from_spec = lambda specs, cwd, context="": PLAN_BAD
    buf, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            rc = cmd_boot(f, SimpleNamespace(
                from_=[str(spec)], plan="", backend="mock", no_run=True,
                op_id="boot-op-282"))
    finally:
        agent_worker.plan_from_spec = real
    assert rc == 2, (rc, buf.getvalue(), err.getvalue())
    assert "m6" in err.getvalue() and "23" in err.getvalue(), err.getvalue()
    written = f.objectives_path.read_text() if f.objectives_path.exists() else ""
    assert "m6" not in written, written
    assert c.state().get("T24") is None


if __name__ == "__main__":
    for fn in [
        t_validate_ticket_refs_unit,
        t_plan_apply_rejects_unknown_ref_without_writing,
        t_plan_apply_accepts_journal_and_add_refs,
        t_boot_rejects_unknown_ref_without_writing,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
