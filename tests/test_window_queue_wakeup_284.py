#!/usr/bin/env python3
"""Window queue heads are woken; queued holders do not deadlock the
window supervisor (issue #284).

Two gaps in the separate-drain-resource geometry (lane gpu0 drains an
LLM service resource held by the opener and by queued implementers):

1. An implementer blocked inside `window open --wait` resumes by itself,
   but one that ended its turn idle holding the durable queue place is
   never prompted when it becomes head and the lane frees: idle
   finalization defers silently (#281) and `window_open` is
   agent-initiated, so the head parks indefinitely in front of every
   waiter behind it. The runner now prompts a settled idle head waiter
   once per headship (lane/session/epoch/queued-at) when the lane has
   no open window and is not fenced.

2. The claim-time/acceptance window supervisor launches only when
   `drains_clear` sees zero holders on the drain targets. The opener
   and queued tickets hold the drained resource by claim reservation
   and cannot release it without their own windows (submit refuses
   while queued, finalization defers, heartbeats renew), so the
   supervisor waited forever. Holdings of the opener ticket and of
   tickets queued for that lane are now excluded from the supervisor
   gate: those agents are already parked, stopping the service under
   them is the planned-outage shape (#270), and their holders stay
   recorded for admission. Non-queued holders still gate exactly as
   before. Execution-scoped implementer windows never hit this gate
   (ordinary acquire path); the fix covers the supervisor paths.

Run: python3 tests/test_window_queue_wakeup_284.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic_fleet  # noqa: E402
from codic import resources as res_mod  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
FAILURES: list[str] = []


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-284-"))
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


class FakeBackend:
    name = "herdr"

    def __init__(self, agents=None):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return False

    def terminate(self, name):
        pass

    def launch(self, session, cmd, cwd, env):
        pass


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


def rig(tmp: Path, agents=None):
    """gpu0 lane drains a separate llm resource (capacity 4)."""
    log = tmp / "hooks.log"
    pre = tmp / "pre.py"
    pre.write_text(f"open(r'{log}','a').write('pre\\n')\n")
    restore = tmp / "restore.py"
    restore.write_text(f"open(r'{log}','a').write('restore\\n')\n")
    cap = f"""
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.free]
family = "f"
provider = "p"
cost = "free"
agent_model = "local/pinned"
depends_on = ["llm"]
[roles.implementer]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30

[harness]
device_resource = "gpu0"
lease_ttl_secs = 3600

[resources.llm]
capacity = 4

[resources.gpu0]
exclusive = true
window_scoped = true
drains = ["llm"]
recovery_deadline_secs = 30

