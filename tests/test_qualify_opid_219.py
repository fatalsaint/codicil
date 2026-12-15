#!/usr/bin/env python3
"""Requalification must commit a new record, not replay the old op (issue #219).

The scope qualify template emitted `--op q-{tid}-{d12}` where d12 is the
contract digest. The digest is stable across requalifications of an
unchanged contract, so the op id was too - and `_transact` dedups globally
on op_id. Requalifying after the source moved past the qualified revision
(the #179 freshness path, or a #202 blocker clearing) was a silent no-op:
{"ok": true, "op": "duplicate of prior op", "seq": null}, exit 0. Nothing
was journalled, the qualification stayed pinned at the stale revision, and
the ticket deadlocked until a maintainer hand-modified the op id.

Fix: embed a per-dispatch uuid in the op id. A retry of the SAME emitted
command still dedups (idempotent); every re-dispatch is a fresh record.

Run: python3 tests/test_qualify_opid_219.py
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import contracts  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
ARCH = {"role": "architect", "id": "test"}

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
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-219-"))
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

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return False

    def terminate(self, name):
        pass

    def launch(self, session, cmd, cwd, env):
        pass


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "a.py").write_text("x = 1\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    r = Runner(c, FakeBackend(), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r


def add(c, tid="A"):
    c.add_ticket(f"add-{tid}", tid, title="t", role="implementer",
                 question="Q?", acceptance="ok", files=["a.py"], deps=[],
                 actor=MAINT)


def head(f):
    return git(f.repo, "rev-parse", "HEAD").stdout.strip()


def advance_head(f, path="a.py"):
    (f.repo / path).write_text("x = 2  # interfaces moved\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "merge")


def op_of(cmd):
    m = re.search(r"--op\s+(\S+)", cmd)
    assert m, f"no --op in emitted command: {cmd}"
    return m.group(1)


def qualified_events(c):
    return [e for e in c.journal.read() if e.type == "ticket.qualified"]


# -- the fix ------------------------------------------------------------------

def t_redispatch_emits_a_fresh_op_id(tmp):
    # two dispatches of the same unchanged contract must not share an op id
    f, c, r = rig(tmp)
    add(c, "A")
    t = c.state().get("A")
    d12 = contracts.digest(t.contract)[:12]
    op1 = op_of(r._submission_command("scope", t, name="arch-a", epoch=0))
    op2 = op_of(r._submission_command("scope", t, name="arch-a", epoch=0))
    assert op1 != op2, f"re-dispatch reused the op id: {op1}"
    # the contract digest still rides in the op id for readability
    assert op1.startswith(f"q-A-{d12}-") and op2.startswith(f"q-A-{d12}-"), \
        f"op id lost the contract binding: {op1} {op2}"


def t_requalification_commits_a_new_record(tmp):
    # the live failure: qualified at rev A, source moves, requalify. The
    # second record must commit - not replay the first op as a no-op.
    f, c, r = rig(tmp)
    add(c, "A")
    t = c.state().get("A")
    op1 = op_of(r._submission_command("scope", t, name="arch-a", epoch=0))
    out1 = c.ticket_qualify(op1, "A", by="arch-a", outcome="qualified",
                            actor=ARCH, source_revision=head(f))
    assert not out1.deduped and out1.seq is not None, out1.result
    advance_head(f)                       # a relevant merge landed
    t2 = c.state().get("A")
    op2 = op_of(r._submission_command("scope", t2, name="arch-a", epoch=0))
    assert op2 != op1, "re-dispatch reused the op id - the #219 deadlock"
    out2 = c.ticket_qualify(op2, "A", by="arch-a", outcome="qualified",
                            actor=ARCH, source_revision=head(f))
    assert not out2.deduped and out2.seq is not None, \
        f"requalification deduped instead of committing: {out2.result}"
    assert len(qualified_events(c)) == 2, "both records must be journalled"
    q = c.state().get("A").qualification
    assert q["revision"] == head(f), f"qualification pinned at {q['revision']}"


def t_retry_of_same_command_still_dedups(tmp):
    # the uuid must not break idempotency: re-running the EXACT emitted
    # command (same op id) is still a no-op, not a second record
    f, c, r = rig(tmp)
    add(c, "A")
    t = c.state().get("A")
    op = op_of(r._submission_command("scope", t, name="arch-a", epoch=0))
    out1 = c.ticket_qualify(op, "A", by="arch-a", outcome="qualified",
                            actor=ARCH, source_revision=head(f))
    assert not out1.deduped and out1.seq is not None
    out2 = c.ticket_qualify(op, "A", by="arch-a", outcome="qualified",
                            actor=ARCH, source_revision=head(f))
    assert out2.deduped and out2.seq is None, \
        f"a retry of the same command must stay a no-op: {out2.result}"
    assert len(qualified_events(c)) == 1, "a retry must not add a record"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)