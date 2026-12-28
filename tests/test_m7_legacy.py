#!/usr/bin/env python3
"""M7 legacy (V1, main-branch) import.

Run: python3 tests/test_m7_legacy.py

A V1 install is read-only input: codic.toml, the Law section of STATE.md, and
ticket markdown under state/queue/<state>/. The migration maps those to V2
capacity/policy/laws plus proposed tickets. Done V1 tickets are reported and
skipped (V2 needs accepted+integrated evidence). Apply is idempotent.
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

from codic import laws

from codic_fleet import legacy  # noqa: E402
from codic.capacity import Capacity  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import fleet_capacity as fc  # noqa: E402

FAILURES: list[str] = []

CONFIG = """
[harness]
backend = "herdr"
herdr_session = ""
workspace = "codic"

[coding_agent]
default = "omp"

[llm]
model = "opencode-go/deepseek-v4.1-flash"

[review]
cross_family = false

[agents.implementer]
count = 2

[agents.reviewer]
count = 1
model = "opencode-go/deepseek-v4-pro"

[agents.approver]
count = 1

[agents.architect]
count = 1
"""

STATE = """# STATE

## Law
- [L1] Workers never move their own ticket and never write verdicts; self-acceptance is forbidden. (orchestrator, 2026-01-01)
- [L2] Timestamps are `date -u` verbatim, never local time relabeled. (maintainer, 2026-01-02)

## Objectives
Ship the modules.
"""

ALPHA = """---
id: "1"
title: "Alpha module"
role: implementer
question: >
  Implement the alpha module with a pure function alpha() returning 1.
files:
  - alpha.py
  - tests/test_alpha.py
acceptance:
  - python -m pytest -q tests/test_alpha.py
---
"""

BETA = """---
id: "2"
title: "Beta module"
role: implementer
question: |
  Implement beta.py on top of the alpha module.
files:
  - beta.py
acceptance:
  - python -m pytest -q tests/test_beta.py
blocked-by: 1
---
"""

DONE = """---
id: "3"
title: "Gamma module"
role: implementer
question: >
  Implement gamma.py.
files:
  - gamma.py
acceptance:
  - python -c "import gamma"
---
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m7-"))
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


def make_legacy(tmp: Path, config: str = CONFIG) -> Path:
    root = tmp / "legacy-repo" / ".codic"
    (root / "state" / "queue" / "ready").mkdir(parents=True)
    (root / "state" / "queue" / "done").mkdir(parents=True)
    (root / "codic.toml").write_text(config)
    (root / "state" / "STATE.md").write_text(STATE)
    (root / "state" / "NOTES.md").write_text(
        "# NOTES\n\n## [L1] 2026-01-01T00:00:00Z codic: genesis\n"
        "## [L2] 2026-01-02T00:00:00Z orchestrator: law added\n")
    (root / "state" / "queue" / "ready" / "1-alpha.md").write_text(ALPHA)
    (root / "state" / "queue" / "ready" / "2-beta.md").write_text(BETA)
    (root / "state" / "queue" / "done" / "3-gamma.md").write_text(DONE)
    return root


class EmptyState:
    tickets: dict = {}
    def get(self, tid):
        return None


def t_find_and_plan(tmp):
    root = make_legacy(tmp)
    assert legacy.find(root) == root
    assert legacy.find(root.parent) == root
    project = legacy.read(root)
    assert len(project["laws"]) == 2, project["laws"]
    assert len(project["tickets"]) == 3
    data = legacy.plan(project, EmptyState())

    cap_path = tmp / "cap.toml"
    cap_path.write_text(data["capacity"])
    cap = Capacity.load(cap_path)
    assert fc.real_agent_ready(cap), "migrated capacity must be runnable"
    assert set(cap.roles) == {"implementer", "reviewer", "approver", "planner"}
    assert cap.models["impl"]["agent_model"] == "opencode-go/deepseek-v4.1-flash"
    assert cap.models["rev"]["agent_model"] == "opencode-go/deepseek-v4-pro"
    assert cap.coding_agents["omp"]["submit_enter"] is True
    assert cap.coding_agents["omp"]["cli_model"] is True

    lawdir = tmp / "laws"
    lawdir.mkdir()
    for name, text in data["laws"]:
        (lawdir / name).write_text(text)
    loaded = laws.load(lawdir)
    assert [l["id"] for l in loaded] == ["LEGACY-001", "LEGACY-002"]
    assert all(l["kind"] == "judgment" for l in loaded)

    adds = {a["id"]: a for a in data["adds"]}
    assert set(adds) == {"1", "2"}, adds
    assert adds["2"]["deps"] == ["1"]
    assert adds["1"]["acceptance"] == "python -m pytest -q tests/test_alpha.py"
    assert data["tickets_report"]["skipped_done"] == ["3"]
    assert data["tickets_report"]["write_conflicts"] == []