[resources.gpu0.hooks]
pre_exec = ["{sys.executable} {pre}"]
restore = ["{sys.executable} {restore}"]
"""
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(cap)
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    codic_fleet.install(c)
    be = FakeBackend(agents)
    r = Runner(c, be, cwd=str(f.repo), bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, log


def claim(c, tid, session=None):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="true", files=[f"{tid}.py"],
                 deps=[], requires_device=True, actor=MAINT)
    out = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}",
                  session=session or f"w-{tid}", actor=IMPL)
    return out.result["lease_epoch"]


def enqueue(c, tid, epoch):
    return c.window_enqueue(f"enq-{tid}-{epoch}", tid, resource="gpu0",
                            worker=f"w-{tid}", lease_epoch=epoch, actor=IMPL)


def open_window(c, tid, epoch):
    return c.window_open(f"wo-{tid}-{epoch}", tid, resource="gpu0",
                         worker=f"w-{tid}", lease_epoch=epoch, actor=IMPL)


def llm_holders(c):
    return c.state().resource_ledger.get("llm", {}).get("holders", {})


# -- supervisor drain gate ----------------------------------------------------

def t_drains_clear_exclusion_unit(tmp):
    ledger = {"llm": {"holders": {"s1": "A", "s2": "B", "s3": "C"}}}
    ok, _ = res_mod.drains_clear(ledger, ["llm"])
    assert not ok
    ok, _ = res_mod.drains_clear(ledger, ["llm"], exclude_tickets={"A", "B"})
    assert not ok, "non-queued holder C must still gate"
    ok, why = res_mod.drains_clear(ledger, ["llm"],
                                   exclude_tickets={"A", "B", "C"})
    assert ok and why == "", (ok, why)


def _window_supervisor_rig(tmp, queue_b=True):
    f, c, r, log = rig(tmp)
    ep_a = claim(c, "A")
    ep_b = claim(c, "B")
    assert llm_holders(c), "both claims must hold the llm resource"
    assert set(llm_holders(c).values()) == {"A", "B"}, llm_holders(c)
    enqueue(c, "A", ep_a)
    open_window(c, "A", ep_a)
    assert c.state().resource_ledger["llm"].get("drained"), \
        "opening the lane window marks llm drained"
    if queue_b:
        enqueue(c, "B", ep_b)
    r.intents.record("window-A-1", kind="window", ticket="A", session="w-A",
                     cmd=[], cwd=str(f.repo),
                     env={"worker": "w-A", "workload": "true",
                          "drains": ["llm"]},
                     lease_epoch=ep_a)
    return f, c, r, log, ep_a, ep_b


def t_supervisor_launches_despite_queued_holder(tmp):
    f, c, r, log, ep_a, ep_b = _window_supervisor_rig(tmp, queue_b=True)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        r._resources()
        reconcile(c, FakeBackend(), supervisor=r.sup)
        if log.exists() and "pre" in log.read_text().split():
            break
        time.sleep(0.05)
    lines = log.read_text().split() if log.exists() else []
    assert "pre" in lines, \
        f"window supervisor must launch past queued holders: {lines}"
    # exclusion is accounting-only: B still holds llm for admission
    assert llm_holders(c).get("w-B") == "B", llm_holders(c)


def t_supervisor_still_gated_by_nonqueued_holder(tmp):
    # B holds llm but never enqueues: the gate must still hold.
    f, c, r, log, ep_a, ep_b = _window_supervisor_rig(tmp, queue_b=False)
    for _ in range(20):
        r._resources()
        time.sleep(0.05)
    lines = log.read_text().split() if log.exists() else []
    assert "pre" not in lines, \
        f"a non-queued holder must still gate the supervisor: {lines}"


# -- head-of-queue wake-up ------------------------------------------------------

def t_head_waiter_prompted_once(tmp):
    agents = Agents()
    f, c, r, log = rig(tmp, agents=agents)
    agents.statuses["w-B"] = "idle"
    agents.statuses["w-D"] = "idle"
    ep_b = claim(c, "B")
    ep_d = claim(c, "D")
    enqueue(c, "B", ep_b)
    enqueue(c, "D", ep_d)
    out = r._window_head_prompts()
    assert out == ["B"], out
    assert [n for n, _ in agents.prompts] == ["w-B"], agents.prompts
    text = agents.prompts[0][1]
    assert "window open" in text and "gpu0" in text, text
    # once per headship: a second pass does not re-prompt
    assert r._window_head_prompts() == []
    assert len(agents.prompts) == 1


def t_working_head_not_prompted(tmp):
    agents = Agents()
    f, c, r, log = rig(tmp, agents=agents)
    agents.statuses["w-B"] = "working"   # blocked in --wait: resumes itself
    ep_b = claim(c, "B")
    enqueue(c, "B", ep_b)
    assert r._window_head_prompts() == []
    assert agents.prompts == []


def t_lane_busy_head_not_prompted(tmp):
    agents = Agents()
    f, c, r, log = rig(tmp, agents=agents)
    agents.statuses["w-B"] = "idle"
    ep_a = claim(c, "A")
    ep_b = claim(c, "B")
    enqueue(c, "A", ep_a)
    open_window(c, "A", ep_a)
    enqueue(c, "B", ep_b)   # head of queue, but A holds the window
    assert r._window_head_prompts() == []
    assert agents.prompts == []


if __name__ == "__main__":
    for fn in [
        t_drains_clear_exclusion_unit,
        t_supervisor_launches_despite_queued_holder,
        t_supervisor_still_gated_by_nonqueued_holder,
        t_head_waiter_prompted_once,
        t_working_head_not_prompted,
        t_lane_busy_head_not_prompted,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
