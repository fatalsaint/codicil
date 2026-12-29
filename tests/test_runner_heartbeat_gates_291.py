#!/usr/bin/env python3
"""Runner heartbeat must stay fresh during synchronous gates (#291).

Submission gates run synchronously inside the runner's tick
(finalize_implement -> _submission_gates subprocesses). The heartbeat
was written only at tick end, so a >600s healthy gate read as
`responsive=false` in `codic runner status` while the runner and its
gate child were alive and progressing.

Fix: a heartbeat thread keeps the durable record fresh while the main
thread is blocked, gate progress (command, pid, elapsed) rides in the
heartbeat, and `runner status` surfaces it with child liveness.

Run: python3 -B tests/test_runner_heartbeat_gates_291.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic_fleet  # noqa: E402
from codic.cli import cmd_runner  # noqa: E402
from codic.controller import Controller, _fmt, _parse  # noqa: E402
from codic.fs import now_utc  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import agent_worker  # noqa: E402
from codic_fleet.backend import MockBackend  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
FAILURES: list[str] = []

CAP = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.free]
family = "f"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[roles.implementer]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 60
[harness]
idle_grace_secs = 1
correction_grace_secs = 1
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-291-"))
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


class Agents:
    def __init__(self):
        self.statuses: dict[str, str] = {}
        self.prompts: list[tuple[str, str]] = []

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        self.prompts.append((name, text))

    def start(self, *a, **k):
        pass

    def stop(self, name):
        self.statuses[name] = "gone"

    def press_enter(self, name):
        pass

    def ensure_workspace(self, root):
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


def rig(tmp: Path):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    codic_fleet.install(c)
    c.add_ticket("add-T1", "T1", title="t", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 actor=MAINT)
    cl = c.claim("cl-T1", "T1", worker="w-T1", actor=IMPL, session="w-T1")
    ep = cl.result["lease_epoch"]
    agents = Agents()
    agents.statuses["w-T1"] = "idle"
    r = Runner(c, Backend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.intents.record("launch-T1-1", kind="worker", ticket="T1",
                     session="w-T1", cmd=[], cwd=str(f.repo),
                     env={"model": "free", "worker": "w-T1"}, lease_epoch=ep)
    return f, c, r, ep


def read_hb(f):
    try:
        return json.loads(f.runner_heartbeat_path.read_text())
    except (OSError, ValueError):
        return {}


def runner_status(f):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cmd_runner(f, SimpleNamespace(action="status"))
    assert rc == 0
    return json.loads(buf.getvalue())


def t_heartbeat_fresh_during_blocking_gate(tmp):
    f, c, r, ep = rig(tmp)
    r._hb_interval = 0.2
    seen_at = []
    gate_seen = {}

    def fake_finalize(root, repo, binp, tid, e, worker, model, clone,
                      base="main", sub_gates=None, gate_timeout=300, **kw):
        # run the REAL gate machinery against a blocking child
        for _res in agent_worker._submission_gates(
                Path(clone), ["sleep 4"], "deadbeef", 30):
            pass
        c.submit(f"su-{tid}-{e}", tid, worker=worker, lease_epoch=e,
                 commit="c1", evidence="ev", actor=IMPL)
        return 0, ""
    real = agent_worker.finalize_implement
    agent_worker.finalize_implement = fake_finalize
    # idle past grace so finalize fires immediately in the tick
    from datetime import timedelta
    r._lc_write("w-T1", {"idle_since": _fmt(_parse(now_utc())
                                            - timedelta(seconds=30)),
                         "worked": 1})

    stop_watch = threading.Event()

    def watch():
        while not stop_watch.is_set():
            hb = read_hb(f)
            if hb.get("at"):
                if not seen_at or seen_at[-1] != hb["at"]:
                    seen_at.append(hb["at"])
            g = hb.get("gate") or {}
            if g.get("cmd") and "status" not in gate_seen:
                gate_seen.update(g)
                gate_seen["status"] = runner_status(f)
            time.sleep(0.05)
    watcher = threading.Thread(target=watch, daemon=True)
    runner_thread = threading.Thread(
        target=lambda: r.run(interval=0.05, max_ticks=1), daemon=True)
    agent_worker.finalize_implement = fake_finalize
    try:
        watcher.start()
        runner_thread.start()
        runner_thread.join(timeout=30)
        stop_watch.set()
        watcher.join(timeout=5)
    finally:
        agent_worker.finalize_implement = real
    assert gate_seen.get("cmd") and "sleep 4" in gate_seen["cmd"], gate_seen
    assert gate_seen.get("pid"), gate_seen
    st = gate_seen.get("status") or {}
    assert st.get("responsive") is True, st
    gate = st.get("gate") or {}
    assert gate.get("child_alive") is True, st
    assert gate.get("elapsed_secs", -1) >= 0, st
    assert len(seen_at) >= 3, \
        f"heartbeat must advance repeatedly during the gate: {seen_at}"
    assert c.state().get("T1").status == "review_ready"
    after = runner_status(f)
    assert after.get("gate") is None, after


def t_gate_registry_roundtrip(tmp):
    agent_worker.gate_progress_end()
    assert agent_worker.gate_progress_snapshot() is None
    agent_worker.gate_progress_begin("sleep 1", 12345)
    snap = agent_worker.gate_progress_snapshot()
    assert snap and snap["cmd"] == "sleep 1" and snap["pid"] == 12345, snap
    assert snap["started_at"] > 0
    agent_worker.gate_progress_end()
    assert agent_worker.gate_progress_snapshot() is None


if __name__ == "__main__":
    for fn in [
        t_gate_registry_roundtrip,
        t_heartbeat_fresh_during_blocking_gate,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
