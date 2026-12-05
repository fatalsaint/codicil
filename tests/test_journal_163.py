#!/usr/bin/env python3
"""Journal sequence integrity under external deletion (issue #163).

A state-directory snapshotter that ran `git clean` removed durably
committed event files 1371-1374; the allocator, keyed only on surviving
files, handed those same numbers to different events. A watcher saw two
histories share one sequence. Sequences are now allocated above a
high-water marker: deletion leaves a gap that replay refuses loudly,
never a number reused within a minute.

Run: python3 tests/test_journal_163.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic.journal import Journal, JournalError  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-j163-"))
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


def board(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    return f, Controller(f)


def add(c, tid, op):
    c.add_ticket(op, tid, title=tid, role="implementer", question="Q?",
                 acceptance="true", files=["a.py"], deps=[], actor=MAINT)


# -- allocator behavior ---------------------------------------------------------

def t_fresh_journal_allocates_from_one(tmp):
    f, c = board(tmp)
    add(c, "A", "add-A")
    assert Journal(f.events_dir).next_seq() == 2


def t_deletion_cannot_rewind_the_allocator(tmp):
    f, c = board(tmp)
    add(c, "A", "add-A")
    add(c, "B", "add-B")
    add(c, "C", "add-C")          # seqs 1, 2, 3
    j = Journal(f.events_dir)
    (f.events_dir / "0000000003.json").unlink()   # the external `git clean`
    assert j.next_seq() == 4, "number of a removed event must not come back"
    add(c, "D", "add-D")          # commits at 4, leaving a gap at 3
    assert (f.events_dir / "0000000004.json").exists()
    assert not (f.events_dir / "0000000003.json").exists()


def t_marker_survives_new_reader(tmp):
    f, c = board(tmp)
    add(c, "A", "add-A")
    (f.events_dir / "0000000001.json").unlink()
    # a fresh Controller/Journal pair - no inherited allocator state -
    # still refuses to hand out the deleted number
    c2 = Controller(f)
    add(c2, "B", "add-B")            # allocated at 2, above the marker
    assert (f.events_dir / "0000000002.json").exists()
    assert not (f.events_dir / "0000000001.json").exists()
    try:                             # the gap is then refused loudly
        Controller(f).state()
        raise AssertionError("replay of a gapped journal must refuse")
    except JournalError as e:
        assert "gap" in str(e), e


def t_gap_fails_closed_everywhere(tmp):
    f, c = board(tmp)
    add(c, "A", "add-A")
    add(c, "B", "add-B")
    (f.events_dir / "0000000001.json").unlink()
    try:
        add(c, "C", "add-C")         # next replay reads the gapped history
        raise AssertionError("controller must refuse a gapped journal")
    except JournalError as e:
        assert "gap" in str(e), e


def t_no_aliasing_under_repeat(tmp):
    # the exact incident: delete 1371-1374-equivalents, then commit new
    # events - none of the new events may carry a deleted sequence number
    f, c = board(tmp)
    for n in "ABCDEF":
        add(c, n, f"add-{n}")
    j = Journal(f.events_dir)
    gone = {5, 6}
    for s in sorted(gone, reverse=True):
        (f.events_dir / f"{s:010d}.json").unlink()
    try:                             # writing again fails closed on replay
        add(c, "G", "add-G")
    except JournalError as e:
        assert "gap" in str(e), e
    on_disk = {int(p.stem) for p in f.events_dir.glob("*.json")}
    assert not (on_disk & gone), "a deleted sequence was re-issued"


def t_highwater_ignores_stale_low_marker(tmp):
    f, c = board(tmp)
    add(c, "A", "add-A")
    # a marker older than the files (manual restore of state): files win
    (f.events_dir / Journal._HW).write_text("0\n")
    assert Journal(f.events_dir).next_seq() == 2


def t_op_replay_does_not_advance(tmp):
    f, c = board(tmp)
    add(c, "A", "add-A")
    out = add(c, "A", "add-A")      # same op id: replay, no new event
    assert Journal(f.events_dir).next_seq() == 2
    seqs = sorted(int(p.stem) for p in f.events_dir.glob("*.json"))
    assert seqs == [1], seqs


if __name__ == "__main__":
    for name, fn in [
        ("fresh journal allocates from one", t_fresh_journal_allocates_from_one),
        ("deletion cannot rewind the allocator", t_deletion_cannot_rewind_the_allocator),
        ("marker survives new reader", t_marker_survives_new_reader),
        ("gap fails closed everywhere", t_gap_fails_closed_everywhere),
        ("no aliasing under repeat", t_no_aliasing_under_repeat),
        ("stale low marker ignored", t_highwater_ignores_stale_low_marker),
        ("op replay does not advance", t_op_replay_does_not_advance),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
