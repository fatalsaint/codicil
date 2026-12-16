#!/usr/bin/env python3
"""Silent holds: amendment re-opens attloop pauses; approver starvation and
stale window drains become visible (issue #185).

Live failures (Ninox, journal seq 3595-3601):
1. attloop.blocked() ignored the stored digest, so amending a paused ticket
   could not re-open it - the decision text promised "a new digest re-opens
   attempts" but dispatch stayed paused forever; only `codic attempts clear`
   recovered.
2. An approval_ready ticket with no selectable approver model was appended to
   `held` with no journal trace - ticket 64 starved 25 minutes because a
   stale window drain (drain_by '45', window long finished) made the only
   eligible route's provider unusable.

Fixes: blocked() ignores notes whose digest differs from the ticket's
current contract digest; >1 tick of approver starvation opens an
`approver-capacity:<tid>` decision (resolved when the approver dispatches);
reconciliation lifts automatic window drains whose ticket no longer holds a
lease, reported as `drains_lifted`.

Run: python3 tests/test_silent_holds_185.py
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

from codic_fleet import attloop  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
REV = {"role": "reviewer", "id": "test"}

FAILURES: list[str] = []

CAP_TMPL = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[providers.q]
available = {q_avail}
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
[models.appr]
family = "a"
provider = "q"
cost = "free"
[roles.implementer]
models = ["cheap"]
limit = 2
[roles.reviewer]
models = ["cheap"]
limit = 2
[roles.approver]
models = ["appr"]
limit = 1
[resources.svc]
[resources.gpu0]
exclusive = true
recovery_deadline_secs = 30
drains = ["svc"]
[resources.gpu0.hooks]
pre_exec = ["true"]
restore = ["true"]
health = ["true"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-185-"))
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

    def __init__(self):
        self._live: set[str] = set()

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


def rig(tmp, q_avail="false"):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP_TMPL.format(q_avail=q_avail))
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    r = Runner(c, FakeBackend(), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r


def to_approval(c, tid):
    c.add_ticket(f"add-{tid}", tid, title="t", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 actor=MAINT)
    cl = c.claim(f"c-{tid}", tid, worker="w1", actor=IMPL)
    ep = cl.result["lease_epoch"]
    c.submit(f"s-{tid}", tid, worker="w1", lease_epoch=ep, commit="c1",
             evidence="ev", actor=IMPL)
    c.verdict(f"v-{tid}", tid, reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV)
    assert c.state().get(tid).status == "approval_ready"


# -- 185.1: amendment re-opens the pause ---------------------------------------

def t_blocked_ignores_stale_digest(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    from types import SimpleNamespace
    note = {"count": attloop.LOOP_LIMIT, "digest": "dA",
            "reason": "refused", "at": "now"}
    same = SimpleNamespace(fail_chain=dict(note), contract_digest="dA")
    assert attloop.blocked(same), "same digest must stay paused"
    plain = SimpleNamespace(fail_chain=dict(note), contract_digest="")
    assert attloop.blocked(plain) is not None, "digest-free call unchanged"
    amended = SimpleNamespace(fail_chain=dict(note), contract_digest="dB")
    assert attloop.blocked(amended) is None, \
        "a new contract digest must re-open attempts"


def t_amendment_reopens_dispatch(tmp):
    f, c, r = rig(tmp)
    c.add_ticket("add-A", "A", title="t", role="implementer", question="Q?",
                 acceptance="true", files=["a.py"], deps=[], actor=MAINT)
    from codic import contracts
    from codic.fs import now_utc
    for i in range(attloop.LOOP_LIMIT):
        out = c.claim(f"cl-{i}", "A", worker=f"w-{i}", actor=IMPL)
        c.attempt_fail(f"af-{i}", "A", worker=f"w-{i}",
                       lease_epoch=out.result["lease_epoch"],
                       reason="worker refused", actor=IMPL)
    paused_attempts = c.state().get("A").attempts
    r.tick()
    t = c.state().get("A")
    assert t.status == "proposed" and t.attempts == paused_attempts, \
        "paused ticket must not claim"
    c.amend_ticket("am-1", "A", question="Q amended?", actor=MAINT)
    r.tick()
    t = c.state().get("A")
    assert t.attempts > paused_attempts, \
        "amendment (new digest) must re-open dispatch"


# -- 185.2: approver starvation becomes a decision ------------------------------

def t_approver_starvation_opens_and_resolves(tmp):
    f, c, r = rig(tmp)   # approver provider q unavailable
    to_approval(c, "P")
    rep = r.tick()
    assert "no approver-capable model" in rep["blocked"].get("approve", "")
    assert not [d for d in c.state().decisions if d.startswith("approver-capacity")], \
        "one tick is capacity jitter, not a decision"
    r.tick()
    d = c.state().decisions.get("approver-capacity:P")
    assert d and d["status"] == "open", c.state().decisions
    r.tick()   # #185: blockers.sync must NOT auto-resolve producer-owned
    d = c.state().decisions.get("approver-capacity:P")
    assert d and d["status"] == "open", \
        f"decision must survive ticks while the condition holds: {d}"
    # capacity opens: the approver dispatches and the decision resolves
    f.capacity_path.write_text(CAP_TMPL.format(q_avail="true"))
    c.reload_config()
    launched = r._dispatch_approvals()
    assert launched == ["P"], launched
    d = c.state().decisions.get("approver-capacity:P")
    assert d and d["status"] == "resolved", d


# -- 185.3: stale window drains are swept ----------------------------------------

def t_stale_drain_swept_live_drain_kept(tmp):
    f, c, r = rig(tmp)
    c.add_ticket("add-W", "W", title="window", role="implementer",
                 question="serve?", acceptance="true", files=[], deps=[],
                 actor=MAINT, kind="validation", resources=["gpu0"],
                 workload="sleep 5")   # outlives the test: its result,
    r.tick()                           # when it lands, is fence-refused
    led = c.state().resource_ledger
    assert led["svc"]["drained"], "window must drain svc while active"
    r.tick()
    assert c.state().resource_ledger["svc"]["drained"], \
        "a live window's drain must survive"
    # the window dies without its window_fail landing (fence refused after a
    # restart): the lease releases but the drain flag stays - the gufo case.
    t = c.state().get("W")
    c.attempt_fail("af-1", "W", worker=t.leased_to, lease_epoch=t.lease_epoch,
                   reason="simulated loss", actor=IMPL)
    c.hold("hold-W", "W", reason="keep it out of dispatch for the sweep",
           actor=MAINT)
    assert not c.state().get("W").leased_to
    assert c.state().resource_ledger["svc"]["drained"], "stale for now"
    rep = r.tick()
    assert rep.get("drains_lifted") == ["svc:W"], rep.get("drains_lifted")
    assert not c.state().resource_ledger["svc"]["drained"], \
        "a drain whose window finalized must be lifted"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
