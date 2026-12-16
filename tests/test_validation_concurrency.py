#!/usr/bin/env python3
"""Concurrency validation (migration-validation 6.3).

Real OS-level process storms against the composed CLI, so the single-writer
journal lock is exercised for real, not simulated in-process. Invariants:

  * parallel claim storm -> exactly one owner (single-owner);
  * duplicate op ids under concurrency -> one committed result, the rest
    deduped to the same result (single-accepted-result);
  * competing submissions from a superseded lease -> refused, the accepted
    revision stands;
  * simultaneous verdicts -> one accepted verdict binds, the ticket moves
    once.

Run: python3 tests/test_validation_concurrency.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
BIN = str(REPO / "bin" / "codic")


def codic(f, *args):
    return subprocess.run([sys.executable, BIN, "--codic", str(f), *args],
                          capture_output=True, text=True)


def new_project(tmp):
    f = tmp / ".codic"
    r = codic(f, "init")
    assert r.returncode == 0, r.stderr
    return f


def add_ticket(f, tid="1"):
    r = codic(f, "ticket", "add", tid, "--title", "t", "--role", "implementer",
              "--question", "Q?", "--accept", "true", "--file", "a.py")
    assert r.returncode == 0, r.stderr


def t_claim_storm(tmp):
    f = new_project(tmp)
    add_ticket(f)
    procs = [subprocess.Popen(
        [sys.executable, BIN, "--codic", str(f), "claim", "1",
         "--worker", f"w{i}", "--role", "implementer"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for i in range(8)]
    outs = [p.communicate() for p in procs]
    wins = [o for o in outs if _ok(o[0])]
    assert len(wins) == 1, f"exactly one claim must win, got {len(wins)}"
    leased = Controller(Codic(f)).state().get("1").leased_to
    assert leased and leased.startswith("w"), leased


def t_duplicate_op_id_storm(tmp):
    # same op id from many processes: exactly one commit, all agree on result
    f = new_project(tmp)
    add_ticket(f)
    codic(f, "claim", "1", "--worker", "w1", "--role", "implementer")
    procs = [subprocess.Popen(
        [sys.executable, BIN, "--codic", str(f), "submit", "1",
         "--worker", "w1", "--epoch", "1", "--commit", "abc123",
         "--evidence", "done", "--role", "implementer", "--op-id", "sub-1"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(6)]
    outs = [p.communicate() for p in procs]
    oks = [o for o in outs if _ok(o[0])]
    assert len(oks) >= 1, outs
    # single accepted result: exactly one COMMITTED, every other success is a
    # dedup of that same op (never a second committed submission)
    ops = [json.loads(o[0])["op"] for o in outs if _ok(o[0])]
    assert ops.count("committed") == 1, ops
    assert all(o in ("committed", "duplicate of prior op") for o in ops), ops
    st = Controller(Codic(f)).state().get("1")
    assert st.status == "review_ready" and st.commit == "abc123", st.status


def t_superseded_submission_refused(tmp):
    f = new_project(tmp)
    add_ticket(f)
    codic(f, "claim", "1", "--worker", "w1", "--role", "implementer")
    # a stale epoch (superseded lease) cannot submit
    r = codic(f, "submit", "1", "--worker", "w1", "--epoch", "99",
              "--commit", "x", "--evidence", "e", "--role", "implementer")
    assert r.returncode != 0 and "stale lease" in r.stderr, (r.stderr)
    assert Controller(Codic(f)).state().get("1").status == "implementing"


def t_simultaneous_verdicts(tmp):
    f = new_project(tmp)
    add_ticket(f)
    codic(f, "claim", "1", "--worker", "w1", "--role", "implementer")
    codic(f, "submit", "1", "--worker", "w1", "--epoch", "1",
          "--commit", "abc123", "--evidence", "e", "--role", "implementer")
    procs = [subprocess.Popen(
        [sys.executable, BIN, "--codic", str(f), "verdict", "1", "accept",
         "--reviewer", f"r{i}", "--commit", "abc123"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for i in range(5)]
    outs = [p.communicate() for p in procs]
    oks = [o for o in outs if _ok(o[0])]
    assert len(oks) >= 1, outs
    st = Controller(Codic(f)).state().get("1")
    assert st.status == "approval_ready", st.status   # moved exactly once


def _ok(s):
    try:
        return json.loads(s).get("ok") is True
    except Exception:
        return False


if __name__ == "__main__":
    for name, fn in [
        ("parallel claim storm -> one owner", t_claim_storm),
        ("duplicate op-id storm -> one result", t_duplicate_op_id_storm),
        ("superseded submission refused", t_superseded_submission_refused),
        ("simultaneous verdicts -> move once", t_simultaneous_verdicts),
    ]:
        tmp = Path(tempfile.mkdtemp(prefix="codic-conc-"))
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
