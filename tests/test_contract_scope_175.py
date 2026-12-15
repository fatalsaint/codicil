#!/usr/bin/env python3
"""Contract amend, zombie scope holders, producer-diff divergence (#175).

Regression cases from a live ticket-60 burn of 21 specialist attempts,
every one a mechanism defect rather than worker capability:

1. `ticket amend --file` REPLACED the contract file list, so adding two
   paths silently dropped every prior one - a strictly worse contract
   that then fenced the edit the next rejection demanded.
2. A superseded-but-open ticket (proposed/held or quarantined) kept its
   write reservations and blocked every overlapping claim with a reason
   that named neither the state nor the way out.
3. Post-quarantine+resume null-lease stall: the #173 empty-deadline
   expiry must cover this exact path.
4. A repair ticket whose cited producer commit touched paths outside
   the contract scope burned attempts on write-scope violations while
   performing the correct repair. Dispatch now qualifies the contract
   against the producer diff BEFORE spending an attempt.

Run: python3 tests/test_contract_scope_175.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import planning  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.events import make  # noqa: E402
from codic.fs import now_utc  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}

FAILURES: list[str] = []


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-175-"))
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
        self.launched: list[str] = []

    def available(self):
        return True

    def list_sessions(self):
        return [n for n, s in self._statuses.items() if s != "gone"]

    def live(self, name):
        return self._statuses.get(name) not in (None, "gone")

    def terminate(self, name):
        self._statuses[name] = "gone"

    def launch(self, session, cmd, cwd, env):
        self.launched.append(session)
        self._statuses[session] = "running"


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    r = Runner(c, FakeBackend(), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r


def add(c, tid, files):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=files, deps=[],
                 actor=MAINT)


# -- case 1: amend unions, never silently replaces -------------------------

def t_amend_unions_files(tmp):
    f, c, r = rig(tmp)
    add(c, "A", ["scripts/probe.py", "src/a.py"])
    c.amend_ticket("am-1", "A", files=["dry-run.sh", "pins/payload.sha256"],
                   actor=MAINT)
    files = c.state().get("A").contract["files"]
    assert files == ["scripts/probe.py", "src/a.py", "dry-run.sh",
                     "pins/payload.sha256"], files
    # already-covered patterns are not duplicated
    c.amend_ticket("am-2", "A", files=["src/a.py"], actor=MAINT)
    assert c.state().get("A").contract["files"] == files, "no duplicates"
    # replacement stays explicit
    c.amend_ticket("am-3", "A", files=["only.py"], replace_files=True,
                   actor=MAINT)
    assert c.state().get("A").contract["files"] == ["only.py"]


# -- case 2: zombie scope holders ------------------------------------------

def t_quarantined_holder_is_dormant(tmp):
    f, c, r = rig(tmp)
    add(c, "A", ["scripts/t8/**", "pins/payload.sha256"])
    add(c, "B", ["scripts/t8/tool.py"])
    # A is semantically dead (superseded): fenced like the live case
    c.quarantine("q-A", "A", reason="superseded by consolidation", actor=MAINT)
    st = c.state()
    assert planning.reservation_conflict(st, ["scripts/t8/tool.py"],
                                         exclude="B") is None, \
        "a quarantined ticket must not hold live work hostage (#175)"
    # and B claims and grants freely
    c.claim("cl-B", "B", worker="w-B", actor=IMPL, session="impl-b-a1")
    c.scope_request("sr-B", "B", worker="w-B",
                    lease_epoch=c.state().get("B").lease_epoch,
                    add=["pins/payload.sha256"], actor=IMPL)


def t_held_holder_conflict_names_state(tmp):
    f, c, r = rig(tmp)
    add(c, "A", ["src/a.py"])
    add(c, "B", ["src/a.py"])
    c.hold("h-A", "A", reason="paused", actor=MAINT)
    st = c.state()
    hit = planning.reservation_conflict(st, ["src/a.py"], exclude="B")
    assert hit and hit[0] == "A", hit   # a hold is a pause, not a death
    note = planning.holder_note(st, "A")
    assert "held" in note and "release" in note, note


# -- case 3: post-resume null-lease expires (#173 family) ------------------

def t_post_resume_null_lease_expires(tmp):
    f, c, r = rig(tmp)
    add(c, "A", ["src/a.py"])
    out = c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="impl-a-a1")
    ep = out.result["lease_epoch"]
    c.quarantine("q-A", "A", reason="fence", actor=MAINT)
    c.resume("rs-A", "A", actor=MAINT)
    # the observed post-resume projection: implementing with lease null
    j = Journal(f.events_dir)
    ev = make("ticket.heartbeat", op_id="hb-175", actor=IMPL, ticket="A",
              payload={"worker": "w-A", "lease_epoch": ep, "deadline": ""},
              at=now_utc(), seq=j.next_seq())
    j.append(ev)
    t = c.state().get("A")
    assert t.status == "implementing" and not t.lease_deadline
    rep = reconcile(c, r.backend)
    assert "A" in rep["expired"], rep
    assert c.state().get("A").status == "proposed"


# -- case 4: producer-diff divergence blocks dispatch, not attempts --------

def t_producer_divergence_blocks_dispatch(tmp):
    f, c, r = rig(tmp)
    # the producer commit touches src/hip/mod.rs
    (f.repo / "src" / "hip").mkdir(parents=True)
    (f.repo / "src" / "hip" / "mod.rs").write_text("pub fn go() {}\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t",
        "commit", "-qm", "producer")
    sha = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    add(c, "R", ["src/other.py"])
    # reach "rejected with a producer commit" through the public path:
    # claim -> submit(the producer commit) -> verdict reject
    out = c.claim("cl-R", "R", worker="w-R", actor=IMPL, session="impl-r-a1")
    c.submit("sb-R", "R", worker="w-R", lease_epoch=out.result["lease_epoch"],
             commit=sha, evidence="e", actor=IMPL)
    c.verdict("vd-R", "R", reviewer="rev-1", decision="reject",
              findings=["missing repair"], review_of=sha,
              actor={"role": "reviewer", "id": "t"})
    t = c.state().get("R")
    assert t.status == "proposed" and t.findings, (t.status, t.findings)
    spent = t.attempts  # the setup claim; dispatch must not add to it
    rep = r.tick()
    b = rep["blocked"].get("implement", "")
    assert "diverges from producer commit" in b, rep["blocked"]
    assert "src/hip/mod.rs" in b
    t = c.state().get("R")
    assert t.status == "proposed" and t.attempts == spent, \
        f"divergence must block before spending an attempt: {t.status}/{t.attempts}"
    # the union amend (case 1) closes the gap: dispatch proceeds
    c.amend_ticket("am-R", "R", files=["src/hip/mod.rs"], actor=MAINT)
    rep = r.tick()
    assert "implement" not in rep["blocked"], rep["blocked"]
    assert "R" in rep["scheduled"], rep


if __name__ == "__main__":
    print("[contract-scope-175]")
    check("amend unions files", t_amend_unions_files)
    check("quarantined holder dormant", t_quarantined_holder_is_dormant)
    check("held holder conflict names state", t_held_holder_conflict_names_state)
    check("post-resume null lease expires", t_post_resume_null_lease_expires)
    check("producer divergence blocks dispatch", t_producer_divergence_blocks_dispatch)
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print("  -", x)
        sys.exit(1)
    print("ALL PASSED")
