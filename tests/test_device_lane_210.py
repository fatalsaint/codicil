#!/usr/bin/env python3
"""The device lane must own device work (issue #210).

Live failure: T01 attempts 2-4 ran t01-width-sweep.sh straight from the
implementer pane - halogen stopped, five widths swept, restored - all
outside the ledger: `codic resources` showed gpu0 free, in_use 0, while
a sweep held /dev/kfd. The exclusive lane existed; nothing connected an
implementer's device obligation to it.

Found while declaring the obligation (operator addendum):
1. `codic ticket amend --resource gpu0` was a silent no-op: the CLI
   passes resources, the contract payload updates, but resources are not
   in the contract digest, so nothing invalidated - the lane-less lease
   kept running and the stored contract blob stayed stale.
2. t.resources (the denormalized copy the acceptance window launch
   reads) is copied only at claim, so a post-claim amendment left the
   window lane-less.

Fixes: an execution-requirement change (resources / requires_device)
invalidates and requeues like a content change; the contract body is
rewritten when it differs; window launch reads contract.resources too;
a contract-level requires_device resolves to [harness] device_resource
at claim; a native implement pane waits for the lane's pre-exec hooks
and its release runs restore/health; the claim reservation carries the
restore map so worker.end cannot skip it.

Run: python3 tests/test_device_lane_210.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import resources as res_mod  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
BIN = str(REPO / "bin" / "codic")

FAILURES: list[str] = []

CAP_TMPL = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
agent_model = "local/cheap"
agent = "oc"
[roles.implementer]
models = ["cheap"]
[harness]
idle_grace_secs = 0
{device}
[coding_agents.oc]
launch = ["opencode", "run"]
cli_model = false
[integration]
branch = "main"
gates = []
timeout_secs = 30
[resources.gpu0]
exclusive = true
{deadline}
[resources.gpu0.hooks]
pre_exec = ["if [ -e {tmp}/window.lock ]; then exit 6; fi; touch {tmp}/pre_exec.done"]
restore = ["if [ -e {tmp}/window.lock ]; then exit 6; fi; touch {tmp}/restore.done"]
health = ["touch {tmp}/health.done"]
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-210-"))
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


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


class Agents:
    def __init__(self):
        self.statuses: dict[str, str] = {}
        self.started: list[str] = []

    def start(self, name, kind, cwd, args=None, label=""):
        self.started.append(name)
        self.statuses[name] = "working"
        return "%1"

    def status(self, name):
        return self.statuses.get(name, "idle")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        pass

    def press_enter(self, name):
        pass

    def stop(self, name):
        self.statuses[name] = "gone"

    def list(self):
        return {}


class HerdrBackend:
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


def make_f(tmp: Path, device=True, deadline_secs=None) -> Codic:
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP_TMPL.format(
        tmp=str(tmp),
        device='device_resource = "gpu0"' if device else "",
        deadline=(f"recovery_deadline_secs = {int(deadline_secs)}"
                  if deadline_secs else "")))
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "a.py").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit",
        "-qm", "base")
    return f


def rig(tmp: Path, device=True, deadline_secs=None):
    f = make_f(tmp, device=device, deadline_secs=deadline_secs)
    c = Controller(f)
    ag = Agents()
    r = Runner(c, HerdrBackend(ag), cwd=str(f.repo), bin_path=BIN)
    return f, c, r, ag


def add(c, tid, resources=(), requires_device=False):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="ok", files=[f"{tid}.py"],
                 deps=[], actor=MAINT, resources=list(resources),
                 requires_device=requires_device)


def in_use(c, name="gpu0"):
    return res_mod.in_use(c.state().resource_ledger, name)


def phase(c, name="gpu0"):
    return c.state().resource_ledger.get(name, {}).get("phase", "free")


def settle(r, tmp, *, until, ticks=80):
    """Tick until `until()` holds (hooks are real subprocesses)."""
    for _ in range(ticks):
        time.sleep(0.03)
        r.tick()
        if until():
            return True
    return False


# -- addendum 1: amend --resource must take effect ------------------------------

def t_amend_resource_requeues_and_reserves(tmp):
    # the live shape: T01 claimed lane-less, operator declared gpu0 on
    # the contract, and the declare changed nothing
    f, c, r, ag = rig(tmp)
    add(c, "A")
    out = c.claim("cl-A", "A", worker="w-a", actor=IMPL, session="impl-a1-a1")
    epoch = out.result["lease_epoch"]
    assert in_use(c) == 0, "lane-less claim holds nothing"
    c.amend_ticket("am-A", "A", resources=["gpu0"], actor=MAINT)
    t = c.state().get("A")
    assert t.status == "proposed", \
        f"resource declare must requeue the lane-less lease: {t.status}"
    assert t.lease_epoch == epoch + 1, t.lease_epoch
    out2 = c.claim("cl-A-2", "A", worker="w-a", actor=IMPL,
                   session="impl-a2-a1")
    # the amend bumped the epoch once (fence the dead lease), the fresh
    # claim bumps it again for the new lease
    assert out2.result["lease_epoch"] == epoch + 2, out2.result
    assert in_use(c) == 1, "the re-claim must hold the lane"
    # the stored contract body follows the amendment (same digest, #210)
    cdir = f.root / "contracts"
    body = json.loads(next(cdir.glob("A/*.json")).read_text())
    assert body.get("resources") == ["gpu0"], body


def t_cli_amend_resource_lands(tmp):
    # the operator's exact command, end to end through the CLI: a ticket
    # already claimed lane-less, then `codic ticket amend --resource gpu0`
    f = make_f(tmp)
    subprocess.run([sys.executable, BIN, "--codic", str(f.root), "ticket",
                    "add", "T1", "--title", "t", "--role", "implementer",
                    "--question", "Q", "--accept", "ok", "--file", "a.py"],
                   capture_output=True, text=True, check=True,
                   cwd=str(f.repo))
    c = Controller(f)
    c.claim("cl-T1", "T1", worker="w-1", actor=IMPL, session="s-1")
    assert in_use(c) == 0
    p = subprocess.run([sys.executable, BIN, "--codic", str(f.root),
                        "ticket", "amend", "T1", "--resource", "gpu0"],
                       capture_output=True, text=True, cwd=str(f.repo))
    assert p.returncode == 0, p.stdout + p.stderr
    amends = [e for e in Journal(f.events_dir).read()
              if e.type == "ticket.amend"]
    assert amends, "no amend journalled"
    assert amends[-1].payload["contract"].get("resources") == ["gpu0"], \
        amends[-1].payload["contract"]
    # the declare must requeue the lane-less lease and the re-claim reserves
    assert c.state().get("T1").status == "proposed", \
        "the CLI declare must requeue the lane-less lease"
    c.claim("cl-T1-2", "T1", worker="w-1", actor=IMPL, session="s-2")
    assert in_use(c) == 1


# -- the contract-level device obligation ---------------------------------------

def t_requires_device_claims_lane(tmp):
    f, c, r, ag = rig(tmp)
    add(c, "D", requires_device=True)
    c.claim("cl-D", "D", worker="w-d", actor=IMPL, session="impl-d1-a1")
    assert in_use(c) == 1, "requires_device must resolve to the lane"
    assert "gpu0" in c.state().get("D").resources


def t_requires_device_without_lane_refused(tmp):
    f, c, r, ag = rig(tmp, device=False)
    try:
        add(c, "D", requires_device=True)
    except Rejection as e:
        assert "device_resource" in str(e), str(e)
        return
    raise AssertionError("a device ticket with no configured lane must be refused")


# -- hooks wrap the implement pane ----------------------------------------------

def t_native_pane_waits_for_pre_exec_then_restores(tmp):
    f, c, r, ag = rig(tmp)
    add(c, "A", resources=["gpu0"])
    r.tick()   # claim + defer + phase 1 launches the pre-exec supervisor
    assert c.state().get("A").status == "implementing"
    assert ag.started == [], "pane must not start before the hooks ran"
    intent = r.intents.by_session().get("impl-a-a1") or {}
    assert (intent.get("env") or {}).get("pending_resource") == "1", intent

    def started():
        if ag.started and not (tmp / "pre_exec.done").exists():
            raise AssertionError("pane started before pre_exec completed")
        return bool(ag.started)
    assert settle(r, tmp, until=started), \
        f"pane never started: phase={phase(c)}"
    assert (tmp / "pre_exec.done").exists(), "pre_exec hook must have run"
    assert phase(c) == "ready", phase(c)
    # the pending marker is gone: lifecycle reconciliation owns the pane
    intent = r.intents.by_session().get("impl-a-a1") or {}
    assert "pending_resource" not in (intent.get("env") or {}), intent
    # the attempt ends: the lane drains through restore/health, not free
    t = c.state().get("A")
    c.submit("su-A", "A", worker="w-a", lease_epoch=t.lease_epoch,
             commit="cafe0000", evidence="e1", actor=IMPL)
    assert phase(c) == "draining", phase(c)
    assert settle(r, tmp, until=lambda: phase(c) == "free"), \
        f"restore never completed: phase={phase(c)}"
    assert (tmp / "restore.done").exists() and (tmp / "health.done").exists()


def t_second_device_ticket_serializes(tmp):
    f, c, r, ag = rig(tmp)
    add(c, "A", resources=["gpu0"])
    add(c, "B", resources=["gpu0"])
    r.tick()
    assert c.state().get("A").status == "implementing"
    assert c.state().get("B").status == "proposed", \
        "the exclusive lane must serialize device work"
    assert settle(r, tmp, until=lambda: ag.started == ["impl-a-a1"])
    t = c.state().get("A")
    c.submit("su-A", "A", worker="w-a", lease_epoch=t.lease_epoch,
             commit="cafe0000", evidence="e1", actor=IMPL)
    # the lane hands over: A's restore/health complete, B claims, B's own
    # pre-exec runs, and only then does B's pane start
    assert settle(r, tmp, until=lambda: c.state().get("B").status
                  == "implementing"), "B must get the lane once A restores"
    assert (tmp / "restore.done").exists(), "A's restore must have run"
    assert settle(r, tmp, until=lambda: ag.started
                  == ["impl-a-a1", "impl-b-a1"]), ag.started
    assert phase(c) == "ready", phase(c)


def t_worker_end_runs_restore(tmp):
    # the claim reservation must carry the restore map: worker.end reads
    # it, and without it the device freed straight to free, hooks skipped
    f, c, r, ag = rig(tmp)
    add(c, "A", resources=["gpu0"])
    c.claim("cl-A", "A", worker="w-a", actor=IMPL, session="impl-a1-a1")
    c.worker_end("we-A", "impl-a1-a1", actor=MAINT)
    assert phase(c) == "draining", \
        f"worker.end freed the device without restoration: {phase(c)}"
    assert settle(r, tmp, until=lambda: phase(c) == "free"), phase(c)
    assert (tmp / "restore.done").exists() and (tmp / "health.done").exists()


# -- single window ownership (addendum comment: payload window vs harness) ------

def t_payload_window_busy_retries_acquire(tmp):
    # the live race: the sweep payload holds its own drain/workload/
    # restore window (host lock); the harness pre-exec must back off
    # (exit 6 -> busy -> retry), never quarantine, and acquire once the
    # payload's window closes
    f, c, r, ag = rig(tmp)
    (tmp / "window.lock").write_text("payload owns the device\n")
    add(c, "A", resources=["gpu0"])
    r.tick()
    assert c.state().get("A").status == "implementing"
    for _ in range(6):
        time.sleep(0.03)
        r.tick()
        assert phase(c) != "quarantined", \
            "a live payload window must not quarantine the lane"
        assert ag.started == [], "pane waits behind the payload window"
    (tmp / "window.lock").unlink()
    assert settle(r, tmp, until=lambda: bool(ag.started)), \
        f"lane never came up after the window closed: {phase(c)}"
    assert phase(c) == "ready", phase(c)


def t_payload_window_busy_retries_restore(tmp):
    # release-side: restore exits 6 while the payload window is live;
    # the lane keeps draining and retrying until the window closes
    f, c, r, ag = rig(tmp)
    add(c, "A", resources=["gpu0"])
    r.tick()
    assert settle(r, tmp, until=lambda: ag.started == ["impl-a-a1"])
    (tmp / "window.lock").write_text("payload still sweeping\n")
    t = c.state().get("A")
    c.submit("su-A", "A", worker="w-a", lease_epoch=t.lease_epoch,
             commit="cafe0000", evidence="e1", actor=IMPL)
    assert phase(c) == "draining", phase(c)
    for _ in range(6):
        time.sleep(0.03)
        r.tick()
        assert phase(c) == "draining", \
            f"busy restore must keep draining, not {phase(c)}"
    (tmp / "window.lock").unlink()
    assert settle(r, tmp, until=lambda: phase(c) == "free"), phase(c)
    assert (tmp / "restore.done").exists()


def t_busy_past_deadline_quarantines(tmp):
    # the retry is bounded: a payload that never releases the lock past
    # the recovery deadline fences the lane (never assume success)
    f, c, r, ag = rig(tmp, deadline_secs=1)
    add(c, "A", resources=["gpu0"])
    r.tick()
    assert settle(r, tmp, until=lambda: ag.started == ["impl-a-a1"])
    (tmp / "window.lock").write_text("payload wedged\n")
    t = c.state().get("A")
    c.submit("su-A", "A", worker="w-a", lease_epoch=t.lease_epoch,
             commit="cafe0000", evidence="e1", actor=IMPL)
    assert settle(r, tmp, until=lambda: phase(c) == "quarantined"), \
        f"busy past the deadline must quarantine: {phase(c)}"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
