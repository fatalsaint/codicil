#!/usr/bin/env python3
"""Window-failure backoff, cap, and failing-phase visibility (issue #178).

Live failure: a validation window whose pre-exec failed immediately was
re-claimed every tick - exclusive GPU acquire, fail, restore, free,
re-claim, ~5 s per cycle, forever (T45 a347->a355 in ~30 s; historical
attempts reached 190+ and 345). The failure cause was durable, but
window_fail returned the ticket to claimable with no backoff and no cap,
and the reason never said WHICH phase failed.

Fix: consecutive window failures back off exponentially (30s doubling,
capped 15 min), the dispatcher honors the backoff and says so, and at 5
consecutive failures the ticket is held and a maintainer decision opens.
Every window_fail now carries the failing phase (pre_exec | workload |
restore | supervisor).

Run: python3 tests/test_window_backoff_178.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import (_clear_window_failures, _fail_phase,  # noqa: E402
                              _note_window_fail, read_window_fails, WF_CAP)
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}

FAILURES: list[str] = []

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
limit = 2
[resources.gpu0]
exclusive = true
recovery_deadline_secs = 30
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-178-"))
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


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    r = Runner(c, FakeBackend(), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r


def add_window(c, tid="W"):
    c.add_ticket(f"add-{tid}", tid, title="device validation",
                 role="implementer", question="does it serve?",
                 acceptance="true", files=[], deps=[], actor=MAINT,
                 kind="validation", resources=["gpu0"], workload="true")


# -- phase classification --------------------------------------------------------

def t_fail_phase_classification(tmp):
    assert _fail_phase({"pre": [{"rc": 1}], "wl": {"rc": 0}}) == "pre_exec"
    assert _fail_phase({"pre": [{"rc": 0}], "wl": {"rc": 7}}) == "workload"
    assert _fail_phase({"wl": {"rc": 0}, "restore": [{"rc": 2}]}) == "restore"
    assert _fail_phase({}) == "unknown"


def t_window_fail_records_phase(tmp):
    f, c, r = rig(tmp)
    add_window(c)
    out = c.claim("cl-W", "W", worker="w-W", actor=IMPL, session="win-w-a1")
    epoch = out.result["lease_epoch"]
    c.window_fail("wf-1", "W", worker="w-W", lease_epoch=epoch,
                  reason="window pre_exec failed; service restored",
                  restored=True, actor=IMPL, phase="pre_exec")
    t = c.state().get("W")
    entry = [x for x in t.findings if isinstance(x, dict)
             and "window_failure" in x][-1]
    assert entry["phase"] == "pre_exec", entry


# -- backoff and cap ---------------------------------------------------------------

def t_backoff_grows_then_caps_with_hold(tmp):
    f, c, r = rig(tmp)
    add_window(c)
    from codic_fleet.runner import _parse
    from codic.fs import now_utc
    prev = None
    for i in range(1, WF_CAP + 1):
        n = _note_window_fail(c, "W", "pre_exec")
        assert n == i
        rec = read_window_fails(c)["W"]
        gap = _parse(rec["not_before"]) - _parse(now_utc())
        if prev is not None:
            assert gap > prev, f"backoff must grow: {prev} -> {gap}"
        prev = gap
    t = c.state().get("W")
    assert t.held, "at the cap the ticket must be held"
    d = c.state().decisions.get("window-fail:W")
    assert d and d["status"] == "open", c.state().decisions
    assert "consecutive window failures" in d["subject"]


def t_dispatch_honors_backoff(tmp):
    f, c, r = rig(tmp)
    add_window(c)
    _note_window_fail(c, "W", "workload")   # count 1 -> 30s backoff
    rep = r.tick()
    b = rep["blocked"].get("implement", "")
    assert "window backoff" in b and "workload" in b, rep["blocked"]
    t = c.state().get("W")
    assert t.status == "proposed" and t.attempts == 0, \
        f"backoff must not spend an attempt: {t.status}/{t.attempts}"


def t_success_clears_the_streak(tmp):
    f, c, r = rig(tmp)
    add_window(c)
    _note_window_fail(c, "W", "pre_exec")
    assert read_window_fails(c).get("W")
    _clear_window_failures(c, "W")
    assert not read_window_fails(c).get("W")
    rep = r.tick()   # no backoff note now: dispatch proceeds
    assert "window backoff" not in rep["blocked"].get("implement", "")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
