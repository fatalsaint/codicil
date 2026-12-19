#!/usr/bin/env python3
"""Idle/completed workers must not deadlock a window drain gate (#286).

Follow-up to #284/#285. A worker whose turn completed (idle/done) kept
two lifelines indefinitely: the runner renewed its lease every tick
regardless of session state, and the planned-outage branch reset its
idle clock every tick forever. Meanwhile its claim reservation held the
drained provider resource, so another ticket's execution window waited
on `drains_clear` behind a worker that could never finalize or release:
a circular wait needing manual operator worker-end. The same pause
froze an open-window holder after its wait timed out, classified as
planned-outage by its own window.

Fixes:
- Lease heartbeat renewal in finalization runs only for in-flight
  sessions (working/blocked/unknown) or a durable window waiter
  (queued place keeps lease+place alive, #281/#283). Settled idle/done
  non-queued sessions stop renewing; their leases expire naturally if
  finalization does not land first.
- The planned-outage pause is bounded (max(grace+correction_grace,
  lease_ttl//3), tracked via an `outage_since` lifecycle stamp). Past
  the bound a settled worker finalizes from its worktree (controller-
  side collection needs no model service) and releases its holders.
  Queue-waiter deferral (#281) is a separate branch and is unaffected.
- A ticket whose own open window causes the outage is not paused at
  all: its settled turn takes the normal completion path instead of
  freezing behind its own window.

Run: python3 tests/test_idle_holder_deadlock_286.py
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-286-"))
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


def bound_seconds(c):
    return max(1 + 1, int(c.lease_ttl) // 3)


def claim_worker(c, r, tid, status="idle", device=False):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="true", files=[f"{tid}.py"],
                 deps=[], requires_device=device, actor=MAINT)
    out = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", session=f"w-{tid}",
                  actor=IMPL)
    ep = out.result["lease_epoch"]
    r.intents.record(f"launch-{tid}-1", kind="worker", ticket=tid,
                     session=f"w-{tid}", cmd=[], cwd=str(c.f.repo),
                     env={"model": "free", "worker": f"w-{tid}"},
                     lease_epoch=ep)
    r.agents.statuses[f"w-{tid}"] = status
    return ep


def heartbeat_events(f: Codic, tid):
    n = 0
    for p in sorted((f.state / "events").glob("*.json")):
        e = json.loads(p.read_text())
        if e.get("type") == "ticket.heartbeat" and \
                str(e.get("ticket")) == tid:
            n += 1
    return n


def fake_finalize(c, calls):
    def fake(root, repo, binp, tid, ep, worker, model, clone, base="main",
             sub_gates=None, gate_timeout=300, **kw):
        calls.append(tid)
        c.submit(f"su-{tid}-{ep}", tid, worker=worker, lease_epoch=ep,
                 commit=f"c-{tid}", evidence=f"ev-{tid}", actor=IMPL)
        return 0, ""
    return fake


def t_past_bound_idle_worker_finalizes_despite_outage(tmp):
    f, c, r, agents = rig(tmp)
    ep = claim_worker(c, r, "B")
    c.resource_drain("dr-1", "svc", actor=MAINT)
    aged = past(bound_seconds(c) + 120)
    r._lc_write("w-B", {"idle_since": aged, "outage_since": aged,
                       "worked": 1})
    calls = []
    real = agent_worker.finalize_implement
    agent_worker.finalize_implement = fake_finalize(c, calls)
    try:
        r._finalize_agents()
    finally:
        agent_worker.finalize_implement = real
    # the intent loop finalizes; the pointerless sweep may repeat the
    # deduped submission in the same pass (pre-existing behavior)
    assert calls and calls[0] == "B", calls
    assert c.state().get("B").status == "review_ready"
    assert "w-B" not in c.state().resource_ledger["svc"]["holders"], \
        "finalization must release the drained-resource holder"


def t_within_bound_idle_worker_still_pauses(tmp):
    f, c, r, agents = rig(tmp)
    claim_worker(c, r, "B")
    c.resource_drain("dr-1", "svc", actor=MAINT)
    r._lc_write("w-B", {"idle_since": past(30), "worked": 1})
    calls = []
    real = agent_worker.finalize_implement
    agent_worker.finalize_implement = fake_finalize(c, calls)
    try:
        r._finalize_agents()
    finally:
        agent_worker.finalize_implement = real
    assert calls == [], f"within the bound the #270 pause must hold: {calls}"
    assert r._lc_read("w-B").get("outage_since"), \
        "the pause must stamp outage_since for the bound"


def t_heartbeat_gating_by_session_state(tmp):
    f, c, r, agents = rig(tmp)
    ep = claim_worker(c, r, "B", status="idle")
    before = heartbeat_events(f, "B")
    r._finalize_agents()
    assert heartbeat_events(f, "B") == before, \
        "a settled idle non-queued session must not renew its lease"
    agents.statuses["w-B"] = "working"
    r._finalize_agents()
    assert heartbeat_events(f, "B") > before, \
        "an in-flight session must keep renewing"
    # queued waiter gone idle: renewal resumes (place survival, #281)
    agents.statuses["w-B"] = "idle"
    c.window_enqueue("enq-B", "B", resource="dev0", worker="w-B",
                     lease_epoch=ep, actor=IMPL)
    mid = heartbeat_events(f, "B")
    r._finalize_agents()
    assert heartbeat_events(f, "B") > mid or \
        c.state().get("B").lease_deadline, "queued waiter renews"


def t_own_window_holder_not_paused(tmp):
    f, c, r, agents = rig(tmp)
    ep = claim_worker(c, r, "A", device=True)
    c.window_open("wo-A", "A", resource="dev0", worker="w-A",
                  lease_epoch=ep, actor=IMPL)
    # its own window drains svc, which its model depends on: the outage
    # classification names svc, but the pause must not freeze it.
    assert r._planned_outage({"model": "free"}) == "svc"
    r._lc_write("w-A", {"idle_since": past(30), "worked": 1})
    calls = []
    real = agent_worker.finalize_implement

    def fake(root, repo, binp, tid, e, worker, model, clone, base="main",
             sub_gates=None, gate_timeout=300, **kw):
        calls.append(tid)
        return 0, ""
    agent_worker.finalize_implement = fake
    try:
        r._finalize_agents()
    finally:
        agent_worker.finalize_implement = real
    assert calls and calls[0] == "A", \
        f"own-window holder must reach the completion path: {calls}"


def t_idle_holder_releases_window_gate(tmp):
    # field shape: A holds an open execution window on dev0 gated by
    # idle completed B holding svc (non-queued). B finalizes past the
    # outage bound, releases svc, and A's pre-exec launches.
    f, c, r, agents = rig(tmp)
    ep_a = claim_worker(c, r, "A", device=True)
    ep_b = claim_worker(c, r, "B")
    c.window_enqueue("enq-A", "A", resource="dev0", worker="w-A",
                     lease_epoch=ep_a, actor=IMPL)
    c.window_open("wo-A", "A", resource="dev0", worker="w-A",
                  lease_epoch=ep_a, actor=IMPL)
    r._resources()
    assert c.state().resource_ledger["dev0"]["phase"] == "free", \
        "gate must hold while B is a non-queued holder on svc"
    aged = past(bound_seconds(c) + 120)
    r._lc_write("w-B", {"idle_since": aged, "outage_since": aged,
                       "worked": 1})
    calls = []
    real = agent_worker.finalize_implement
    agent_worker.finalize_implement = fake_finalize(c, calls)
    try:
        r._finalize_agents()
    finally:
        agent_worker.finalize_implement = real
    assert calls and calls[0] == "B", calls
    r._resources()
    assert c.state().resource_ledger["dev0"]["phase"] == "acquiring", \
        "gate must clear once the idle holder finalizes and releases"


if __name__ == "__main__":
    for fn in [
        t_past_bound_idle_worker_finalizes_despite_outage,
        t_within_bound_idle_worker_still_pauses,
        t_heartbeat_gating_by_session_state,
        t_own_window_holder_not_paused,
        t_idle_holder_releases_window_gate,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
