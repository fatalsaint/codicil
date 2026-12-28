#!/usr/bin/env python3
"""Runner liveness must be observable to workers (issue #283).

`codic runner status` read only the pidfile that solely `codic boot`
wrote, so a healthy direct-launched (`codic-fleet run`) runner reported
running=false/pid=null while alive and indistinguishable from dead. There
was no durable heartbeat, no worker escalation path short of failing the
attempt, and the safe-wait behavior during a runner outage (heartbeat
your own lease, escalate, do not self-cancel) was nowhere documented or
injected.

Now: every runner launch mode writes the pidfile (`Runner.run`), every
tick persists a heartbeat {pid, at, log}, and status reports running /
responsive / last_tick from those durable records. Workers hold a lease
fence and can `codic escalate` (a journalled, notified, maintainer-
resolvable infrastructure decision) without failing their attempt, and
the injected window guidance tells them to heartbeat, check
`runner status`, and escalate instead of cancelling a durable wait when
the runner is suspected down. A queue place survives a runner outage
while the worker heartbeats its lease; duplicate --wait processes still
collapse to the single durable place.

Run: python3 tests/test_runner_liveness_283.py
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
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller, Rejection, _fmt, _parse  # noqa: E402
from codic.fs import atomic_write, now_utc  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic.cli import cmd_decide, cmd_escalate, cmd_runner  # noqa: E402
from codic_fleet.backend import MockBackend  # noqa: E402
from codic_fleet.cli import _human_decisions  # noqa: E402
import codic.cli as _core_cli  # noqa: E402
_core_cli._human_decisions = _human_decisions  # composition, as codicil_cli.build() does
from codic_fleet.reconciler import reconcile  # noqa: E402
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
[models.cheap]
family = "c"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[roles.implementer]
models = ["cheap"]
[resources.gpu0]
exclusive = true
window_scoped = true
[harness]
backend = "herdr"
device_resource = "gpu0"
idle_grace_secs = 0
correction_grace_secs = 0
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-283-"))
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


def rig(tmp: Path):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    return f, c


def runner_status(f: Codic):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cmd_runner(f, SimpleNamespace(action="status"))
    assert rc == 0
    return json.loads(buf.getvalue())


def claimed(c: Controller, tid="A"):
    c.add_ticket(f"add-{tid}", tid, title="device ticket", role="implementer",
                 question="Q?", acceptance="device evidence", files=[],
                 deps=[], actor=MAINT, requires_device=True)
    out = c.claim(f"cl-{tid}", tid, worker="w-a", actor=IMPL,
                  session="impl-a1-a1")
    return out.result["lease_epoch"]


def t_run_writes_pidfile_and_heartbeat(tmp):
    f, c = rig(tmp)
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.run(interval=0.01, max_ticks=2)
    # pidfile removed on clean exit; heartbeat remains as the durable
    # last-tick record naming the (now exited, but here still-live test)
    # process
    hb = json.loads(f.runner_heartbeat_path.read_text())
    assert hb["pid"] == os.getpid(), hb
    assert hb["at"], hb
    st = runner_status(f)
    assert st["pid"] == os.getpid(), st
    assert st["running"] is True, st
    assert st["last_tick"] == hb["at"], st
    assert st["responsive"] is True, st
    assert st["heartbeat_age_secs"] is not None and \
        st["heartbeat_age_secs"] < 120, st


def t_tick_updates_heartbeat(tmp):
    f, c = rig(tmp)
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.tick()
    hb = json.loads(f.runner_heartbeat_path.read_text())
    assert hb["pid"] == os.getpid() and hb["at"], hb
    pid_text = f.runner_pid_path.read_text()
    assert int(pid_text.strip()) == os.getpid(), pid_text


def t_status_distinguishes_dead_and_stale(tmp):
    f, c = rig(tmp)
    # dead runner: heartbeat names a pid that no longer exists, old tick
    proc = subprocess.Popen(["sleep", "30"])
    dead_pid = proc.pid
    proc.terminate()
    proc.wait()
    old = _fmt(_parse(now_utc()) - timedelta(seconds=3600))
    atomic_write(f.runner_heartbeat_path,
                 json.dumps({"pid": dead_pid, "at": old}))
    st = runner_status(f)
    assert st["running"] is False and st["pid"] == dead_pid, st
    assert st["responsive"] is False and st["last_tick"] == old, st
    # alive but stale heartbeat (hung runner): running, not responsive
    atomic_write(f.runner_heartbeat_path,
                 json.dumps({"pid": os.getpid(), "at": old}))
    st = runner_status(f)
    assert st["running"] is True and st["responsive"] is False, st
    assert st["heartbeat_age_secs"] >= 3600, st


def t_no_runner_records(tmp):
    f, c = rig(tmp)
    st = runner_status(f)
    assert st["running"] is False and st["pid"] is None, st
    assert st["last_tick"] is None and st["responsive"] is False, st


def t_escalate_opens_decision_and_decide_resolves(tmp):
    f, c = rig(tmp)
    epoch = claimed(c)
    out = c.escalate("esc-A-1", "A", worker="w-a", lease_epoch=epoch,
                     reason="runner process gone; window wait held",
                     actor=IMPL)
    assert out.result["decision"] == "worker-escalation:A", out.result
    rec = c.state().decisions.get("worker-escalation:A")
    assert rec and rec.get("status") == "open", rec
    assert rec.get("kind") == "infrastructure", rec
    assert "runner process gone" in rec.get("reason", ""), rec
    # escalation does not touch the lease or the attempt
    t = c.state().get("A")
    assert t.status == "implementing" and t.leased_to == "w-a"
    # a second escalation while open is refused, not duplicated
    try:
        c.escalate("esc-A-2", "A", worker="w-a", lease_epoch=epoch,
                   reason="still down", actor=IMPL)
        raise AssertionError("duplicate open escalation must refuse")
    except Rejection as e:
        assert "already" in str(e), e
    # a stale worker cannot escalate
    try:
        c.escalate("esc-A-3", "A", worker="w-a", lease_epoch=epoch + 9,
                   reason="x", actor=IMPL)
        raise AssertionError("stale epoch must refuse")
    except Rejection:
        pass
    # maintainer resolves by decision id through codic decide
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cmd_decide(f, SimpleNamespace(target="worker-escalation:A",
                                           op_id="decide-op-1"))
    assert rc == 0, buf.getvalue()
    rec = c.state().decisions.get("worker-escalation:A")
    assert rec.get("status") == "resolved", rec


def t_escalate_cli(tmp):
    f, c = rig(tmp)
    epoch = claimed(c)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cmd_escalate(f, SimpleNamespace(
            id="A", worker="w-a", epoch=epoch, role="implementer",
            reason="suspected runner death at 01:10Z", op_id="esc-cli-1"))
    assert rc == 0, buf.getvalue()
    assert c.state().decisions["worker-escalation:A"]["status"] == "open"


def t_queue_place_survives_outage_with_worker_heartbeat(tmp):
    f, c = rig(tmp)
    epoch = claimed(c)
    c.window_enqueue("enq-A", "A", resource="gpu0", worker="w-a",
                     lease_epoch=epoch, actor=IMPL)
    be = MockBackend(f.sessions_dir)
    # runner down, worker self-heartbeats: deadline extends, place kept
    c.heartbeat("hb-A-1", "A", worker="w-a", lease_epoch=epoch, actor=IMPL)
    reconcile(c, be)
    q = c.state().resource_ledger["gpu0"].get("window_queue") or []
    assert len(q) == 1 and q[0]["ticket"] == "A", q
    assert c.state().get("A").status == "implementing"
    # duplicate --wait reattachment collapses to the same single place
    try:
        c.window_enqueue("enq-A-dup", "A", resource="gpu0", worker="w-a",
                         lease_epoch=epoch, actor=IMPL)
        raise AssertionError("duplicate enqueue must refuse")
    except Rejection as e:
        assert "already queued" in str(e), e
    assert len(c.state().resource_ledger["gpu0"]["window_queue"]) == 1


def t_window_guidance_tells_safe_wait(tmp):
    f, c = rig(tmp)
    epoch = claimed(c)
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    text = r._window_guidance(c.state().get("A"), "w-a", epoch)
    assert "heartbeat" in text, text
    assert "runner status" in text, text
    assert "escalate" in text, text
    assert "do not cancel" in text.lower() or \
        "not cancel" in text.lower(), text


if __name__ == "__main__":
    for fn in [
        t_run_writes_pidfile_and_heartbeat,
        t_tick_updates_heartbeat,
        t_status_distinguishes_dead_and_stale,
        t_no_runner_records,
        t_escalate_opens_decision_and_decide_resolves,
        t_escalate_cli,
        t_queue_place_survives_outage_with_worker_heartbeat,
        t_window_guidance_tells_safe_wait,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
