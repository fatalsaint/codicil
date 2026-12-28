#!/usr/bin/env python3
"""Bounded consecutive non-substantive attempt failures (issue #158).

A non-substantive attempt failure returns the ticket to `proposed` with an
unchanged contract, so the next tick relaunches the same prompt against the
same broken situation. Two deployment loops burned prepaid quota that way.
Now consecutive non-substantive failures chain per contract digest: at the
bound the runner stops claiming and a high decision names the repeated
reason. A new contract digest re-opens attempts; a successful submit breaks
the chain; `codic attempts clear` re-enables an unchanged contract.

Run: python3 tests/test_attempt_loop.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import blockers, contracts  # noqa: E402
from codic_fleet import attloop  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
CONT = {"role": "controller", "id": "test"}


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-al-"))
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


class NoBackend:
    name = "none"

    def available(self):
        return False


def rig(tmp):
    from codic_fleet.backend import MockBackend
    (tmp / "repo").mkdir()
    f = Codic(tmp / ".codic")
    f.ensure()
    c = Controller(f)
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(tmp / "repo"),
               bin_path=str(REPO / "bin" / "codic"))
    c.add_ticket("add-A", "A", title="t", role="implementer", question="Q?",
                 acceptance="true", files=["a.py"], deps=[], actor=MAINT)
    return f, c, r


def fail(c, *, n, substantive=False, reason="refused: acceptance demands "
         "git evidence the prompt forbids"):
    """One claim -> non-substantive attempt-fail cycle (the real loop shape)."""
    out = c.claim(f"cl-{n}", "A", worker=f"w-{n}", actor=IMPL)
    epoch = out.result["lease_epoch"]
    c.attempt_fail(f"af-{n}", "A", worker=f"w-{n}", lease_epoch=epoch,
                   reason=reason, actor=IMPL, substantive=substantive)


# -- ledger mechanics ----------------------------------------------------------

def t_chain_counts_blocked(tmp):
    f, c, r = rig(tmp)
    d = contracts.digest(c.state().get("A").contract)
    for i in range(3):
        fail(c, n=i)
    note = c.state().get("A").fail_chain
    assert note["count"] == 3 and note["digest"] == d, note
    assert attloop.blocked(c.state().get("A")), "must block at the bound"
    assert note["reason"].startswith("refused:")


def t_two_does_not_block(tmp):
    f, c, r = rig(tmp)
    fail(c, n=0)
    fail(c, n=1)
    assert attloop.blocked(c.state().get("A")) is None


def t_substantive_chains_too(tmp):
    # #169: "agent produced no changes" is recorded substantive by finalize,
    # so excluding substantive failures from the chain let a broken launch
    # path fail the same empty attempt forever (escalation caps after one
    # hop and stops bounding anything). Every attempt failure chains; only a
    # productive submission (or a digest change) resets it.
    f, c, r = rig(tmp)
    for i in range(3):
        fail(c, n=i, substantive=True, reason="agent produced no changes")
    note = c.state().get("A").fail_chain
    assert note["count"] == 3, note
    assert attloop.blocked(c.state().get("A")), \
        "empty-work failures must bound the loop as well"


def t_amend_resets_chain(tmp):
    f, c, r = rig(tmp)
    fail(c, n=0)
    fail(c, n=1)
    c.amend_ticket("am-A", "A", question="Q2?", actor=MAINT)
    fail(c, n=2)
    note = c.state().get("A").fail_chain
    assert note["count"] == 1, note       # new digest, chain restarts
    assert note["digest"] == contracts.digest(
        c.state().get("A").contract)


def t_submit_breaks_chain(tmp):
    f, c, r = rig(tmp)
    fail(c, n=0)
    fail(c, n=1)
    out = c.claim("cl-ok", "A", worker="w-ok", actor=IMPL)
    c.submit("sb-1", "A", worker="w-ok",
             lease_epoch=out.result["lease_epoch"], commit="c1",
             evidence="done", actor=IMPL)
    assert c.state().get("A").fail_chain == {}, c.state().get("A").fail_chain


def t_dedup_retry_not_counted(tmp):
    f, c, r = rig(tmp)
    out = c.claim("cl-1", "A", worker="w-1", actor=IMPL)
    epoch = out.result["lease_epoch"]
    c.attempt_fail("af-1", "A", worker="w-1", lease_epoch=epoch,
                   reason="r", actor=IMPL)
    c.attempt_fail("af-1", "A", worker="w-1", lease_epoch=epoch,
                   reason="r", actor=IMPL)          # same op id: deduped
    assert c.state().get("A").fail_chain["count"] == 1


# -- operator surfaces ----------------------------------------------------------

def t_decision_names_the_reason(tmp):
    f, c, r = rig(tmp)
    for i in range(3):
        fail(c, n=i)
    ds = blockers.compute(c.state(), capacity=c.capacity, policy=c.policy,
                          laws_list=[], objectives_declared={})
    al = [d for d in ds if d["kind"] == "attempt_loop"]
    assert al and al[0]["tickets"] == ["A"], ds
    assert al[0]["severity"] == "high"
    assert "3 consecutive attempt failures" in al[0]["reason"], al[0]
    assert "forbids" in al[0]["reason"]           # the repeated reason
    assert al[0]["evidence"]["contract_digest"] == contracts.digest(
        c.state().get("A").contract)
    # no decision below the bound
    f2, c2, _ = rig(Path(tempfile.mkdtemp(prefix="codic-al2-")))
    fail(c2, n=0)
    ds2 = blockers.compute(c2.state(), capacity=c2.capacity,
                           policy=c2.policy, laws_list=[],
                           objectives_declared={})
    assert not [d for d in ds2 if d["kind"] == "attempt_loop"]


def t_dispatch_pauses_then_clear_resumes(tmp):
    f, c, r = rig(tmp)
    for i in range(3):
        fail(c, n=i)
    before = len([e for e in Journal(f.events_dir).read()
                  if e.type == "ticket.claim"])
    launched = r._schedule()
    assert launched == [], launched
    after = [e for e in Journal(f.events_dir).read()
             if e.type == "ticket.claim"]
    assert len(after) == before, "blocked ticket was claimed"
    out = c.attempts_clear("ac-1", "A", actor=MAINT)
    assert not out.deduped
    launched = r._schedule()
    assert launched == ["A"], launched
    again = c.attempts_clear("ac-1", "A", actor=MAINT)   # same op: deduped
    assert again.deduped


if __name__ == "__main__":
    for name, fn in [
        ("chain counts and blocks", t_chain_counts_blocked),
        ("two does not block", t_two_does_not_block),
        ("substantive chains too", t_substantive_chains_too),
        ("amend resets chain", t_amend_resets_chain),
        ("submit breaks chain", t_submit_breaks_chain),
        ("dedup retry not counted", t_dedup_retry_not_counted),
        ("decision names the reason", t_decision_names_the_reason),
        ("dispatch pauses then clear resumes",
         t_dispatch_pauses_then_clear_resumes),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
