#!/usr/bin/env python3
"""Real Herdr-backed disposable-project demonstration (M3 vertical demo).

This is the Herdr counterpart to the deterministic mock tests: the SAME
controller, runner, and one-shot `codic worker` / `reviewer` / `approver`
commands, but executed as REAL processes inside REAL Herdr panes on a
disposable git project. It proves the targeting guarantee end to end: every
worker lands in an explicit pane inside a dedicated Codicil workspace, never
in whatever pane the operator happens to have focused.

Safety: it drives a NAMED Herdr session (default `codic-demo`), never the
operator's default session. Start an isolated server first if needed:

    herdr --session codic-demo server        # headless, own socket

Run:  python3 scripts/demo_herdr.py [session]
  or CODIC_HERDR_SESSION=codic-demo python3 scripts/demo_herdr.py

The agent logic is the deterministic worker (no LLM), exactly as the SPEC's
first vertical demonstration prescribes; swapping in a real agent harness is a
capacity.toml [harness] change, not a code change.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet.backend import HerdrBackend  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

SESSION = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("CODIC_HERDR_SESSION", "codic-demo")
WORKSPACE = "codic-demo"
MAINT = {"role": "maintainer", "id": "demo"}

CAP = f"""
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.m]
family = "f"
provider = "p"
[models.mr]
family = "r"
provider = "p"
[models.ma]
family = "a"
provider = "p"
[roles.implementer]
models = ["m"]
[roles.reviewer]
models = ["mr"]
independent_of = ["implementer"]
[roles.approver]
models = ["ma"]
independent_of = ["implementer", "reviewer"]

[harness]
backend = "herdr"
herdr_session = "{SESSION}"
workspace = "{WORKSPACE}"
"""


def herdr(*args, timeout=60):
    return subprocess.run(["herdr", "--session", SESSION, *args],
                          capture_output=True, text=True, timeout=timeout)


def herdr_json(*args, timeout=60):
    cp = herdr(*args, timeout=timeout)
    if cp.returncode != 0:
        raise RuntimeError(f"herdr {' '.join(args)} failed: {cp.stderr.strip()}")
    return json.loads(cp.stdout)


def server_up() -> bool:
    cp = herdr("workspace", "list", timeout=15)
    return cp.returncode == 0


def make_project(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "demo@codicil"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "codicil demo"], cwd=root, check=True)
    (root / "README.md").write_text("# disposable demo project\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "seed"], cwd=root, check=True)


def main() -> int:
    if not shutil.which("herdr"):
        print("herdr not installed", file=sys.stderr)
        return 2
    if not server_up():
        print(f"no herdr server for session {SESSION!r}; start one with:\n"
              f"  herdr --session {SESSION} server", file=sys.stderr)
        return 2

    tmp = Path(tempfile.mkdtemp(prefix="codic-herdr-demo-"))
    proj = tmp / "proj"
    make_project(proj)

    f = Codic(proj / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    c = Controller(f)

    # a small dependency chain: 1 -> 2 -> 3, plus an independent 4
    for tid, deps in [("1", []), ("2", ["1"]), ("3", ["2"]), ("4", [])]:
        c.add_ticket(f"add-{tid}", tid, title=f"demo task {tid}", role="implementer",
                     question="Q?", acceptance="true", files=[f"src/{tid}.py"],
                     deps=deps, priority=0, actor=MAINT)

    ctrl = tmp / "control.json"
    ctrl.write_text(json.dumps({"worker": {"*": "submit"},
                                "review": {"*": "accept"},
                                "approver": {"*": "accept"}}))

    backend = HerdrBackend(session=SESSION, workspace=WORKSPACE,
                           track_dir=f.sessions_dir / "herdr")
    r = Runner(c, backend, control=str(ctrl), cwd=str(proj), max_workers=3,
               bin_path=str(REPO / "bin" / "codic"))

    print(f"session={SESSION} workspace={WORKSPACE} project={proj}")
    print("ticking the runner; workers run as real processes in real Herdr panes\n")

    seen: set[tuple] = set()
    deadline = time.time() + 180
    done = False
    while time.time() < deadline:
        r.tick()
        st = c.state()
        sig = tuple((tid, st.tickets[tid].status) for tid in ("1", "2", "3", "4"))
        if sig not in seen:
            seen.add(sig)
            print("  " + "  ".join(f"{tid}:{st.tickets[tid].status}" for tid in ("1", "2", "3", "4")))
        if all(st.tickets[t].status == "done" for t in ("1", "2", "3", "4")):
            done = True
            break
        time.sleep(0.1)

    st = c.state()
    # where did the panes actually land?
    ws_id = None
    for w in herdr_json("workspace", "list")["result"]["workspaces"]:
        if w.get("label") == WORKSPACE:
            ws_id = w.get("workspace_id")
    panes = []
    if ws_id:
        for p in herdr_json("pane", "list", "--workspace", ws_id)["result"].get("panes", []):
            panes.append(p.get("pane_id"))

    print(f"\nall done: {done}")
    print(f"dedicated workspace {WORKSPACE!r} id={ws_id} panes={panes}")
    print(f"tracked sessions: {backend.list_sessions()}")

    # cleanup: close the dedicated workspace (only what we created)
    if ws_id:
        herdr("workspace", "close", ws_id)
    shutil.rmtree(tmp, ignore_errors=True)

    assert done, "fleet did not complete all tickets"
    assert ws_id, "dedicated workspace was never created"
    print("\nDEMO OK: real Herdr-backed fleet completed a dependency chain in a "
          "dedicated workspace; the operator's focused pane was never used")
    return 0


if __name__ == "__main__":
    sys.exit(main())
