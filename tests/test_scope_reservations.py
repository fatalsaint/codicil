#!/usr/bin/env python3
"""Dynamic write-scope reservations (issue #138).

Contract files are a planning estimate; ownership is a lease-bound
reservation the active assignment grows deterministically. Scenario A:
no competing ownership grants. B: conflicts name the owner, never preempt,
never consume an attempt. D: protected paths stay protected. E: restart
reconstructs; stale leases cannot move ownership. Submission verifies the
complete delta against the effective scope.

Run: python3 tests/test_scope_reservations.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet import worktree  # noqa: E402
from codic_fleet.agent_worker import finalize_implement  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402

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
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-scope-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  FAIL {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def ctl(tmp, *, policy=""):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    if policy:
        f.policy_path.write_text(policy)
    return f, Controller(f)


def add(c, tid, files, **kw):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=files, deps=[],
                 actor=MAINT, **kw)


def claim(c, tid):
    c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", actor=IMPL)
    return c.state().get(tid).lease_epoch


def reject(fn, needle):
    try:
        fn()
        raise AssertionError(f"expected Rejection containing {needle!r}")
    except Rejection as e:
        assert needle in str(e), f"expected {needle!r} in {e!r}"


def req(c, tid, epoch, *, addp=None, drop=None, worker=None, op=None):
    c.scope_request(op or f"sc-{tid}-{epoch}", tid,
                    worker=worker or f"w-{tid}", lease_epoch=epoch,
                    add=addp, drop=drop, actor=IMPL)


# -- scenario A: quiet grant --------------------------------------------------

def t_grant_keeps_assignment_intact(tmp):
    f, c = ctl(tmp)
    add(c, "A", ["src/a.py"])
    epoch = claim(c, "A")
    before = c.state().get("A")
    d0 = before.contract_digest
    req(c, "A", epoch, addp=["src/executor.rs", "src/kernels/mod.rs"])
    t = c.state().get("A")
    assert t.res_paths == ["src/executor.rs", "src/kernels/mod.rs"], t.res_paths
    assert t.contract_digest == d0, "grant must not move the contract digest"
    assert t.status == "implementing" and t.lease_epoch == epoch
    assert t.attempts == before.attempts and t.repairs == 0
    eff = c.state().get("A").projection()
    assert eff["write_scope"] == ["src/a.py", "src/executor.rs",
                                  "src/kernels/mod.rs"], eff["write_scope"]


# -- scenario B: conflict names the owner, changes nothing --------------------

def t_conflict_names_blocking_ticket(tmp):
    f, c = ctl(tmp)
    add(c, "A", ["src/a.py"])
    add(c, "B", ["src/b.py"])
    add(c, "C", ["src/c.py"])
    epoch = claim(c, "A")
    # #259: B is only PROPOSED - a declared path is not an active
    # reservation, so A's request for it is granted, not refused. What
    # blocks B now is A's ACTIVE hold, and that refusal names the holder
    # at claim time (claim arbitration).
    req(c, "A", epoch, addp=["src/b.py"])
    assert "src/b.py" in c.state().get("A").res_paths
    reject(lambda: c.claim("cl-B", "B", worker="w-B", actor=IMPL),
           "ticket A")
    # the naming refusal still guards ACTIVE ownership on the request
    # path, and a refused request leaves nothing granted.
    c_epoch = claim(c, "C")
    reject(lambda: req(c, "C", c_epoch, addp=["src/a.py"]), "ticket A")
    t = c.state().get("C")
    assert t.status == "implementing" and t.repairs == 0, t.projection()
    assert t.res_paths == [], "refused request must leave nothing granted"


def t_pending_integration_keeps_ownership(tmp):
    f, c = ctl(tmp)
    add(c, "A", ["src/a.py"])
    add(c, "C", ["src/c.py"])
    claim(c, "A")
    c.submit("su-A", "A", worker="w-A",
             lease_epoch=c.state().get("A").lease_epoch,
             commit="c1", evidence="e1", actor=IMPL)
    assert c.state().get("A").status == "review_ready"
    epoch_c = claim(c, "C")
    reject(lambda: req(c, "C", epoch_c, addp=["src/a.py"]), "ticket A")


def t_abandon_releases(tmp):
    f, c = ctl(tmp)
    add(c, "A", ["src/a.py"])
    add(c, "C", ["src/c.py"])
    claim(c, "A")
    epoch_c = claim(c, "C")
    c.cancel("cx-A", "A", reason="abandoned", actor=MAINT)
    req(c, "C", epoch_c, addp=["src/a.py"])     # free now
    assert c.state().get("C").res_paths == ["src/a.py"]


def t_drop_releases_for_others(tmp):
    f, c = ctl(tmp)
    add(c, "A", ["src/a.py"])
    add(c, "C", ["src/c.py"])
    epoch_a = claim(c, "A")
    req(c, "A", epoch_a, addp=["src/shared.rs"])
    epoch_c = claim(c, "C")
    reject(lambda: req(c, "C", epoch_c, addp=["src/shared.rs"], op="sc-C-1"),
           "ticket A")
    req(c, "A", epoch_a, drop=["src/shared.rs"], op="sc-A-2")
    assert c.state().get("A").res_paths == []
    req(c, "C", epoch_c, addp=["src/shared.rs"], op="sc-C-2")   # free now


# -- scenario D: protected paths ----------------------------------------------

def t_protected_denied(tmp):
    f, c = ctl(tmp, policy='[scope]\nprotected = ["policy.toml", ".codic/**",'
                           ' "requirements/*"]\n')
    add(c, "A", ["src/a.py"])
    epoch = claim(c, "A")
    reject(lambda: req(c, "A", epoch, addp=["policy.toml"]), "protected")
    reject(lambda: req(c, "A", epoch, addp=[".codic/state/x"], op="sc-A-2"),
           "protected")
    reject(lambda: req(c, "A", epoch, addp=["requirements/SPEC.md"], op="sc-A-3"),
           "protected")
    assert c.state().get("A").res_paths == []


# -- leases and restarts -------------------------------------------------------

def t_stale_and_fenced_cannot_move_ownership(tmp):
    f, c = ctl(tmp)
    add(c, "A", ["src/a.py"])
    epoch = claim(c, "A")
    reject(lambda: req(c, "A", epoch + 5, addp=["src/x.rs"]), "stale lease")
    reject(lambda: req(c, "A", epoch, addp=["src/x.rs"], worker="w-mallory"),
           "leased to")
    c.quarantine("qn-A", "A", reason="uncertain ownership", actor=MAINT)
    # quarantine clears the worker lease: ownership is untouchable either way
    reject(lambda: req(c, "A", epoch, addp=["src/x.rs"], op="sc-A-9"),
           "leased to")


def t_restart_reconstructs_ownership(tmp):
    f, c = ctl(tmp)
    add(c, "A", ["src/a.py"])
    add(c, "C", ["src/c.py"])
    epoch = claim(c, "A")
    req(c, "A", epoch, addp=["src/shared.rs"])
    c2 = Controller(f)
    assert c2.state().get("A").res_paths == ["src/shared.rs"]
    epoch_c = c2.state().get("C").lease_epoch or claim(c2, "C")
    reject(lambda: req(c2, "C", epoch_c, addp=["src/shared.rs"]), "ticket A")


# -- matching semantics ---------------------------------------------------------

def t_glob_and_root_matching(tmp):
    f, c = ctl(tmp)
    add(c, "A", ["src/a.py"])
    add(c, "C", ["src/c.py"])
    epoch = claim(c, "A")
    req(c, "A", epoch, addp=["src/engine/*"])
    epoch_c = claim(c, "C")
    # a concrete deep path under a granted directory glob conflicts
    reject(lambda: req(c, "C", epoch_c, addp=["src/engine/core/net.rs"]),
           "ticket A")
    # and the reverse direction: a broad request into a concrete hold
    reject(lambda: req(c, "C", epoch_c, addp=["src/a.py"], op="sc-C-x"),
           "ticket A")


def t_sanity_guards(tmp):
    f, c = ctl(tmp)
    add(c, "A", ["src/a.py"])
    epoch = claim(c, "A")
    reject(lambda: req(c, "A", epoch, addp=["../evil"]), "escapes")
    reject(lambda: req(c, "A", epoch, addp=["src/a.py"], op="sc-A-2"),
           "already within")
    reject(lambda: req(c, "A", epoch, drop=["src/a.py"], op="sc-A-3"),
           "never dropped")
    reject(lambda: req(c, "A", epoch, op="sc-A-4"), "at least one path")


# -- enforcement: submit verifies the effective scope ---------------------------

def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def git_rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    return f, Controller(f)


def clone_with(tmp, f, c, tid, paths):
    add(c, tid, ["src/" + tid + ".py"])
    epoch = claim(c, tid)
    clone = worktree.path_for(f.repo, tid, epoch)
    clone.parent.mkdir(parents=True, exist_ok=True)
    git(f.repo, "clone", "-q", str(f.repo), str(clone))
    git(clone, "checkout", "-q", "-B", worktree.branch_for(tid, epoch))
    for p in paths:
        (clone / p).parent.mkdir(parents=True, exist_ok=True)
        (clone / p).write_text("fn go() {}\n")
    git(clone, "add", "-A")
    git(clone, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "w")
    (clone / ".codic-evidence.md").write_text("tested\n")
    return epoch, clone


def t_granted_path_passes_submission(tmp):
    f, c = git_rig(tmp)
    epoch, clone = clone_with(tmp, f, c, "A", ["src/A.py", "src/executor.rs"])
    req(c, "A", epoch, addp=["src/executor.rs"])
    rc, err = finalize_implement(f.root, f.repo, str(REPO / "bin" / "codic"),
                                 "A", epoch, "w-A", "cheap", str(clone))
    assert rc == 0, err
    t = c.state().get("A")
    assert t.status == "review_ready", (t.status, t.projection())


def t_ungoverned_path_still_fails(tmp):
    f, c = git_rig(tmp)
    epoch, clone = clone_with(tmp, f, c, "A", ["src/A.py", "src/executor.rs"])
    rc, err = finalize_implement(f.root, f.repo, str(REPO / "bin" / "codic"),
                                 "A", epoch, "w-A", "cheap", str(clone))
    assert rc == 0, err      # attempt-fail lands fine; the verdict is the state
    t = c.state().get("A")
    assert t.status == "proposed", t.status
    from codic.journal import Journal
    evs = Journal(f.events_dir).read()
    assert any(e.type == "attempt.fail"
               and "write-scope violation" in str(e.payload) for e in evs), \
        [e.type for e in evs]


if __name__ == "__main__":
    for name, fn in [
        ("grant keeps assignment intact", t_grant_keeps_assignment_intact),
        ("conflict names blocking ticket", t_conflict_names_blocking_ticket),
        ("pending integration keeps ownership", t_pending_integration_keeps_ownership),
        ("abandon releases", t_abandon_releases),
        ("drop releases for others", t_drop_releases_for_others),
        ("protected denied", t_protected_denied),
        ("stale and fenced cannot move ownership", t_stale_and_fenced_cannot_move_ownership),
        ("restart reconstructs ownership", t_restart_reconstructs_ownership),
        ("glob and root matching", t_glob_and_root_matching),
        ("sanity guards", t_sanity_guards),
        ("granted path passes submission", t_granted_path_passes_submission),
        ("ungoverned path still fails", t_ungoverned_path_still_fails),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
