#!/usr/bin/env python3
"""Crash-injection validation (migration-validation 6.4, I10 kill matrix).

Killing any execution component at any point must lose at most that
component's unjournaled in-flight work (core-fleet-interface.md §5). The
journal commits each event as an fsynced file published by an O_EXCL
link/rename, so a crash before the publish leaves only an orphan temp that
replay ignores. This suite proves it two ways:

  * REAL SIGKILL: subprocesses running CLI mutations are killed at random
    points; after every kill the journal replays cleanly and the ticket is
    in a legal state (never a torn or half-applied event);
  * DETERMINISTIC boundaries: post-commit pre-launch, mid-merge-record, and
    the I10 demonstration (agent + Fleet die together with no final note),
    each followed by restart + reconcile + a legal path forward.

Run: python3 tests/test_validation_crash.py
"""
from __future__ import annotations

import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import context as ctx                      # noqa: E402
from codic.controller import Controller, Rejection    # noqa: E402
from codic.journal import Journal, JournalError       # noqa: E402
from codic.paths import Codic                         # noqa: E402
from codic_fleet import install as fleet_install      # noqa: E402
from codic_fleet.backend import MockBackend           # noqa: E402
from codic_fleet.intents import Intents               # noqa: E402
from codic_fleet.reconciler import reconcile          # noqa: E402

FAILURES: list[str] = []
BIN = str(REPO / "bin" / "codic")
MAINT = {"role": "maintainer", "id": "maint"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "rev1"}
APP = {"role": "approver", "id": "app1"}
LEGAL = {"proposed", "implementing", "review_ready", "approval_ready",
         "merge_ready", "merging", "integration_conflict", "done",
         "cancelled"}


def codic(f, *args):
    return subprocess.run([sys.executable, BIN, "--codic", str(f), *args],
                          capture_output=True, text=True)


def new_project(tmp):
    f = tmp / ".codic"
    r = codic(f, "init")
    assert r.returncode == 0, r.stderr
    return f


# -- real SIGKILL at random points during journal mutations -------------------

