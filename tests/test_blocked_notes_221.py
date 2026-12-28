#!/usr/bin/env python3
"""A phase can only carry one note: a second ticket's stable block masks an
urgent claim rejection in the same phase (issue #221).

`Runner._blocked` is keyed by phase and, before the fix, held a single string
per phase. The implement dispatch loop iterates every ready ticket and records
a rejection for each refused claim, but each `_blocked_note` call OVERWROTE
the phase slot. The last rejected ticket in the tick therefore masked every
earlier one: an urgent ticket rejected first left zero trace in the tick
report and the run log whenever a later ticket in the same phase also failed.

The fix accumulates distinct notes per phase (a list) and renders the report
by joining them, so every blocked ticket is visible while the report values
stay strings for the substring consumers in the test-suite.
"""
from __future__ import annotations

import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}

FAILURES: list[str] = []

# implementer limit 0 -> every implement claim is refused with a capacity
# rejection, which is exactly the path that records a blocked note.
CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
[roles.implementer]
models = ["cheap"]
limit = 0
[roles.reviewer]
models = ["cheap"]
limit = 1
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-221-"))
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
    # No `.agents` attribute: the Runner takes the mock _schedule path
    # (claim + backend.launch), which is what these tests exercise.
    name = "herdr"

    def __init__(self):
        self.launched: list[str] = []

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return False

    def terminate(self, name):
        pass

    def launch(self, session, cmd, cwd, env):
        self.launched.append(session)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp, cap: str = CAP):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(cap)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    r = Runner(c, FakeBackend(), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r


def add_impl(c, tid):
    c.add_ticket(f"add-{tid}", tid, title=f"ticket {tid}", role="implementer",
                 question="Q?", acceptance="true", files=[f"src/{tid}.py"],
                 deps=[], actor=MAINT)


# -- (a) two rejections in one phase both surface ----------------------------

def t_two_same_phase_notes_both_visible(tmp):
    # The #221 shape: ticket A (iterated first) is refused, then ticket B in
    # the same phase is also refused. Pre-fix the phase slot kept only B and
    # A's rejection vanished with zero trace.
    f, c, r = rig(tmp)
    add_impl(c, "A")
    add_impl(c, "B")
    rep = r.tick()
    blocked = rep["blocked"].get("implement", "")
    assert isinstance(blocked, str), \
        f"report value must stay a string for substring consumers, got {type(blocked)}"
    assert "ticket A:" in blocked, \
        f"first rejected ticket was masked by a later one: {rep['blocked']}"
    assert "ticket B:" in blocked, \
        f"second rejected ticket missing: {rep['blocked']}"


def t_run_log_one_line_per_blocked_ticket(tmp):
    # The run log must print one line per blocked ticket, not a single merged
    # line that hides the earlier rejection.
    f, c, r = rig(tmp)
    add_impl(c, "A")
    add_impl(c, "B")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r.run(interval=0.0, max_ticks=1)
    out = buf.getvalue()
    assert "ticket A:" in out, f"first blocked ticket absent from run log:\n{out}"
    assert "ticket B:" in out, f"second blocked ticket absent from run log:\n{out}"
    # one line per note: the two implement notes land on separate lines
    lines = [ln for ln in out.splitlines() if ln.startswith("blocked [implement]")]
    assert len(lines) >= 2, \
        f"expected one log line per blocked ticket, got {len(lines)}:\n{out}"


def t_distinct_tickets_no_double_count(tmp):
    # The same ticket rejected twice in a phase must not duplicate its note.
    f, c, r = rig(tmp)
    add_impl(c, "A")
    r._blocked_note("implement", "A", RuntimeError("x"))
    r._blocked_note("implement", "A", RuntimeError("x"))
    notes = r._blocked.get("implement", [])
    assert len(notes) == 1, f"duplicate note for one ticket: {notes}"


if __name__ == "__main__":
    print("[blocked-notes-221]")
    check("two same-phase notes both visible", t_two_same_phase_notes_both_visible)
    check("run log one line per blocked ticket", t_run_log_one_line_per_blocked_ticket)
    check("distinct tickets no double count", t_distinct_tickets_no_double_count)
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print("  -", x)
        sys.exit(1)
    print("ALL PASSED")