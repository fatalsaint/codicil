#!/usr/bin/env python3
"""Phase 4: historical journal replay compatibility.

A journal written entirely by the pinned v2-final CLI (tests/fixtures/
v2_journal, generated from tag v2-final) must replay under Phase 4 code to
a byte-identical board, and the state must still accept new additive
knowledge events without disturbing the pre-existing projections.

Run: python3 tests/test_journal_compat_v2.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import projections  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
FIX = REPO / "tests" / "fixtures" / "v2_journal"


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-jc4-"))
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


def load_fixture(tmp: Path) -> Codic:
    f = Codic(tmp / ".codic")
    f.ensure()
    for src in sorted((FIX / "events").glob("*")):
        shutil.copy(src, f.events_dir / src.name)
    return f


def t_replay_board_identical(tmp):
    f = load_fixture(tmp)
    c = Controller(f)
    state = c.state()
    assert state.seq == 27 or state.seq > 0
    projections.render(f, state, capacity=c.capacity)
    expected = (FIX / "expected_board.md").read_text()
    got = f.board_path.read_text()
    assert got == expected, "board must be byte-identical to the v2 render"


def t_knowledge_empty_on_old_journal(tmp):
    f = load_fixture(tmp)
    c = Controller(f)
    assert c.state().knowledge == {}, "old journals carry no knowledge state"


def t_additive_on_old_journal(tmp):
    f = load_fixture(tmp)
    c = Controller(f)
    entry = {"id": "k1", "kind": "constraint", "title": "new rule",
             "body": "added after the fact", "scope": "project"}
    c.knowledge_add("k-add-1", entry, actor=MAINT)
    # the pre-existing board is untouched apart from the seq line the new
    # event legitimately advances
    def strip_seq(text):
        out = []
        for ln in text.splitlines():
            if "seq:" in ln:
                ln = ln.split("seq:")[0] + "seq: <n>"
            out.append(ln)
        return out
    expected = (FIX / "expected_board.md").read_text()
    assert strip_seq(f.board_path.read_text()) == strip_seq(expected)
    # and the journal still replays cleanly with the new event type present
    c2 = Controller(f)
    assert c2.state().knowledge["k1"].kind == "constraint"
    assert c2.state().seq > 27


def main():
    tests = [
        ("v2 journal replays to a byte-identical board", t_replay_board_identical),
        ("old journals fold to empty knowledge state", t_knowledge_empty_on_old_journal),
        ("new knowledge events append to old journals cleanly",
         t_additive_on_old_journal),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (journal compat v2)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