def t_sigkill_never_tears_the_journal(tmp):
    f = new_project(tmp)
    codic(f, "ticket", "add", "1", "--title", "t", "--role", "implementer",
          "--question", "Q?", "--accept", "true", "--file", "a.py")
    rng = random.Random(20261215)
    killed = 0
    for i in range(40):
        # a mutation with several journal writes to interrupt
        p = subprocess.Popen(
            [sys.executable, BIN, "--codic", str(f),
             "submit", "1", "--worker", "w1", "--epoch", "1",
             "--commit", f"c{i}", "--evidence", "e" * 40,
             "--role", "implementer"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(rng.uniform(0.0, 0.012))
        if p.poll() is None:
            os.kill(p.pid, signal.SIGKILL)
            killed += 1
        p.wait()
        # after EVERY kill: the journal must replay cleanly, no torn record
        try:
            evs = Journal(Codic(f).events_dir).read()
        except JournalError as e:
            raise AssertionError(f"journal unreadable after kill {i}: {e}")
        # orphan temps are allowed; committed events are never partial
        st = Controller(Codic(f)).state()
        assert st.get("1").status in LEGAL, st.get("1").status
        # a submitted commit is always whole: no half-written payload
        for ev in evs:
            if ev.type == "ticket.submit":
                assert ev.payload.get("commit"), ev
    assert killed >= 5, f"expected several real kills, got {killed}"
    # final replay is deterministic and complete
    a = Journal(Codic(f).events_dir).read()
    b = Journal(Codic(f).events_dir).read()
    assert [e.seq for e in a] == list(range(1, len(a) + 1)), "seq gap"
    assert len(a) == len(b)


# -- post journal commit, pre external launch ---------------------------------

def t_crash_after_commit_before_launch(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    c = fleet_install(Controller(f))
    c.add_ticket("a1", "1", title="t", role="implementer", question="Q?",
                 acceptance="A", files=["a.py"], deps=[], actor=MAINT)
    c.claim("cl1", "1", worker="w1-e1", actor=IMPL)
    # Fleet journaled the launch intent and died before the worker started
    Intents(f.intents_dir).record("launch-1", kind="implement", ticket="1",
                                  session="w1-e1", cmd=["true"],
                                  cwd=str(f.root), env={}, lease_epoch=1)
    b = MockBackend(f.sessions_dir)
    rep = reconcile(c, b)
    assert "1" in rep["pending"], rep          # uncertain: never blind-relaunch
    assert rep["expired"] == [], rep
    # restart: a fresh controller reaches the same classification
    c2 = fleet_install(Controller(f))
    rep2 = reconcile(c2, MockBackend(f.sessions_dir))
    assert "1" in rep2["pending"] and rep2["expired"] == [], rep2
    assert c2.state().get("1").status == "implementing"
    assert c2.state().get("1").leased_to == "w1-e1"


# -- mid-merge-record ----------------------------------------------------------

def t_crash_mid_merge_record(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    c = fleet_install(Controller(f))
    c.add_ticket("a1", "1", title="t", role="implementer", question="Q?",
                 acceptance="A", files=["a.py"], deps=[], actor=MAINT)
    c.claim("cl1", "1", worker="w1", actor=IMPL)
    c.submit("sb1", "1", worker="w1", lease_epoch=1, commit="c1",
             evidence="e", actor=IMPL)
    c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV)
    c.approve("ap1", "1", approver="p1", decision="accept", findings=[],
              review_of="c1", actor=APP)
    c.merge_start("ms1", "1", actor=MAINT)
    assert c.state().get("1").status == "merging"
    # crash here: the merge intent is journaled, the merge is not finished
    c2 = Controller(f)
    t = c2.state().get("1")
    assert t.status == "merging", t.status
    # legal path forward without manual repair: complete or fail the merge
    c2.merge_verified("mv1", "1", commit="c1", merge_commit="m1", base="b1",
                      evidence="e", actor=MAINT)
    out = c2.merge_complete("mc1", "1", merge_commit="m1", actor=MAINT)
    assert out.result["status"] == "done"


# -- I10: agent and Fleet die together, no final note --------------------------

def t_i10_simultaneous_death(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    c = fleet_install(Controller(f, lease_ttl_secs=60))
    c.add_ticket("a1", "1", title="t", role="implementer", question="Q?",
                 acceptance="A", files=["a.py"], deps=[], actor=MAINT)
    out = c.claim("cl1", "1", worker="w1-e1", actor=IMPL)
    ep = out.result["lease_epoch"]
    # incremental continuity facts journaled DURING the lease (never a final
    # note: both processes die before submit or a closing note)
    c.note_add("n1", session="w1-e1", text="measured baseline", ticket="1",
               worker="w1-e1", lease_epoch=ep, actor=IMPL)
    c.checkpoint_record("k1", session="w1-e1",
                        wip="parser rewritten, emitter pending", sha="abc123",
                        ticket="1", worker="w1-e1", lease_epoch=ep,
                        actor=IMPL)
    c.note_add("n2", session="w1-e1", text="emitter half written", ticket="1",
               worker="w1-e1", lease_epoch=ep, actor=IMPL)
    # both die. Restart with no live sessions, past the lease deadline.
    c2 = fleet_install(Controller(f, lease_ttl_secs=60))
    b = MockBackend(f.sessions_dir)
    far = "2099-01-01T00:00:00Z"
    rep = reconcile(c2, b, now=far)
    assert "1" in rep["expired"], rep
    assert c2.state().get("1").status == "proposed"
    # the successor's context bundle carries the last checkpoint and notes
    st = c2.state()
    bundle = ctx.build_bundle(st, view="ticket", ticket="1", budget=6000)
    texts = "\n".join(i["text"] for i in bundle["items"])
    assert "emitter half written" in texts, texts
    assert "parser rewritten, emitter pending" in texts
    assert not bundle.get("mandatory_omitted"), bundle.get("mandatory_omitted")
    # a legal claim path forward, no manual repair. The successor's epoch
    # fences out the dead worker: any late write from w1-e1 is refused.
    out2 = c2.claim("cl2", "1", worker="w2-e1", actor=IMPL)
    assert out2.result["lease_epoch"] > ep, (out2.result, ep)
    try:
        c2.note_add("n9", session="w1-e1", text="zombie write", ticket="1",
                    worker="w1-e1", lease_epoch=ep, actor=IMPL)
        raise AssertionError("dead worker must not record into a newer lease")
    except Rejection:
        pass


def _mk(tmp: Path):
    f = Codic(tmp / ".codic")
    f.ensure()
    return f


if __name__ == "__main__":
    for name, fn in [
        ("SIGKILL storm never tears the journal", t_sigkill_never_tears_the_journal),
        ("crash after commit, before launch", t_crash_after_commit_before_launch),
        ("crash mid-merge-record", t_crash_mid_merge_record),
        ("I10: agent+Fleet die together, no final note", t_i10_simultaneous_death),
    ]:
        tmp = Path(tempfile.mkdtemp(prefix="codic-crash-"))
        try:
            fn(tmp)
            print(f"  ok  {name}")
        except AssertionError as e:
            FAILURES.append(f"{name}: {e}")
            print(f"  FAIL {name}: {e}")
        except Exception as e:  # noqa: BLE001
            FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
            print(f"  ERR  {name}: {type(e).__name__}: {e}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
