#!/usr/bin/env python3
"""Declared mode retires the qualification scheduler too (#288).

#275 exempted claim, _qual_block and _scope_hold from qualification in
declared mode, but Runner._scope_tickets still built qualification
candidates whenever qualification was enforced and re-launched the
architect on every tick for `blocked_reservation` outcomes: when the
architect's named blockers sat outside the ticket's effective scope,
qual_requalify's absence-of-overlap check read as "cleared" forever
(13 launches in 3 minutes in the field, no state change). The scheduler
now skips qualification launches entirely in declared mode, matching
claim and the dispatch blockers; `claim --next` ready filtering follows
the same exemption. Enforced (v2-compat) behavior is unchanged.

Run: python3 tests/test_declared_qualification_288.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic_fleet  # noqa: E402
from codic.cli import _ready_ids  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
FAILURES: list[str] = []

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[roles.implementer]
models = ["cheap"]
limit = 2
[roles.architect]
models = ["cheap"]
limit = 1
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""

POLICY_DECLARED = '[preconditions]\nmode = "declared"\n[scope]\nenforce = false\n'


class Agents:
    def __init__(self):
        self.started: list[str] = []
        self.statuses: dict[str, str] = {}
        self.prompts: list[tuple[str, str]] = []
        self.cwd_of: dict[str, str] = {}

    def start(self, name, kind, cwd, args=None, label=""):
        self.started.append(name)
        self.statuses[name] = "working"
        self.cwd_of[name] = str(cwd)
        return "%1"

    def list(self):
        return {n: {"cwd": c} for n, c in self.cwd_of.items()
                if self.statuses.get(n) != "gone"}

    def panes_with_cwd(self, cwd):
        return []

    def close_pane(self, pane):
        pass

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        self.prompts.append((name, text))

    def stop(self, name):
        self.statuses[name] = "gone"

    def press_enter(self, name):
        pass


class Backend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return [n for n, s in self.agents.statuses.items() if s != "gone"]

    def live(self, name):
        return self.agents.live(name)

    def terminate(self, name):
        self.agents.stop(name)

    def launch(self, session, cmd, cwd, env):
        pass


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-288-"))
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


def rig(tmp: Path, declared=True):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    if declared:
        f.policy_path.write_text(POLICY_DECLARED)
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    codic_fleet.install(c)
    agents = Agents()
    r = Runner(c, Backend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, agents


def add(c, tid, files):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="true", files=list(files),
                 deps=[], actor=MAINT)


def qualify(c, tid, outcome, **kw):
    return c.ticket_qualify(f"q-{tid}-{outcome}", tid, by="arch-1",
                            outcome=outcome,
                            actor={"role": "architect", "id": "arch-1"}, **kw)


def t_declared_blocked_reservation_never_relaunches(tmp):
    f, c, r, agents = rig(tmp, declared=True)
    add(c, "A", ["src/A.py"])
    add(c, "B", ["src/Z.py"])
    qualify(c, "B", "self_sufficient")
    c.claim("cl-B", "B", worker="w-B", actor=IMPL, session="s-b")
    # architect reported blockers OUTSIDE A's declared scope (src/Z.py):
    # qual_requalify reads absence of in-scope overlap as cleared.
    qualify(c, "A", "blocked_reservation",
            reason="src/Z.py held by active B")
    for _ in range(3):
        assert r._scope_tickets() == []
    assert agents.started == [], \
        f"declared mode must not launch qualification: {agents.started}"
    # and claim itself admits in declared mode (retired gate, #275)
    c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
    assert c.state().get("A").status == "implementing"


def t_declared_unqualified_not_launched(tmp):
    f, c, r, agents = rig(tmp, declared=True)
    add(c, "A", ["src/A.py"])
    assert r._scope_tickets() == []
    assert agents.started == []
    assert "A" in _ready_ids(c), \
        "claim --next must offer declared-mode tickets without qualification"


def t_enforced_still_launches_architect(tmp):
    f, c, r, agents = rig(tmp, declared=False)
    add(c, "A", ["src/A.py"])
    out = r._scope_tickets()
    assert out, "enforced mode must still schedule qualification"
    assert agents.started == ["arch-a"], agents.started
    assert "A" not in _ready_ids(c), \
        "enforced claim --next still filters unqualified tickets"


if __name__ == "__main__":
    for fn in [
        t_declared_blocked_reservation_never_relaunches,
        t_declared_unqualified_not_launched,
        t_enforced_still_launches_architect,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
