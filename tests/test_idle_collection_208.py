#!/usr/bin/env python3
"""Idle collection must never vanish (issue #208).

Live failure: impl-t01-a3 went idle at 13:16; by 13:21 the worktree
showed opencode.json and .codic-evidence.md stripped (finalize_implement
ran), yet NO ticket.submit / attempt.fail / worker.end was journalled,
the evidence blob was never stored, the intent was gone, the lifecycle
entry deleted - and the ticket sat implementing on a dead lease for 30+
minutes with a silent runner log. The submit CLI had been refused
(the verdict-dedup "resubmits already-rejected revision" guard: the
agent amended nothing, only out-of-tree evidence) and the refusal text
died in the swallowed subprocess' stderr together with the attempt.

Fix: finalize_implement returns (rc, stderr); the runner retires the
attempt ONLY once a submit/attempt-fail stands in the journal. A
persistent Rejection becomes attempt-fail(infra) carrying the CLI's
text (bounded op af-fin-<tid>-<epoch>), plus worker.end; a journal-busy
error retries next tick; a refused fence keeps the intent (#135 rule).

Run: python3 tests/test_idle_collection_208.py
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
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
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
agent_model = "local/cheap"
[roles.implementer]
models = ["cheap"]
[harness]
idle_grace_secs = 0
correction_grace_secs = 0
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-208-"))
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


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


class Agents:
    def __init__(self):
        self.statuses: dict[str, str] = {}
        self.stopped: list[str] = []

    def start(self, name, kind, cwd, args=None, label=""):
        self.statuses[name] = "working"
        return "%1"

    def status(self, name):
        return self.statuses.get(name, "idle")   # idle: turn settled

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        pass

    def press_enter(self, name):
        pass

    def stop(self, name):
        self.statuses[name] = "gone"
        self.stopped.append(name)

    def list(self):
        return {}


class HerdrBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return self.agents.live(name)

    def terminate(self, name):
        self.agents.stop(name)


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "a.py").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    ag = Agents()
    r = Runner(c, HerdrBackend(ag), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, ag


def add(c, tid="A"):
    c.add_ticket(f"add-{tid}", tid, title="t", role="implementer",
                 question="Q?", acceptance="ok", files=["a.py"], deps=[],
                 actor=MAINT)


def intent_for(r, f, tid, epoch, clone, session="impl-a1-a1", worker="w-a"):
    base = git(f.repo, "rev-parse", "main").stdout.strip()
    r.intents.record(f"launch-{tid}", kind="worker", ticket=tid,
                     session=session, cmd=[], cwd=str(clone),
                     env={"model": "cheap", "worker": worker, "base": base},
                     lease_epoch=epoch)
    r._lc_write(session, {"worked": 1, "idle_since": "2020-01-01T00:00:00Z"})


def events(f):
    return [e.type for e in Journal(f.events_dir).read()]


# -- the vanish itself ------------------------------------------------------------

def t_rejected_submit_becomes_attempt_fail_with_text(tmp):
    # the live failure: the clone HEAD is the already-rejected revision,
    # the submit CLI refuses, and the attempt used to vanish silently
    f, c, r, ag = rig(tmp)
    add(c)
    out = c.claim("cl-A", "A", worker="w-a", actor=IMPL)
    epoch = out.result["lease_epoch"]
    from codic_fleet import worktree
    base = git(f.repo, "rev-parse", "main").stdout.strip()
    clone = worktree.ensure(f.repo, "A", epoch, base)
    git(clone, "config", "user.email", "w@e")
    git(clone, "config", "user.name", "w")
    (clone / "a.py").write_text("work\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "work")
    sha = git(clone, "rev-parse", "HEAD").stdout.strip()
    # submit, get rejected, so the sha becomes a rejected revision
    c.submit("su-1", "A", worker="w-a", lease_epoch=epoch, commit=sha,
             evidence="e1", actor=IMPL)
    c.verdict("vd-1", "A", decision="reject", reviewer="rv", review_of=sha,
              findings=["bad"], actor=IMPL)
    # the repair attempt re-claims and re-enters the SAME worktree state:
    # the agent amended nothing, only out-of-tree evidence
    c.claim("cl-A-2", "A", worker="w-a2", actor=IMPL)
    t = c.state().get("A")
    epoch2 = t.lease_epoch
    intent_for(r, f, "A", epoch2, clone, session="impl-a1-a2", worker="w-a2")
    acts = r._finalize_agents()
    assert "impl-a1-a2" in acts, acts
    evs = events(f)
    assert "attempt.fail" in evs[evs.index("verdict.record") + 1:] \
        if "verdict.record" in evs else "attempt.fail" in evs, evs
    fails = [e for e in Journal(f.events_dir).read()
             if e.type == "attempt.fail"]
    last = str(fails[-1].payload)
    assert "resubmits already-rejected revision" in last, last
    assert "infra" in last.lower(), last
    t = c.state().get("A")
    assert t.status == "proposed", \
        f"ticket stranded on the dead lease: {t.status}"
    assert "impl-a1-a2" not in r.intents.by_session(), "intent retired"


def t_journal_error_keeps_intent_and_retries(tmp):
    # a transient journal-busy refusal must NOT retire the attempt:
    # the intent stands and the next tick retries
    f, c, r, ag = rig(tmp)
    epoch, clone = None, None
    add(c)
    out = c.claim("cl-A", "A", worker="w-a", actor=IMPL)
    epoch = out.result["lease_epoch"]
    from codic_fleet import worktree
    base = git(f.repo, "rev-parse", "main").stdout.strip()
    clone = worktree.ensure(f.repo, "A", epoch, base)
    git(clone, "config", "user.email", "w@e")
    git(clone, "config", "user.name", "w")
    (clone / "a.py").write_text("work\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "work")
    intent_for(r, f, "A", epoch, clone)
    from codic_fleet import agent_worker
    real_fin = agent_worker.finalize_implement

    def flaky(*a, **k):
        return 1, "journal error: database is locked"
    agent_worker.finalize_implement = flaky
    try:
        acts = r._finalize_agents()
    finally:
        agent_worker.finalize_implement = real_fin
    assert acts == [], f"retry must not retire: {acts}"
    assert "impl-a1-a1" in r.intents.by_session(), "intent kept for retry"
    assert c.state().get("A").status == "implementing"
    # next tick, the real finalize runs and lands a transition
    acts = r._finalize_agents()
    assert "impl-a1-a1" in acts, acts
    t = c.state().get("A")
    assert t.status == "review_ready", t.status


def t_refused_fence_keeps_intent(tmp):
    # the #135 rule: when even attempt_fail refuses (held ticket), the
    # intent must survive - it is the only pointer to the worktree
    f, c, r, ag = rig(tmp)
    add(c)
    out = c.claim("cl-A", "A", worker="w-a", actor=IMPL)
    epoch = out.result["lease_epoch"]
    from codic_fleet import worktree
    base = git(f.repo, "rev-parse", "main").stdout.strip()
    clone = worktree.ensure(f.repo, "A", epoch, base)
    git(clone, "config", "user.email", "w@e")
    git(clone, "config", "user.name", "w")
    (clone / "a.py").write_text("work\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "work")
    intent_for(r, f, "A", epoch, clone)
    # quarantine fences the ticket: attempt_fail refuses, and a refused
    # outcome must keep the intent (the #135 rule - it is the only
    # pointer to the worktree)
    c.quarantine("q-A", "A", reason="uncertain ownership", actor=MAINT)
    ok = r._finalize_worker_outcome(
        "impl-a1-a1", {"cwd": str(clone), "lease_epoch": epoch},
        c.state().get("A"), "A", epoch, "w-a",
        (1, "refused: ticket A is held"))
    assert ok is False, "refused fence must keep the attempt"
    assert "impl-a1-a1" in r.intents.by_session()


def t_worker_end_recorded_on_infra_fail(tmp):
    # the slot must not survive the vanished attempt either
    f, c, r, ag = rig(tmp)
    add(c)
    out = c.claim("cl-A", "A", worker="w-a", actor=IMPL)
    epoch = out.result["lease_epoch"]
    from codic_fleet import worktree
    base = git(f.repo, "rev-parse", "main").stdout.strip()
    clone = worktree.ensure(f.repo, "A", epoch, base)
    git(clone, "config", "user.email", "w@e")
    git(clone, "config", "user.name", "w")
    (clone / "a.py").write_text("work\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "work")
    intent_for(r, f, "A", epoch, clone)
    ok = r._finalize_worker_outcome(
        "impl-a1-a1", {"cwd": str(clone), "lease_epoch": epoch},
        c.state().get("A"), "A", epoch, "w-a",
        (1, "refused: A resubmits already-rejected revision deadbeef: "
            "the recorded verdict stands"))
    assert ok is True
    evs = events(f)
    assert "worker.end" in evs, evs
    assert "impl-a1-a1" not in c.state().reservations, \
        "slot must not leak with the vanished attempt"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
