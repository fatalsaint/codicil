#!/usr/bin/env python3
"""Bounded visible escape when the qualification stage cannot produce a
verdict, and outcome consequence semantics (issue #181).

#180 made qualification an admission gate; #181 closes two enforcement
gaps found live: (1) if the architect itself cannot run, the gate must
neither starve the ticket forever nor bypass silently - the runner records
a digest-bound ticket.qual_bypass at the guard cap, and admission proceeds
with the bypass journalled, projected and doctor-listed; (2)
contract_correction / maintainer_decision outcomes open a maintainer
decision instead of silently waiting. Plus: an orphan finalize refused
because the worktree HEAD is the already-rejected commit now says
"agent produced no changes" instead of the opaque rc-1.

Run: python3 tests/test_qual_escape_181.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller, Rejection  # noqa: E402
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
[roles.implementer]
models = ["cheap"]
limit = 2
[roles.architect]
models = ["cheap"]
limit = 1
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-181-"))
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
        self._statuses: dict[str, str] = {}

    def available(self):
        return True

    def list_sessions(self):
        return [n for n, s in self._statuses.items() if s != "gone"]

    def live(self, name):
        return self._statuses.get(name) not in (None, "gone")

    def terminate(self, name):
        self._statuses[name] = "gone"

    def launch(self, session, cmd, cwd, env):
        self._statuses[session] = "running"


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


def add(c, tid, files=("src/A.py",)):
    c.add_ticket(f"add-{tid}", tid, title=f"ticket {tid}", role="implementer",
                 question="Q?", acceptance="true", files=list(files),
                 deps=[], actor=MAINT)


def head(f):
    return git(f.repo, "rev-parse", "HEAD").stdout.strip()


def qualify(c, tid, outcome, **kw):
    return c.ticket_qualify(f"q-{tid}-{outcome}", tid, by="arch-1",
                            outcome=outcome,
                            actor={"role": "architect", "id": "arch-1"}, **kw)


# -- (1) bounded visible bypass -------------------------------------------------

def t_bypass_after_guard_cap(tmp):
    f, c, r = rig(tmp)
    add(c, "A")
    # the stage dies three times on this digest (the #169 launch pattern)
    for _ in range(r.GUARD_CAP):
        r._scope_retry_bump(c.state().get("A"))
    r._scope_tickets()          # sweep runs before the execution gate
    t = c.state().get("A")
    assert t.qual_bypass, "guard-capped ticket must record a visible bypass"
    assert "qualification stage failed" in t.qual_bypass["reason"]
    assert t.qual_bypass["count"] == r.GUARD_CAP
    # admission proceeds - and the bypass is journalled
    c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
    assert c.state().get("A").status == "implementing"
    from codic.journal import Journal
    types = [ev.type for ev in Journal(f.events_dir).read()]
    assert "ticket.qual_bypass" in types, types


def t_bypass_idempotent_per_digest(tmp):
    f, c, r = rig(tmp)
    add(c, "A")
    for _ in range(r.GUARD_CAP):
        r._scope_retry_bump(c.state().get("A"))
    r._scope_tickets()
    r._scope_tickets()          # second sweep must not double-record
    from codic.journal import Journal
    n = sum(1 for ev in Journal(f.events_dir).read()
            if ev.type == "ticket.qual_bypass")
    assert n == 1, f"bypass must be recorded once per digest, got {n}"


def t_bypass_is_digest_bound(tmp):
    f, c, r = rig(tmp)
    add(c, "A")
    for _ in range(r.GUARD_CAP):
        r._scope_retry_bump(c.state().get("A"))
    r._scope_tickets()
    c.amend_ticket("am-A", "A", question="Q? (sharpened)", actor=MAINT)
    try:
        c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
        raise AssertionError("an amendment must re-arm the gate")
    except Rejection as e:
        assert "no architectural qualification" in str(e), e


# -- (2) outcome consequence: decisions ------------------------------------------

def t_correction_outcomes_open_decisions(tmp):
    f, c, r = rig(tmp)
    add(c, "A"); add(c, "B")
    qualify(c, "A", "contract_correction", reason="acceptance unsatisfiable")
    qualify(c, "B", "maintainer_decision", reason="two viable splits")
    da = c.state().decisions.get("qualification:A")
    db = c.state().decisions.get("qualification:B")
    assert da and da["status"] == "open", da
    assert "contract_correction" in da["subject"] and da["tickets"] == ["A"]
    assert db and db["status"] == "open", db
    # re-qualifying does not crash on the already-open decision
    c.add_ticket("add-C", "C", title="c", role="implementer", question="q",
                 acceptance="ok", files=["src/C.py"], deps=[], actor=MAINT)
    qualify(c, "C", "qualified")
    qualify(c, "C", "maintainer_decision", reason="again")  # dedup-safe
    assert c.state().decisions["qualification:C"]["status"] == "open"


def t_admitting_and_blocked_outcomes_open_no_decision(tmp):
    f, c, r = rig(tmp)
    add(c, "A"); add(c, "B"); add(c, "D")
    qualify(c, "A", "qualified")
    qualify(c, "B", "self_sufficient")
    qualify(c, "D", "blocked_reservation", reason="held by A")
    assert c.state().decisions == {}, c.state().decisions


# -- (3) finalize refusal classification ------------------------------------------

def t_finalize_refusal_classification(tmp):
    f, c, r = rig(tmp)
    add(c, "A")
    qualify(c, "A", "self_sufficient")
    sha = head(f)
    c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
    c.submit("sb-A", "A", worker="w-A", lease_epoch=1, commit=sha,
             evidence="e", actor=IMPL)
    c.verdict("vd-A", "A", reviewer="rev-1", decision="reject",
              findings=["needs real work"], review_of=sha,
              actor={"role": "reviewer", "id": "rev-1"})
    t = c.state().get("A")
    assert sha in {x.get("rejected_commit") for x in t.findings if isinstance(x, dict)}
    # worktree HEAD == the rejected commit: the agent produced no changes
    note = r._finalize_refusal_note(t, f.repo, 1)
    assert "agent produced no changes" in note and sha[:12] in note, note
    # new work on top: the generic refusal stands
    (f.repo / "src").mkdir(exist_ok=True)
    (f.repo / "src" / "A.py").write_text("def a(): ...\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "work")
    note = r._finalize_refusal_note(c.state().get("A"), f.repo, 1)
    assert note.startswith("finalize refused (rc 1)"), note


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
