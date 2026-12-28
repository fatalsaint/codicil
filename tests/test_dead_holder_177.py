#!/usr/bin/env python3
"""Dead-session ledger holders and drain-block visibility (issue #177).

Live failure: a recover worker (`int-60`) was started with a resource
holder, the runner restarted mid-recovery, startup recovery completed the
merge via another path, and no worker.end ever released the holder. Every
validation window whose drains included that resource then stalled
forever with zero journal events - `drains_clear` requires zero holders
and nothing swept the ghost.

Fix: reconciliation releases ledger holders whose session is gone and
whose ticket has moved on (the ticket's own assignment is the proof; a
starting or bounded-by-lease session is never cut off), and a window
drain-blocked beyond the threshold opens a decision instead of stalling
silently.

Run: python3 tests/test_dead_holder_177.py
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

from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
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
[roles.implementer]
models = ["cheap"]
limit = 2
[resources.gpu0]
exclusive = true
recovery_deadline_secs = 30
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-177-"))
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


class FakeBackend:
    name = "herdr"

    def __init__(self, live=()):
        self._live = set(live)

    def available(self):
        return True

    def list_sessions(self):
        return sorted(self._live)

    def live(self, name):
        return name in self._live

    def terminate(self, name):
        self._live.discard(name)

    def launch(self, session, cmd, cwd, env):
        self._live.add(session)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp, live=()):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    r = Runner(c, FakeBackend(live), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r


def holders(c, res="gpu0"):
    e = c.state().resource_ledger.get(res) or {}
    return dict(e.get("holders") or {})


def t_sweep_releases_leaked_holder(tmp):
    f, c, r = rig(tmp)
    # the exact evidence shape: a recover worker started with a resource,
    # then died without worker.end (runner restart mid-recovery)
    c.worker_start("ws-int60", "int-60", role="integrator", ticket="",
                   kind="recover", model=None, resources=["gpu0"],
                   actor={"role": "integrator", "id": "int-60"})
    assert "int-60" in holders(c)
    rep = reconcile(c, r.backend)
    assert "gpu0:int-60" in rep.get("holders_swept", []), rep
    assert "int-60" not in holders(c), "leaked holder must be released"


def t_sweep_keeps_live_holder(tmp):
    f, c, r = rig(tmp, live=["int-60"])
    c.worker_start("ws-int60", "int-60", role="integrator", ticket="",
                   kind="recover", model=None, resources=["gpu0"],
                   actor={"role": "integrator", "id": "int-60"})
    reconcile(c, r.backend)
    assert "int-60" in holders(c), "a live holder is never swept"


def t_sweep_keeps_assigned_holder(tmp):
    f, c, r = rig(tmp)
    c.add_ticket("add-A", "A", title="gpu work", role="implementer",
                 question="Q?", acceptance="true", files=["src/A.py"],
                 deps=[], actor=MAINT)
    c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="w-A",
            resources=["gpu0"])
    # not live (pane still starting), but the ticket's assignment IS this
    # session: the lease bounds it; the sweep must not cut off a starter
    assert "w-A" in holders(c)
    reconcile(c, r.backend)
    t = c.state().get("A")
    if t.status == "implementing":
        assert "w-A" in holders(c), "the assigned holder must survive"


def t_drain_block_decision(tmp):
    f, c, r = rig(tmp)
    r._drain_block_note("45", "resource 'svc' still has 1 holder(s)")
    assert c.state().decisions == {}, "below threshold: no decision yet"
    # age the note past the threshold
    path = Path(f.state) / "lifecycle" / "drain_blocks.json"
    notes = json.loads(path.read_text())
    from codic_fleet.runner import _fmt, _parse
    from codic.fs import now_utc
    from datetime import timedelta
    old = _fmt(_parse(now_utc()) - timedelta(seconds=r.DRAIN_BLOCK_NOTICE_SECS + 5))
    notes["45"]["first_seen"] = old
    path.write_text(json.dumps(notes))
    r._drain_block_note("45", "resource 'svc' still has 1 holder(s)")
    d = c.state().decisions.get("drain-block:45")
    assert d and d["status"] == "open", c.state().decisions
    assert "drain-blocked" in d["subject"] and "holder" in d["reason"]
    # clearing removes the note AND resolves the decision (#185: producer-
    # owned decisions are resolved by their producer when the condition
    # clears); re-blocking opens a fresh generation
    r._drain_block_note("45", "")
    assert not json.loads(path.read_text()).get("45")
    assert c.state().decisions["drain-block:45"]["status"] == "resolved", \
        "clearing the block must resolve the decision"
    r._drain_block_note("45", "resource 'svc' still has 1 holder(s)")
    notes = json.loads(path.read_text())
    # a distinct age bucket: the open op id is deduped per bucket
    notes["45"]["first_seen"] = _fmt(
        _parse(now_utc()) - timedelta(seconds=r.DRAIN_BLOCK_NOTICE_SECS + 605))
    path.write_text(json.dumps(notes))
    r._drain_block_note("45", "resource 'svc' still has 1 holder(s)")
    d = c.state().decisions["drain-block:45"]
    assert d["status"] == "open" and d["generation"] == 2, d


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
