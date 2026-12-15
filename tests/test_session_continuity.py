#!/usr/bin/env python3
"""Phase 4: session notes, checkpoints, and interrupted-session recovery.

Notes and checkpoints are journaled when written, not at session close, so
they survive abnormal termination (knowledge-model §9). Ticket-bound notes
and checkpoints are fenced by lease epoch: a stale epoch is refused. Fleet
verifies a checkpoint's artifacts externally and records the outcome as a
fact; Core stores the fact.

Run: python3 tests/test_session_continuity.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import context as ctx  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-sc-"))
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


def ctl(tmp: Path) -> tuple[Codic, Controller]:
    f = Codic(tmp / ".codic")
    f.ensure()
    return f, Controller(f)


def claim_ticket(c, tid="T1"):
    c.add_ticket(f"add-{tid}", tid, title="t", role="implementer",
                 question="Q?", acceptance="A", files=["a.py"], deps=[],
                 priority=0, actor=MAINT)
    c.claim(f"cl-{tid}", tid, worker="w1", actor=IMPL)
    return c.state().tickets[tid].lease_epoch


def refused(fn, want):
    try:
        fn()
    except Rejection as e:
        assert want in str(e), f"want {want!r} in {str(e)!r}"
        return
    raise AssertionError(f"expected rejection containing {want!r}")


def t_incremental_notes(tmp):
    f, c = ctl(tmp)
    epoch = claim_ticket(c)
    c.note_add("n1", session="s1", text="step 1 done", ticket="T1",
               worker="w1", lease_epoch=epoch, actor=IMPL)
    c.note_add("n2", session="s1", text="step 2 done", ticket="T1",
               worker="w1", lease_epoch=epoch, actor=IMPL)
    notes = [e for e in c.state().knowledge.values()
             if e.kind == "session_note"]
    assert len(notes) == 2
    assert all(n.ticket == "T1" and n.lease_epoch == epoch for n in notes)


def t_fencing(tmp):
    f, c = ctl(tmp)
    epoch = claim_ticket(c)
    refused(lambda: c.note_add("n1", session="s1", text="x", ticket="T1",
                               worker="w1", lease_epoch=epoch + 5,
                               actor=IMPL),
            "stale lease")
    refused(lambda: c.note_add("n2", session="s1", text="x", ticket="T1",
                               actor=IMPL),
            "must carry --worker and --epoch")
    refused(lambda: c.checkpoint_record("k1", session="s1", wip="x",
                                        ticket="T1", worker="ghost",
                                        lease_epoch=epoch, actor=IMPL),
            "leased to")
    refused(lambda: c.note_add("n3", session="s1", text="x", ticket="T9",
                               worker="w1", lease_epoch=1, actor=IMPL),
            "no ticket")


def t_unticketed_notes(tmp):
    f, c = ctl(tmp)
    c.note_add("n1", session="triage-7", text="exploring the failure mode",
               actor=IMPL)
    notes = [e for e in c.state().knowledge.values() if e.kind == "session_note"]
    assert len(notes) == 1 and notes[0].scope == "session:triage-7"
    b = ctx.build_bundle(c.state(), view="caller", session="triage-7",
                         budget=6000)
    assert any(i["kind"] == "session_note" for i in b["items"])


def t_checkpoint_and_verify(tmp):
    f, c = ctl(tmp)
    epoch = claim_ticket(c)
    r = c.checkpoint_record("k1", session="s1", wip="half migrated",
                            sha="abc123", artifacts=["wip-branch:x"],
                            ticket="T1", worker="w1", lease_epoch=epoch,
                            actor=IMPL)
    cid = r.result["checkpoint"]
    c.checkpoint_verify("v1", cid, ok=False, reason="worktree gone",
                        actor={"role": "supervisor", "id": "sup"})
    e = c.state().knowledge[cid]
    assert e.verified["ok"] is False and e.verified["reason"] == "worktree gone"
    refused(lambda: c.checkpoint_verify("v2", "ckpt-nope", ok=True,
                                        actor=MAINT),
            "no checkpoint")


def t_recovery_after_interrupted_session(tmp):
    """The session dies mid-lease with no final note. A fresh controller
    (restart) reconstructs from the last journaled note and checkpoint."""
    f, c = ctl(tmp)
    epoch = claim_ticket(c)
    c.note_add("n1", session="s1", text="baseline measured", ticket="T1",
               worker="w1", lease_epoch=epoch, actor=IMPL)
    c.checkpoint_record("k1", session="s1", wip="halfway: parser done, "
                        "emitter pending", sha="deadbee",
                        ticket="T1", worker="w1", lease_epoch=epoch,
                        actor=IMPL)
    c.note_add("n2", session="s1", text="parser done, emitter pending",
               ticket="T1", worker="w1", lease_epoch=epoch, actor=IMPL)
    # "process dies here": no submit, no final note. Restart:
    c2 = Controller(f)
    b = ctx.build_bundle(c2.state(), view="ticket", ticket="T1", budget=6000)
    texts = "\n".join(i["text"] for i in b["items"])
    assert "parser done, emitter pending" in texts, \
        "latest mid-session note must survive into recovery"
    assert "halfway: parser done, emitter pending" in texts
    mand = "\n".join(i["text"] for i in b["items"]
                     if i["class"].startswith("mandatory"))
    assert "baseline measured" not in mand, \
        "older notes are not mandatory continuation"


def t_note_size_bound(tmp):
    f, c = ctl(tmp)
    refused(lambda: c.note_add("n1", session="s", text="x" * 70000,
                               actor=IMPL),
            "64 KiB")


def main():
    tests = [
        ("notes are incremental and lease-bound", t_incremental_notes),
        ("stale or unbound ticket notes are refused", t_fencing),
        ("unticketed sessions key notes by session id", t_unticketed_notes),
        ("checkpoint verification is a recorded fact", t_checkpoint_and_verify),
        ("interrupted sessions recover without final notes",
         t_recovery_after_interrupted_session),
        ("note size is bounded", t_note_size_bound),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (session continuity)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
