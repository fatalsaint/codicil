#!/usr/bin/env python3
"""A settled session with a live own window must not be finalized (#287).

Follow-up to #286: the own-window exemption from the planned-outage
pause routed an idle/done holder straight into idle finalization even
while its device workload was still running under the open window.
Submit correctly refused (open window, #267), the runner converted the
refusal into an infra attempt.fail, and a duplicate attempt launched
beside the still-running payload.

Now: while the ticket's own window is in its active phase (lane
acquiring/ready) idle finalization defers (idle clock pauses, lease
keeps renewing, one prompt per window tells the agent to close when
done). A submit refusal while any own window is open defers in the
outcome path instead of attempt-failing, for the not-yet-acquired
phase too. The #286 timed-out-holder path (window reserved, lane never
acquired) still reaches finalization once; its refusal defers and
throttles instead of burning the attempt.

Run: python3 tests/test_own_window_finalize_287.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic_fleet  # noqa: E402
from codic.controller import Controller, _fmt, _parse  # noqa: E402
from codic.fs import now_utc  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import agent_worker  # noqa: E402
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
depends_on = ["svc"]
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
timeout_secs = 30
[harness]
idle_grace_secs = 1
correction_grace_secs = 1
device_resource = "dev0"
[resources.svc]
capacity = 4
[resources.dev0]
exclusive = true
window_scoped = true
drains = ["svc"]
recovery_deadline_secs = 30
[resources.dev0.hooks]
pre_exec = ["true"]
restore = ["true"]
"""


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


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-287-"))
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


def past(seconds):
    return _fmt(_parse(now_utc()) - timedelta(seconds=seconds))


def claim_device(c, r, tid):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="true", files=[f"{tid}.py"],
                 deps=[], requires_device=True, actor=MAINT)
    out = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", session=f"w-{tid}",
                  actor=IMPL)
    ep = out.result["lease_epoch"]
    r.intents.record(f"launch-{tid}-1", kind="worker", ticket=tid,
                     session=f"w-{tid}", cmd=[], cwd=str(c.f.repo),
                     env={"model": "free", "worker": f"w-{tid}"},
                     lease_epoch=ep)
    r.agents.statuses[f"w-{tid}"] = "idle"
    return ep


def heartbeat_events(f: Codic, tid):
    n = 0
    for p in sorted((f.state / "events").glob("*.json")):
        e = json.loads(p.read_text())
        if e.get("type") == "ticket.heartbeat" and \
                str(e.get("ticket")) == tid:
            n += 1
    return n


def settle_lane(c, r, want, seconds=15.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        r._resources()
        reconcile(c, Backend(r.agents), supervisor=r.sup)
        if c.state().resource_ledger["dev0"]["phase"] == want:
            return want
        time.sleep(0.05)
    return c.state().resource_ledger["dev0"]["phase"]


def fake_submit(c, calls):
    """Mirror agent_worker.finalize_implement's contract: a submit
    refusal returns (1, 'refused: ...'), it does not raise."""
    from codic.controller import Rejection
    def fake(root, repo, binp, tid, ep, worker, model, clone, base="main",
             sub_gates=None, gate_timeout=300, **kw):
        calls.append(tid)
        try:
            c.submit(f"su-{tid}-{ep}", tid, worker=worker, lease_epoch=ep,
                     commit=f"c-{tid}", evidence=f"ev-{tid}", actor=IMPL)
        except Rejection as e:
            return 1, f"refused: {e}"
        return 0, ""
    return fake


def t_active_own_window_defers_finalize(tmp):
    f, c, r, agents = rig(tmp)
    ep = claim_device(c, r, "A")
    c.window_open("wo-A", "A", resource="dev0", worker="w-A",
                  lease_epoch=ep, actor=IMPL)
    assert settle_lane(c, r, "ready") == "ready"
    r._lc_write("w-A", {"idle_since": past(30), "worked": 1})
    hb0 = heartbeat_events(f, "A")
    calls = []
    real = agent_worker.finalize_implement
    agent_worker.finalize_implement = fake_submit(c, calls)
    try:
        r._finalize_agents()
    finally:
        agent_worker.finalize_implement = real
    assert calls == [], f"finalize must defer while own window is active: {calls}"
    t = c.state().get("A")
    assert t.status == "implementing" and t.leased_to == "w-A", t.status
    assert c.state().resource_ledger["dev0"].get("windows"), \
        "the window must stay open"
    assert heartbeat_events(f, "A") > hb0, \
        "lease must keep renewing while the workload window is active"
    assert [n for n, _ in agents.prompts] == ["w-A"], agents.prompts
    # closing the window (agent-side) unblocks finalization
    c.window_close("wc-A", "A", resource="dev0", worker="w-A",
                   lease_epoch=ep, actor=IMPL)
    settle_lane(c, r, "free")
    agent_worker.finalize_implement = fake_submit(c, calls)
    try:
        r._lc_write("w-A", {"idle_since": past(30), "worked": 1})
        r._finalize_agents()
    finally:
        agent_worker.finalize_implement = real
    assert calls and calls[0] == "A", calls
    assert c.state().get("A").status == "review_ready"


def t_submit_refusal_defers_not_fails(tmp):
    # window reserved but lane never acquired (phase free): finalize is
    # attempted once, submit refuses (open window), and the outcome must
    # defer + throttle instead of infra attempt-failing the attempt.
    f, c, r, agents = rig(tmp)
    ep = claim_device(c, r, "A")
    c.window_open("wo-A", "A", resource="dev0", worker="w-A",
                  lease_epoch=ep, actor=IMPL)
    assert c.state().resource_ledger["dev0"]["phase"] == "free"
    r._lc_write("w-A", {"idle_since": past(30), "worked": 1})
    calls = []
    real = agent_worker.finalize_implement
    agent_worker.finalize_implement = fake_submit(c, calls)
    try:
        r._finalize_agents()
        t = c.state().get("A")
        assert t.status == "implementing", \
            f"open-window refusal must not attempt-fail: {t.status}"
        assert t.attempts == 1, \
            f"attempt count must stay at the claimed attempt: {t.attempts}"
        assert calls == ["A"], calls
        # throttled: an immediate second pass does not re-finalize
        r._finalize_agents()
        assert calls == ["A"], f"retry must throttle behind the window: {calls}"
    finally:
        agent_worker.finalize_implement = real


def t_outcome_defers_on_open_window_refusal(tmp):
    f, c, r, agents = rig(tmp)
    ep = claim_device(c, r, "A")
    c.window_open("wo-A", "A", resource="dev0", worker="w-A",
                  lease_epoch=ep, actor=IMPL)
    t = c.state().get("A")
    intent = r.intents.by_session()["w-A"]
    landed = r._finalize_worker_outcome(
        "w-A", intent, t, "A", ep, "w-A",
        (1, "refused: A has an open resource window on dev0: finish the workload"))
    assert landed is False, "open-window refusal must defer, not land"
    t = c.state().get("A")
    assert t.status == "implementing" and t.attempts == 1, (t.status, t.attempts)
    assert "w-A" in r.intents.by_session(), "intent kept for the retry"


if __name__ == "__main__":
    for fn in [
        t_active_own_window_defers_finalize,
        t_submit_refusal_defers_not_fails,
        t_outcome_defers_on_open_window_refusal,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
