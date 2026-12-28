#!/usr/bin/env python3
"""Pause must hold at the dispatch point (issue #217).

Live failure (ninox fleet, v2 @ 50bfd38): `codic pause` committed at seq
2319, a verdict landed at 2320, and the approval dispatch phase started a
fresh approver at 2321 - the dispatch read nothing since before the pause.
Killing that approver then triggered the crashed-worker re-dispatch (2325)
because nothing gated re-launch while paused: the only clean quiesce was
hold -> worker_end -> kill.

Fixes:
- controller.worker_start refuses while admission is not running, re-read
  INSIDE the transaction: a pause committed before the call blocks it the
  same tick (the journal is the clock).
- every dispatch phase re-reads admission at its head (fresh replay):
  review, approve (native and mock), recover, scope, plan, and the merge
  integration run. Pause means "no new reservations, current holders
  finish" - stage-chained launches included. Finalize, settle, sweeps and
  resource recovery are never gated.

Run: python3 tests/test_pause_dispatch_217.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))
sys.path.insert(0, str(REPO / "tests"))

from codic_fleet import cache_gc  # noqa: E402,F401  (import smoke: lib intact)
from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
import test_integration_recovery as R  # noqa: E402  (native rig reuse)

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
REV = {"role": "reviewer", "id": "r1"}
BIN = str(REPO / "bin" / "codic")

FAILURES: list[str] = []


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-217-"))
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


def new_codic(tmp: Path) -> Codic:
    f = Codic(tmp / ".codic")
    f.ensure()
    return f


def review_ready(c: Controller, tid="1"):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 actor=MAINT)
    cl = c.claim(f"cl-{tid}", tid, worker="w1", actor=IMPL)
    c.submit(f"su-{tid}", tid, worker="w1", lease_epoch=cl.result["lease_epoch"],
             commit="cafe0001", evidence="ev1", actor=IMPL)


def mock_runner(f: Codic) -> Runner:
    c = Controller(f)
    return Runner(c, MockBackend(f.sessions_dir), cwd=str(f.root), bin_path=BIN), c


# -- the controller gate: atomic, same-tick ------------------------------------

def t_worker_start_refused_while_paused(tmp):
    c = Controller(new_codic(tmp))
    review_ready(c)
    c.verdict("vd-1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="cafe0001", actor=REV)
    c.fleet_control("pz", admission="paused", actor=MAINT)
    try:
        c.worker_start("ws-1", "appr-1", role="approver", ticket="1",
                       kind="approve", actor=MAINT)
        raise AssertionError("worker_start while paused must be refused")
    except Rejection as e:
        assert "paused" in str(e), str(e)
    c.fleet_control("un", admission="running", actor=MAINT)
    assert c.worker_start("ws-2", "appr-1", role="approver", ticket="1",
                          kind="approve", actor=MAINT).result["session"] == "appr-1"


def t_worker_end_allowed_while_paused(tmp):
    # quiesce order: pause must never block releases
    c = Controller(new_codic(tmp))
    review_ready(c)
    c.worker_start("ws-1", "rev-1", role="reviewer", ticket="1",
                   kind="review", actor=MAINT)
    c.fleet_control("pz", admission="paused", actor=MAINT)
    assert c.worker_end("we-1", "rev-1", actor=MAINT).result["released"]


# -- stage-chained dispatch suppressed ------------------------------------------

def t_verdict_after_pause_dispatches_no_approver(tmp):
    # the exact fleet shape: pause committed, THEN the verdict lands, then
    # the tick's approval dispatch runs - nothing may launch
    f = new_codic(tmp)
    r, c = mock_runner(f)
    review_ready(c)
    c.fleet_control("pz", admission="paused", actor=MAINT)
    c.verdict("vd-1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="cafe0001", actor=REV)
    report = r.tick()
    assert report["approved"] == [], report["approved"]
    assert not any(s.startswith("a-") for s in c.state().reservations), \
        "an approver reserved a slot while paused"
    assert "admission" in report["blocked"], report["blocked"]
    # resume: the stage chain proceeds
    c.fleet_control("un", admission="running", actor=MAINT)
    r.tick()
    assert any(s.startswith("a-") for s in c.state().reservations), \
        "the approver must dispatch after resume"


def t_review_dispatch_suppressed(tmp):
    f = new_codic(tmp)
    r, c = mock_runner(f)
    review_ready(c)
    c.fleet_control("pz", admission="paused", actor=MAINT)
    report = r.tick()
    assert report["reviewed"] == []
    assert not any(s.startswith("r-") for s in c.state().reservations)
    c.fleet_control("un", admission="running", actor=MAINT)
    r.tick()
    assert any(s.startswith("r-") for s in c.state().reservations)


def t_killed_worker_not_redispatched_while_paused(tmp):
    # the operator's loop: kill -> crashed re-dispatch -> kill. While
    # paused the re-dispatch must stop; the slot still gets swept.
    f, c = R.rig(tmp)
    impl = R.conflicting_pair(f.repo, "T24")    # real object: checkout works
    # a reviewer-capable fleet, written AFTER the git helper: rig commits
    # .codic/capacity.toml into the test repo, so conflicting_pair's
    # checkouts restore the committed copy and would drop this section.
    # Strict family separation is on: the reviewer needs a family other
    # than the implementer's "c".
    f.capacity_path.write_text(R.CAP + """
