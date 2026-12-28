#!/usr/bin/env python3
"""A window runs exactly once; a reviewer judges the result (design change).

Old lifecycle: window_fail returned the ticket to `proposed`, so the
dispatcher re-claimed it and re-ran the same scripts - the loop assumed
the scripts would eventually pass and treated every failure as an
infrastructure loss. Live fleets burned exclusive devices this way
(T45: 346+ attempts) until #178 bounded the churn.

New lifecycle: the window's captured output - pass OR fail - is the
submission. window_fail now lands `review_ready` with the full WINDOW
RESULT evidence; an independent reviewer (then approver) decides what
the outcome means: accept (the observed result answers the acceptance
question, even if the script "failed"), or reject with findings - the
ticket re-queues with those findings and the window runs again only
after the repair, exactly once. The exit code is data, not a verdict.

Run: python3 tests/test_window_judged_once.py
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
from codic_fleet.reconciler import (_clear_window_failures, _note_window_fail,  # noqa: E402
                              read_window_fails, WF_CAP)
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
REV = {"role": "reviewer", "id": "test"}
APP = {"role": "approver", "id": "test"}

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
[roles.reviewer]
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-wo-"))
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


def fail_once(c, tid="W", evidence="WINDOW RESULT\nworkload rc=1\nstderr: boom"):
    out = c.claim(f"cl-{tid}", tid, worker="w-W", actor=IMPL,
                  session="win-w-a1")
    epoch = out.result["lease_epoch"]
    c.window_fail(f"wf-{tid}", tid, worker="w-W", lease_epoch=epoch,
                  reason="window workload failed; service restored",
                  restored=True, actor=IMPL, phase="workload",
                  evidence=evidence, commit="c1")


# -- the failure lands in review, not in the retry loop ------------------------

def t_failure_lands_review_with_evidence(tmp):
    f, c, r = rig(tmp)
    add_window(c)
    fail_once(c)
    t = c.state().get("W")
    assert t.status == "review_ready", \
        f"a failed window is a RESULT for review, not a re-run: {t.status}"
    assert t.commit == "c1" and t.evidence, t.projection()
    stored = (f.evidence_dir / t.evidence).read_text()
    assert "workload rc=1" in stored and "boom" in stored, stored
    # and it is NOT claimable: no blind re-run can happen
    rep = r.tick()
    assert c.state().get("W").attempts == 1, "no second attempt without a verdict"


def t_reviewer_reject_requeues_with_findings(tmp):
    f, c, r = rig(tmp)
    add_window(c)
    fail_once(c)
    c.verdict("v-1", "W", reviewer="r1", decision="reject",
              findings=["pointer file missing; prepare it before re-running"],
              review_of="c1", actor=REV)
    t = c.state().get("W")
    assert t.status == "proposed", t.status
    assert any("pointer file missing" in str(x) for x in t.findings), t.findings
    # the re-queued ticket may run the window again - once - and the
    # reviewer's findings travel with the contract state
    assert c.state().get("W").id == "W"


def t_reviewer_accept_closes_the_window(tmp):
    f, c, r = rig(tmp)
    add_window(c)
    fail_once(c, evidence="WINDOW RESULT\nworkload rc=1 (expected refusal: "
                         "model refuses unsafe prompt)")
    c.verdict("v-1", "W", reviewer="r1", decision="accept",
              findings=["rc=1 is the expected outcome: acceptance asked "
                        "whether the model refuses"],
              review_of="c1", actor=REV)
    assert c.state().get("W").status == "approval_ready"


# -- the judge role is in the prompts -------------------------------------------

def t_prompts_frame_the_judge_role(tmp):
    from codic_fleet.agent_worker import _build_review_prompt, _build_approve_prompt
    v = {"title": "x", "question": "Q?", "acceptance": "A", "kind": "validation"}
    p = _build_review_prompt("T", v, "c1", "", "", evidence="WINDOW RESULT")
    assert "EXACTLY ONCE" in p and "data, not a verdict" in p
    assert "Supervised device window" in p
    a = _build_approve_prompt("T", v, "c1", "", "", evidence="WINDOW RESULT")
    assert "judge the outcome, not the rc" in a
    code = {"title": "x", "question": "Q?", "acceptance": "A", "kind": "implement"}
    assert "Supervised device window" not in _build_review_prompt(
        "T", code, "c1", "diff", "")


# -- streak bookkeeping follows the verdicts -------------------------------------

def t_terminal_ticket_streak_and_decision_cleared(tmp):
    f, c, r = rig(tmp)
    add_window(c)
    for _ in range(WF_CAP):
        _note_window_fail(c, "W", "workload")
    assert read_window_fails(c).get("W")
    assert c.state().decisions["window-fail:W"]["status"] == "open"
    c.cancel("cx-1", "W", reason="verdict closed the window", actor=MAINT)
    rep = r.tick()
    assert rep.get("streaks_cleared") == ["W"], rep.get("streaks_cleared")
    assert not read_window_fails(c).get("W")
    assert c.state().decisions["window-fail:W"]["status"] == "resolved"


def t_live_ticket_streak_survives(tmp):
    f, c, r = rig(tmp)
    add_window(c)
    _note_window_fail(c, "W", "workload")
    r.tick()
    assert read_window_fails(c).get("W"), "a live ticket's streak is kept"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
