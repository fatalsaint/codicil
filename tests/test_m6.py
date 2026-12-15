#!/usr/bin/env python3
"""M6 migration and operational recovery.

Run: python3 tests/test_m6.py

Migration is explicit and reversible: it reads a V1 export and produces V2
proposals plus a dry-run report, never touching the journal until the
maintainer applies. Finished V1 work is skipped (V2 needs real evidence for
done); dependencies on already-done V1 work are dropped as satisfied; dangling
deps are reported. Applying is an ordinary maintainer proposal, so a re-run
finds nothing new to import.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic_fleet import migration  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.m]
family = "f"
provider = "p"
[roles.implementer]
models = ["m"]
"""

EXPORT = {"tickets": [
    {"id": "1", "title": "done", "role": "implementer", "status": "done",
     "deps": [], "files": ["src/a.py"]},
    {"id": "2", "title": "was in flight", "role": "implementer", "status": "implementing",
     "deps": ["1"], "files": ["src/b.py"], "objective": "ship"},
    {"id": "3", "title": "dangling dep", "role": "implementer", "status": "proposed",
     "deps": ["9"], "files": ["src/c.py"]},
    {"id": "4", "title": "cancelled", "role": "implementer", "status": "cancelled",
     "deps": [], "files": ["src/d.py"]},
]}


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m6-"))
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
    return f, Controller(f)


def t_migration_dry_run(tmp):
    f, c = ctl(tmp)
    adds, report = migration.plan(c.state(), EXPORT)
    assert report["total"] == 4 and report["importable"] == 2
    assert report["skipped_done"] == 1 and report["skipped_cancelled"] == 1
    # dep on done ticket 1 is dropped as satisfied; dep on missing 9 is dangling
    assert {"ticket": "2", "dep": "1"} in report["deps_satisfied_by_done"]
    assert {"ticket": "3", "dep": "9"} in report["dangling_deps_dropped"]
    assert sorted(a["id"] for a in adds) == ["2", "3"]
    # dry run wrote nothing
    assert c.state().tickets == {}


def t_migration_apply_and_idempotent(tmp):
    f, c = ctl(tmp)
    adds, _ = migration.plan(c.state(), EXPORT)
    c.propose("mig", adds=adds, amends=[], actor=MAINT)
    st = c.state()
    assert st.get("2") and st.get("3")
    assert st.get("2").deps == []          # satisfied dep dropped
    assert st.get("2").objective == "ship"
    # re-planning finds nothing new (both already exist)
    adds2, report2 = migration.plan(c.state(), EXPORT)
    assert adds2 == [] and report2["skipped_existing"] == 2


def t_migration_markdown(tmp):
    f, c = ctl(tmp)
    src = tmp / "v1"
    src.mkdir()
    (src / "t1.md").write_text(
        "---\nid: 7\ntitle: from md\nrole: implementer\nstatus: proposed\n"
        "deps: []\nfiles: [src/e.py]\nobjective: ship\n---\nDo the thing.\n")
    export = migration.load_export(src)
    adds, report = migration.plan(c.state(), export)
    assert report["importable"] == 1
    assert adds[0]["id"] == "7" and adds[0]["question"] == "Do the thing."
    assert adds[0]["objective"] == "ship"


def t_doctor_recovery(tmp):
    f, c = ctl(tmp)
    c.add_ticket("a", "1", title="t", role="implementer", question="Q", acceptance="A",
                 files=["src/a.py"], deps=[], priority=0, actor=MAINT)
    c.quarantine("q", "1", reason="orphan", actor=MAINT)
    # doctor's recovery report surfaces the quarantine as a blocker
    import importlib
    blk = importlib.import_module("codic.blockers")
    obj_mod = importlib.import_module("codic.objectives")
    out = blk.compute(c.state(), capacity=c.capacity, policy=c.policy,
                      laws_list=[], objectives_declared=obj_mod.load(f.objectives_path))
    assert any(b["kind"] == "quarantine" for b in out), out


if __name__ == "__main__":
    for name, fn in [
        ("migration dry-run report", t_migration_dry_run),
        ("migration apply + idempotent", t_migration_apply_and_idempotent),
        ("migration from markdown", t_migration_markdown),
        ("doctor recovery surfaces blockers", t_doctor_recovery),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print("ALL PASSED")