[models.mrev]
family = "mrev"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[roles.reviewer]
models = ["mrev"]
""")
    c.reload_config()
    c.add_ticket("add-T24", "T24", title="tT24", role="implementer",
                 question="Q?", acceptance="true", files=["same.txt"],
                 deps=[], actor=R.MAINT)
    cl = c.claim("cl-T24", "T24", worker="w-T24", actor=R.IMPL)
    c.submit("su-T24", "T24", worker="w-T24",
             lease_epoch=cl.result["lease_epoch"], commit=impl,
             evidence="ev", actor=R.IMPL)       # review_ready
    agents = R.Agents()
    starts = []
    _orig_start = agents.start
    agents.start = lambda *a, **k: (starts.append(a[0]), _orig_start(*a, **k))[1]
    r = R.Runner(c, R.NativeBackend(agents), cwd=str(f.repo),
                 bin_path=str(REPO / "bin" / "codic"))
    r.tick()
    rev = [n for n in agents.started if n.startswith("rev-")]
    assert rev, agents.started
    c.fleet_control("pz", admission="paused", actor=MAINT)
    agents.stop(rev[0])                                   # the kill
    for _ in range(4):
        rep = r.tick()
    assert starts == rev, \
        f"killed reviewer re-dispatched while paused: {starts}"
    assert "admission" in rep["blocked"], rep["blocked"]
    c.fleet_control("un", admission="running", actor=MAINT)
    r.tick()
    assert starts != rev, "re-dispatch must resume"


def t_merge_integration_deferred(tmp):
    # merge_start (bookkeeping) may land, the integration run (new work)
    # waits for resume
    f = new_codic(tmp)
    r, c = mock_runner(f)
    review_ready(c)
    c.verdict("vd-1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="cafe0001", actor=REV)
    c.approve("ap-1", "1", approver="a1", decision="accept", findings=[],
              review_of="cafe0001",
              actor={"role": "approver", "id": "a1"})
    c.fleet_control("pz", admission="paused", actor=MAINT)
    r.tick()
    t = c.state().get("1")
    assert t.status == "merging", t.status
    assert not [i for i in r.intents.read() if i.get("kind") == "merge"], \
        "integration dispatched while paused"
    c.fleet_control("un", admission="running", actor=MAINT)
    for _ in range(6):
        r.tick()
        if c.state().get("1").status == "done":
            break
    assert c.state().get("1").status == "done"


def t_recover_dispatch_deferred(tmp):
    f, c = R.rig(tmp)
    impl = R.conflicting_pair(f.repo, "T24")
    R.add_approved(c, "T24", impl, ["same.txt"])
    c.merge_start("ms-1", "T24", actor=MAINT)
    c.integration_conflict("ic-1", "T24", classification="conflict",
                           reason="merge conflict", conflict_paths=["same.txt"],
                           actor=MAINT)
    agents = R.Agents()
    r = R.Runner(c, R.NativeBackend(agents), cwd=str(f.repo),
                 bin_path=str(REPO / "bin" / "codic"))
    c.fleet_control("pz", admission="paused", actor=MAINT)
    r.tick()
    assert not [n for n in agents.started if n.startswith("int-")], \
        "integrator launched while paused"
    c.fleet_control("un", admission="running", actor=MAINT)
    r.tick()
    assert any(n.startswith("int-") for n in agents.started), \
        "the integrator must dispatch after resume"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_") and callable(fn):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