def t_missing_model_is_reported(tmp):
    config = CONFIG.replace(
        'model = "opencode-go/deepseek-v4.1-flash"', 'model = ""')
    root = make_legacy(tmp, config=config)
    data = legacy.plan(legacy.read(root), EmptyState())
    missing = {m["role"] for m in data["capacity_report"]["missing_models"]}
    assert {"implementer", "approver", "architect"} <= missing, missing
    assert '[models."rev"]' in data["capacity"], "reviewer had its own model"


def t_tmux_maps_to_none(tmp):
    config = CONFIG.replace('backend = "herdr"', 'backend = "tmux"')
    root = make_legacy(tmp, config=config)
    data = legacy.plan(legacy.read(root), EmptyState())
    assert 'backend = "none"' in data["capacity"]
    assert data["capacity_report"]["backend"] == "none"


def t_opencode_uses_v2_preset(tmp):
    config = CONFIG.replace('default = "omp"', 'default = "opencode"') + """
[coding_agents.opencode]
launch = "opencode"
model_flag = ""
herdr_kind = "opencode"
"""
    root = make_legacy(tmp, config=config)
    data = legacy.plan(legacy.read(root), EmptyState())
    cap_path = tmp / "cap.toml"
    cap_path.write_text(data["capacity"])
    cap = Capacity.load(cap_path)
    assert "omp" not in cap.coding_agents, cap.coding_agents
    oc = cap.coding_agents["opencode"]
    assert oc["launch"] == "opencode run", oc
    assert oc["model_flag"] == "--model", oc
    assert not oc.get("cli_model"), "opencode must keep model discovery in the TUI"
    assert not oc.get("submit_enter"), oc


def t_custom_state_dir(tmp):
    root = make_legacy(tmp)
    # move the state tree and point codic.toml at it
    (root / "fleet").mkdir()
    for entry in (root / "state").iterdir():
        entry.rename(root / "fleet" / entry.name)
    (root / "state").rmdir()
    (root / "codic.toml").write_text(
        CONFIG.replace("[harness]", '[codic]\nstate_dir = "fleet"\n\n[harness]'))
    assert legacy.find(root) == root
    project = legacy.read(root)
    assert len(project["tickets"]) == 3
    assert len(project["laws"]) == 2


def t_dry_run_writes_nothing(tmp):
    root = make_legacy(tmp)
    target = tmp / "target" / ".codic"
    out = subprocess.run(
        [sys.executable, str(REPO / "bin/codic"), "--codic", str(target),
         "migrate", "--legacy", str(root)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    data = json.loads(out.stdout)
    assert data["dry_run"] is True and len(data["adds"]) == 2
    assert not (target / "capacity.toml").exists()
    assert not (target / "laws").exists()


def t_apply_then_idempotent(tmp):
    root = make_legacy(tmp)
    target = tmp / "target" / ".codic"
    argv = [sys.executable, str(REPO / "bin/codic"), "--codic", str(target),
            "migrate", "--legacy", str(root), "--apply"]
    out = subprocess.run(argv, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    data = json.loads(out.stdout)
    assert data["applied"] is True
    assert data["proposed"]["added"] == ["1", "2"]

    f = Codic(target)
    cap = Capacity.load(f.capacity_path)
    assert fc.real_agent_ready(cap)
    assert len(laws.load(f.laws_dir)) == 2
    state = Controller(f).state()
    assert set(state.tickets) == {"1", "2"}
    assert state.tickets["2"].deps == ["1"]
    assert state.tickets["1"].objective == "legacy"

    again = subprocess.run(argv, capture_output=True, text=True)
    assert again.returncode == 0, again.stderr
    second = json.loads(again.stdout)
    assert second["proposed"] is None
    assert all(not x["written"] for x in second["files"]), second["files"]
    assert set(Controller(f).state().tickets) == {"1", "2"}


def t_force_overwrites_config(tmp):
    root = make_legacy(tmp)
    target = tmp / "target" / ".codic"
    base = [sys.executable, str(REPO / "bin/codic"), "--codic", str(target),
            "migrate", "--legacy", str(root), "--apply"]
    assert subprocess.run(base, capture_output=True, text=True).returncode == 0
    (target / "capacity.toml").write_text("# local edit\n")
    forced = subprocess.run(base + ["--force"], capture_output=True, text=True)
    assert forced.returncode == 0, forced.stderr
    assert "Migrated from legacy" in (target / "capacity.toml").read_text()


if __name__ == "__main__":
    for name, fn in [
        ("find and plan", t_find_and_plan),
        ("missing model reported", t_missing_model_is_reported),
        ("tmux maps to none", t_tmux_maps_to_none),
        ("opencode uses V2 preset", t_opencode_uses_v2_preset),
        ("custom state dir", t_custom_state_dir),
        ("dry run writes nothing", t_dry_run_writes_nothing),
        ("apply then idempotent", t_apply_then_idempotent),
        ("force overwrites config", t_force_overwrites_config),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print("ALL PASSED")
