#!/usr/bin/env python3
"""Architect qualification as an admission gate (issue #179).

The architect stage was advisory: a recorded plan never gated admission, so
defective contracts reached implementation and burned attempts on scope and
feasibility failures (T46/T60/T63/T64). Now a ticket needs a valid
qualification bound to its CURRENT contract digest (and source revision)
before any claim admits it - unless the project disables the requirement or
a maintainer overrides the block.

Run: python3 tests/test_qualification_179.py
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
from codic.fs import now_utc  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic.planning import qual_requalify, qualification_block  # noqa: E402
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

CAP_OFF = CAP + "\n[qualification]\nrequired = false\n"


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-179-"))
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

    def __init__(self, statuses=None):
        self._statuses = dict(statuses or {})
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


def add(c, tid, files=("src/A.py",), deps=()):
    c.add_ticket(f"add-{tid}", tid, title=f"ticket {tid}", role="implementer",
                 question="Q?", acceptance="true", files=list(files),
                 deps=list(deps), actor=MAINT)


def head(f):
    return git(f.repo, "rev-parse", "HEAD").stdout.strip()


def qualify(c, tid, outcome, **kw):
    return c.ticket_qualify(f"q-{tid}-{outcome}", tid, by="arch-1",
                            outcome=outcome, actor={"role": "architect",
                                                    "id": "arch-1"}, **kw)


# -- admission gate -----------------------------------------------------------

def t_claim_requires_qualification(tmp):
    f, c, r = rig(tmp)
    add(c, "A")
    try:
        c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
        raise AssertionError("claim must refuse an unqualified ticket")
    except Rejection as e:
        assert "not implementation-eligible" in str(e), e
        assert "architect qualification" in str(e), e


def t_qualified_and_self_sufficient_admit(tmp):
    f, c, r = rig(tmp)
    add(c, "A"); add(c, "B", files=["src/B.py"])  # #259: distinct scopes
    qualify(c, "A", "qualified", source_revision=head(f))
    qualify(c, "B", "self_sufficient")
    c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
    c.claim("cl-B", "B", worker="w-B", actor=IMPL, session="s-b")
    assert c.state().get("A").status == "implementing"


def t_blocked_outcome_needs_reason_and_blocks(tmp):
    f, c, r = rig(tmp)
    add(c, "A")
    try:
        qualify(c, "A", "blocked_dependency")
        raise AssertionError("a blocked outcome without a reason must be refused")
    except Rejection as e:
        assert "--reason" in str(e), e
    qualify(c, "A", "blocked_dependency",
            reason="needs ticket D to define the interface first")
    try:
        c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
        raise AssertionError("blocked outcome must not admit")
    except Rejection as e:
        assert "blocked_dependency" in str(e) and "interface" in str(e), e
    # the block is visible in the projection
    q = c.state().get("A").projection()["qualification"]
    assert q["outcome"] == "blocked_dependency", q


def t_amend_invalidates_qualification(tmp):
    f, c, r = rig(tmp)
    add(c, "A")
    qualify(c, "A", "qualified", source_revision=head(f))
    c.amend_ticket("am-A", "A", question="Q? (sharpened)", actor=MAINT)
    assert "stale" in qualification_block(c.state().get("A")), \
        "amendment must invalidate the qualification"
    try:
        c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
        raise AssertionError("stale qualification must not admit")
    except Rejection as e:
        assert "stale" in str(e), e


def t_override_admits_and_amend_voids_it(tmp):
    f, c, r = rig(tmp)
    add(c, "A")
    qualify(c, "A", "contract_correction", reason="acceptance unsatisfiable")
    c.qual_override("ov-A", "A", by="ops", reason="accepted risk; fix in review",
                    actor=MAINT)
    assert qualification_block(c.state().get("A")) == ""
    c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
    c.amend_ticket("am-A", "A", acceptance="true (reworded)", actor=MAINT)
    assert "stale" in qualification_block(c.state().get("A")), \
        "an override is bound to the digest it was granted on"


def t_override_requires_maintainer(tmp):
    f, c, r = rig(tmp)
    add(c, "A")
    try:
        c.qual_override("ov-A", "A", by="w", reason="nope", actor=IMPL)
        raise AssertionError("non-maintainer override must be refused")
    except Rejection as e:
        assert "maintainer" in str(e), e


def t_not_enforced_keeps_advisory(tmp):
    f, c, r = rig(tmp, cap=CAP_OFF)
    add(c, "A")
    c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
    assert c.state().get("A").status == "implementing"


# -- qualify op guards ----------------------------------------------------------

def t_qualify_guards(tmp):
    f, c, r = rig(tmp)
    add(c, "A"); add(c, "B", files=["src/V.py"])
    try:
        qualify(c, "A", "hyperqualified")
        raise AssertionError("unknown outcome must be refused")
    except Rejection as e:
        assert "unknown qualification outcome" in str(e), e
    try:
        qualify(c, "A", "qualified", contract="deadbeef")
        raise AssertionError("stale digest binding must be refused")
    except Rejection as e:
        assert "contract changed" in str(e), e
    # leased ticket: qualification waits for the claim to end
    c.ticket_qualify("q-pre", "A", by="arch-1", outcome="qualified",
                     actor={"role": "architect", "id": "arch-1"})
    c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
    try:
        qualify(c, "A", "qualified")
        raise AssertionError("qualifying claimed work must be refused")
    except Rejection as e:
        assert "qualification applies only to unclaimed" in str(e), e


# -- requalification predicates --------------------------------------------------

def t_requalify_blocked_reservation(tmp):
    f, c, r = rig(tmp)
    add(c, "A", files=["src/A.py"])
    add(c, "B", files=["src/A.py"])
    # #259: only an ACTIVE hold blocks the recheck. B must actually claim
    # for src/A.py to be a reservation; a proposed declaration alone no
    # longer parks A (that was the five-ticket deadlock).
    qualify(c, "B", "self_sufficient")
    c.claim("cl-B", "B", worker="w-B", actor=IMPL, session="s-b")
    qualify(c, "A", "blocked_reservation", reason="src/A.py held by active B")
    st = c.state()
    assert not qual_requalify(st, st.get("A")), \
        "conflict still present: no requalification"
    c.attempt_fail("af-B", "B", worker="w-B",
                   lease_epoch=c.state().get("B").lease_epoch,
                   reason="infra", actor=IMPL)   # requeued: hold released
    st = c.state()
    assert qual_requalify(st, st.get("A")), \
        "conflict gone: the architect must look again"
    c.cancel("cx-B", "B", reason="superseded", actor=MAINT)
    assert qual_requalify(c.state(), c.state().get("A"))


def t_requalify_blocked_dependency(tmp):
    f, c, r = rig(tmp)
    add(c, "D", files=["src/D.py"])
    add(c, "A", deps=["D"])
    qualify(c, "A", "blocked_dependency", reason="D defines the interface")
    st = c.state()
    assert not qual_requalify(st, st.get("A"))
    # dependency resolved (here: removed by amendment of deps is maintainer
    # work; simulate the done path minimally via cancel-free dep completion)
    qualify(c, "D", "self_sufficient")
    c.claim("cl-D", "D", worker="w-D", actor=IMPL, session="s-d")
    sha = head(f)
    c.submit("sb-D", "D", worker="w-D", lease_epoch=1, commit=sha,
             evidence="e", actor=IMPL)
    c.verdict("vd-D", "D", reviewer="rev-1", decision="accept", findings=[],
              review_of=sha, actor={"role": "reviewer", "id": "rev-1"})
    st = c.state()
    assert not qual_requalify(st, st.get("A")), "D is reviewed, not done yet"


# -- source-revision freshness (runner) --------------------------------------------

def t_source_revision_freshness(tmp):
    f, c, r = rig(tmp)
    add(c, "A", files=["src/A.py"])
    rev = head(f)
    qualify(c, "A", "qualified", source_revision=rev)
    assert r._qual_block(c.state().get("A"), c.state()) == ""
    # unrelated commit: qualification stays valid (no churn)
    (f.repo / "docs").mkdir(exist_ok=True)
    (f.repo / "docs" / "x.md").write_text("unrelated\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "docs")
    assert r._qual_block(c.state().get("A"), c.state()) == "", \
        "unrelated source movement must not force requalification"
    # a commit through the ticket's scope: revalidate
    (f.repo / "src").mkdir(exist_ok=True)
    (f.repo / "src" / "A.py").write_text("def a(): ...\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "iface")
    why = r._qual_block(c.state().get("A"), c.state())
    assert "source moved since qualification" in why, why


def t_dispatch_blocks_unqualified(tmp):
    f, c, r = rig(tmp)
    add(c, "A")
    rep = r.tick()
    b = rep["blocked"].get("implement", "")
    assert "architect qualification" in b, rep["blocked"]
    assert c.state().get("A").status == "proposed"
    assert c.state().get("A").attempts == 0, "blocking must not spend an attempt"
    qualify(c, "A", "qualified", source_revision=head(f))
    rep = r.tick()
    assert "implement" not in rep["blocked"], rep["blocked"]


def t_ready_ids_skip_unqualified(tmp):
    from codic.cli import _ready_ids
    f, c, r = rig(tmp)
    add(c, "A")
    assert _ready_ids(c) == [], "claim --next must skip unqualified work"
    qualify(c, "A", "qualified", source_revision=head(f))
    assert _ready_ids(c) == ["A"]


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
