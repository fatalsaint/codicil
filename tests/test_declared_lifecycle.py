#!/usr/bin/env python3
"""Phase 5: Amendment B contract and scope semantics.

Overlapping write scopes are coordination metadata in declared mode, not
refusals or dependencies. Write-scope enforcement is project-declared: v2-compat
enforces, declared does not, and explicitly protected globs are boundaries in
every mode. Cross-file engineering changes need no administrative ceremony in
declared mode.

Run: python3 tests/test_declared_lifecycle.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import policy as policy_mod  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "maint"}
IMPL = {"role": "implementer", "id": "w1"}
DECLARED = '[preconditions]\nmode = "declared"\n'


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-dl-"))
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


def ctl(tmp: Path, extra: str = "") -> tuple[Codic, Controller]:
    f = Codic(tmp / ".codic")
    f.ensure()
    if extra:
        base = f.policy_path.read_text() if f.policy_path.exists() else ""
        f.policy_path.write_text(base + extra)
    return f, Controller(f)


def add(c, tid, files):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="A", files=files, deps=[],
                 priority=0, actor=MAINT)


def t_overlap_is_coordination(tmp):
    f, c = ctl(tmp, DECLARED)
    add(c, "T1", ["shared.py", "t1.py"])
    add(c, "T2", ["shared.py", "t2.py"])
    r1 = c.claim("c1", "T1", worker="w1", actor=IMPL)
    assert r1.result["lease_epoch"] == 1
    r2 = c.claim("c2", "T2", worker="w2", actor=IMPL)
    # both claims succeed; the overlap is reported as coordination metadata
    assert "coordination" in r2.result, \
        f"overlap must surface as coordination, got {r2.result}"
    assert "shared.py" in r2.result["coordination"]


def t_overlap_still_refused_in_v2compat(tmp):
    f, c = ctl(tmp)   # default v2-compat
    add(c, "T1", ["shared.py"])
    add(c, "T2", ["shared.py"])
    c.claim("c1", "T1", worker="w1", actor=IMPL)
    try:
        c.claim("c2", "T2", worker="w2", actor=IMPL)
        raise AssertionError("v2-compat must keep the V2 overlap refusal")
    except Rejection as e:
        assert "overlaps" in str(e)


def t_scope_enforce_follows_mode(tmp):
    f, c = ctl(tmp)
    assert c.policy.scope_enforced is True, "v2-compat enforces by default"
    f2, c2 = ctl(tmp / "d", DECLARED)
    assert c2.policy.scope_enforced is False, "declared mode imposes nothing"
    f3, c3 = ctl(tmp / "e", DECLARED + "[scope]\nenforce = true\n")
    assert c3.policy.scope_enforced is True, "explicit enforce wins over mode"


def t_scope_policy_validation(tmp):
    f, c = ctl(tmp)
    f.policy_path.write_text("[scope]\nenforce = \"yes please\"\n")
    try:
        policy_mod.Policy.load(f.policy_path)
        raise AssertionError("non-boolean enforce accepted")
    except policy_mod.PolicyError as e:
        assert "boolean" in str(e)
    f.policy_path.write_text("[scope]\nprotected = [\"core/*.rs\"]\n")
    p = policy_mod.Policy.load(f.policy_path)
    assert p.scope_protected == ["core/*.rs"]


def t_scope_violation_respects_policy(tmp):
    # real git repo; a commit touching files outside the declared list is a
    # violation in v2-compat, nothing in declared mode, and a violation again
    # when the path is explicitly protected
    from codic_fleet.backend import MockBackend
    from codic_fleet.merge import GitMergeBackend
    from codic_fleet.runner import Runner

    def git(repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, text=True)

    def rig(tmp2, extra):
        f = Codic(tmp2 / ".codic")
        f.ensure()
        if extra:
            base = f.policy_path.read_text() if f.policy_path.exists() else ""
            f.policy_path.write_text(base + extra)
        f.repo.mkdir(parents=True, exist_ok=True)
        (f.repo / "a.py").write_text("a\n")
        git(f.repo, "init", "-q")
        git(f.repo, "branch", "-M", "main")
        git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
        git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t",
            "commit", "-qm", "base")
        # side commit touching only b.py (outside the declared scope)
        base_sha = git(f.repo, "rev-parse", "HEAD").stdout.strip()
        git(f.repo, "checkout", "-q", "-B", "impl", base_sha)
        (f.repo / "b.py").write_text("b\n")
        git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "b.py")
        git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t",
            "commit", "-qm", "impl")
        sha = git(f.repo, "rev-parse", "HEAD").stdout.strip()
        git(f.repo, "checkout", "-q", "main")
        c = Controller(f)
        c.add_ticket("add-T1", "T1", title="t", role="implementer",
                     question="Q?", acceptance="A", files=["a.py"], deps=[],
                     priority=0, actor=MAINT)
        cl = c.claim("c1", "T1", worker="w1", actor=IMPL)
        c.submit("s1", "T1", worker="w1", lease_epoch=cl.result["lease_epoch"],
                 commit=sha, evidence="ev", actor=IMPL)
        r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.repo),
                   merge_backend=GitMergeBackend(f.repo),
                   bin_path=str(REPO / "bin" / "codic"))
        return r, c.state().tickets["T1"]

    r, t = rig(tmp, DECLARED)
    assert r._scope_violation(t) == [], \
        "declared mode imposes no write-scope boundary (Amendment B)"
    tmp3 = tmp / "p2"
    tmp3.mkdir(exist_ok=True)
    r3, t3 = rig(tmp3, DECLARED + '[scope]\nprotected = ["b.py"]\n')
    assert r3._scope_violation(t3) == ["b.py"], \
        "protected globs are boundaries in every mode"
    r4, t4 = rig(tmp / "v", "")   # v2-compat
    assert r4._scope_violation(t4) == ["b.py"], \
        "v2-compat keeps strict scope enforcement"


def main():
    tests = [
        ("overlap is coordination metadata in declared mode",
         t_overlap_is_coordination),
        ("v2-compat keeps the V2 overlap refusal", t_overlap_still_refused_in_v2compat),
        ("scope enforcement follows the mode unless declared", t_scope_enforce_follows_mode),
        ("[scope] policy is validated strictly", t_scope_policy_validation),
        ("write-scope enforcement is project-declared", t_scope_violation_respects_policy),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (declared lifecycle)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
