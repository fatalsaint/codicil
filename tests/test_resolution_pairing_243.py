#!/usr/bin/env python3
"""#243: review pairing must follow substantive integration deltas.

The fleet reviewed T17's resolution d5fca7 and APPROVED it from the same
model family that authored it: pairing was bound only to the original
implementer, so the resolver's own family blessed the resolver's own new
work while the rule was mechanically satisfied. The maintainer ruling: a
substantive delta is new authored work; pairing follows the DELTA author.
Mechanical-only deltas (provably unchanged implementation semantics) carry
the prior verdict forward instead of forcing a wasted review round.
`[pairing] scope` in policy.toml exposes it; default keeps old behavior.

Run: python3 tests/test_resolution_pairing_243.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet import agent_worker, worktree  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
REV = {"role": "reviewer", "id": "test"}
APP = {"role": "approver", "id": "test"}
INTEG = {"role": "integrator", "id": "test"}
BIN = str(REPO / "bin" / "codic")

FAILURES: list[str] = []

# three families: sol authors work; qwen reviews/approves; sol-x is the
# resolver family used in the fleet-shaped incident
CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.i]
family = "mistral"
provider = "p"
cost = "free"
[models.r]
family = "qwen"
provider = "p"
cost = "free"
[models.a]
family = "llama"
provider = "p"
cost = "free"
[models.g]
family = "sol"
provider = "p"
cost = "free"
[roles.implementer]
models = ["i"]
[roles.reviewer]
models = ["r"]
independent_of = ["implementer"]
[roles.approver]
models = ["a"]
independent_of = ["implementer", "reviewer"]
[roles.integrator]
models = ["g"]
[harness]
idle_grace_secs = 0
correction_grace_secs = 0
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""

POLICY_OFF = ""
POLICY_ON = '[pairing]\nscope = "implementation+deltas"\n'


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-243-"))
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


def git(repo: Path, *args, check_rc=True):
    cp = subprocess.run(["git", "-C", str(repo), *args],
                        capture_output=True, text=True)
    if check_rc and cp.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {cp.stderr[:200]}")
    return cp


def rig(tmp, *, pairing=""):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    if pairing:
        f.policy_path.write_text(pairing)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "same.txt").write_text("BASE\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    return f, fleet_install(Controller(f))


def add_approved(c, tid, commit, files):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=files, deps=[],
                 actor=MAINT)
    cl = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", actor=IMPL)
    ep = cl.result["lease_epoch"]
    c.submit(f"su-{tid}", tid, worker=f"w-{tid}", lease_epoch=ep,
             commit=commit, evidence=f"ev-{tid}", actor=IMPL)
    c.verdict(f"vd-{tid}", tid, reviewer="r1", decision="accept", findings=[],
              review_of=commit, model_id="r", actor=REV)
    c.approve(f"ap-{tid}", tid, approver="a1", decision="accept", findings=[],
              review_of=commit, model_id="a", actor=APP)


def to_conflict(f, c, tid="T24", *, mechanical=False):
    """impl conflicts with target; ticket in integration_conflict, recovery
    claimed by the sol-family integrator. mechanical=True builds a CLEANLY
    auto-mergeable pair - the implementation adds a new file while the
    target tweaks unrelated whitespace elsewhere: the only shape the #243
    probe can honestly prove is the auto-merge itself."""
    base = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    git(f.repo, "checkout", "-q", "-B", f"impl-{tid}", base)
    if mechanical:
        (f.repo / "impl.py").write_text("IMPL\n")
        files = ["impl.py"]
    else:
        (f.repo / "same.txt").write_text("BASE\nIMPL\n")
        files = ["same.txt"]
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "impl")
    impl = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    git(f.repo, "checkout", "-q", "-B", "main", base)
    if mechanical:
        (f.repo / "same.txt").write_text("BASE \n")
    else:
        (f.repo / "same.txt").write_text("BASE\nTARGET\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "target")
    git(f.repo, "checkout", "-q", "main")
    add_approved(c, tid, impl, files)
    c.merge_start(f"ms-{tid}", tid, actor=MAINT)
    head = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    c.integration_conflict(f"ic-{tid}", tid, classification="conflict",
                           reason="merge conflict: same.txt", base=head,
                           conflict_paths=["same.txt"], actor=MAINT)
    c.recover_claim(f"rc-{tid}", tid, integrator="sol", actor=INTEG)
    return impl, head


def resolve(f, recdir, impl, *, mechanical=False):
    """A resolver worktree: real merge committed with both parents.
    mechanical=True merges the cleanly-auto-mergeable pair; the resolution
    IS the auto-merge commit."""
    rec = Path(recdir)
    subprocess.run(["git", "clone", "-q", "--shared", str(f.repo), str(rec)],
                   check=True, capture_output=True, text=True)
    git(rec, "checkout", "-q", "main")
    if mechanical:
        git(rec, "-c", "user.email=sol@r", "-c", "user.name=sol",
            "merge", "-m", "resolve: clean auto-merge", impl)
    else:
        git(rec, "merge", impl, check_rc=False)      # conflicts on purpose
        (rec / "same.txt").write_text("BASE\nTARGET\nIMPL\n")
        git(rec, "add", "-A")
        git(rec, "-c", "user.email=sol@r", "-c", "user.name=sol", "commit",
            "-m", "resolve: keep both sides")
    return rec, git(rec, "rev-parse", "HEAD").stdout.strip()


def cli_submit(f, rec, tid, sha, *, model):
    cmd = [sys.executable, BIN, "--codic", str(f.root), "resolve", "submit",
           tid, "--integrator", "sol", "--commit", sha,
           "--evidence", "walked both sides, markers gone",
           "--model", model, "--op-id", f"rs-{tid}-{sha[:8]}"]
    return subprocess.run(cmd, cwd=str(rec), capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin",
                               "CODIC_ROOT": str(f.root),
                               "HOME": str(rec.parent)})


# -- (a) provenance is journalled and the default flow is unchanged ---------

def t_provenance_and_default_flow(tmp):
    f, c = rig(tmp)                    # knob ABSENT: pre-#243 behavior
    impl, _ = to_conflict(f, c)
    rec, res = resolve(f, tmp / "rec", impl)
    r = cli_submit(f, rec, "T24", res, model="g")
    assert r.returncode == 0, r.stdout[:300] + r.stderr[:300]
    t = c.state().get("T24")
    integ = t.integration
    assert integ["delta_model"] == "g" and integ["delta_family"] == "sol", integ
    assert integ["substantive"] is True, integ
    assert t.status == "review_ready", t.status   # old contract intact
    assert t.review == {}, "default flow still demands a fresh verdict"


# -- (b) knob on + substantive delta: delta author is a party ---------------

def t_substantive_delta_pairing(tmp):
    f, c = rig(tmp, pairing=POLICY_ON)
    impl, _ = to_conflict(f, c)
    rec, res = resolve(f, tmp / "rec", impl)
    r = cli_submit(f, rec, "T24", res, model="g")
    assert r.returncode == 0, r.stderr[:300]
    t = c.state().get("T24")
    assert t.status == "review_ready" and t.integration["substantive"]
    # the fleet's incident shape: the delta author's family verdicts
    try:
        c.verdict("v-same", "T24", reviewer="r-sol", decision="accept",
                  findings=[], review_of=res, model_id="g", actor=REV)
        raise AssertionError("sol-family verdict accepted on a sol-authored "
                             "delta - the T17 shape survived")
    except Rejection as e:
        assert "delta author" in str(e), e
    # an independent family passes
    ok = c.verdict("v-indep", "T24", reviewer="r-qwen", decision="accept",
                   findings=[], review_of=res, model_id="r", actor=REV)
    assert ok.result is not None


# -- (c) knob on + mechanical delta: prior verdict carries, approval rebinds -

def t_mechanical_delta_carries_verdict(tmp):
    f, c = rig(tmp, pairing=POLICY_ON)
    impl, _ = to_conflict(f, c, mechanical=True)
    rec, res = resolve(f, tmp / "rec", impl, mechanical=True)
    r = cli_submit(f, rec, "T24", res, model="g")
    assert r.returncode == 0, r.stdout[:300] + r.stderr[:300]
    t = c.state().get("T24")
    assert t.integration["substantive"] is False, \
        "whitespace-only resolution must compute as mechanical"
    assert t.status == "approval_ready", t.status
    assert t.review, "prior independent review must be carried forward"
    # the approval rebinds: it binds the CARRIED review revision explicitly
    try:
        c.approve("ap-bad", "T24", approver="a1", decision="accept",
                  findings=[], review_of=res, model_id="a", actor=APP)
        raise AssertionError("approval silently bound to the resolution "
                             "commit with no review of it")
    except Rejection as e:
        assert "carried review" in str(e), e
    # T17 shape, mechanical edition: the delta author's family may not
    # bless its own resolution even though no fresh review is required
    try:
        c.approve("ap-sol", "T24", approver="a-sol", decision="accept",
                  findings=[], review_of=impl, model_id="g", actor=APP)
        raise AssertionError("sol-family approver blessed a sol-authored "
                             "resolution - the T17 shape survived")
    except Rejection as e:
        assert "delta author" in str(e), e
    # the runner's authoritative approve template must carry the SAME
    # binding the carve-out demands, or the approver is in a refusal loop
    from codic_fleet.backend import MockBackend
    from codic_fleet.runner import Runner
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.root),
               max_workers=2, bin_path=BIN)
    cmd = r._submission_command("approve", c.state().get("T24"),
                                name="a-pane", epoch=1, env={"model": "a"})
    assert f"--commit {impl} " in cmd, cmd
    assert "--commit " + res[:12] not in cmd, cmd
    brief = agent_worker.approve_prompt(
        "T24", c.state().get("T24").projection(), res, "diff", "laws",
        submit_cmd=cmd)
    assert "# Carried review (#243)" in brief, brief[:300]
    c.approve("ap-res", "T24", approver="a1", decision="accept", findings=[],
              review_of=impl, model_id="a", actor=APP)
    assert c.state().get("T24").status == "merge_ready", \
        "carried verdict must let the approval through"
    # the carried verdict must also get the ticket THROUGH merge (the
    # reviewed-revision recheck in merge_start must not deadlock it)
    c.merge_start("ms-24", "T24", actor=MAINT)
    assert c.state().get("T24").status == "merging", \
        "mechanical carry-forward deadlocked at merge_start"


# -- (d) dispatch-time exclusion + prompt provenance -------------------------

def t_dispatch_and_prompt(tmp):
    from codic_fleet.backend import MockBackend
    from codic_fleet.runner import Runner, _differ_families
    f, c = rig(tmp, pairing=POLICY_ON)
    impl, _ = to_conflict(f, c)
    rec, res = resolve(f, tmp / "rec", impl)
    cli_submit(f, rec, "T24", res, model="g")
    t = c.state().get("T24")
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.root),
               max_workers=2, bin_path=BIN)
    assert r._delta_family(t) == "sol"
    excl = _differ_families(c.capacity, "reviewer", t, r._delta_family(t))
    assert "sol" in excl, excl   # no sol reviewer may be dispatched
    # knob off: same state, no delta party
    f.policy_path.write_text(POLICY_OFF)
    c2 = fleet_install(Controller(f))
    r2 = Runner(c2, MockBackend(f.sessions_dir), cwd=str(f.root),
                max_workers=2, bin_path=BIN)
    t2 = c2.state().get("T24")
    assert r2._delta_family(t2) == "", "default scope keeps old dispatch"
    # precheck parity (#243 review): with strict family separation OFF the
    # submit-time guard accepts the delta family, so the dispatch-time
    # precheck must not retire the pane either (#231 doctrine)
    f.policy_path.write_text(POLICY_ON)
    f.capacity_path.write_text(CAP.replace(
        "[harness]",
        "[policy]\nstrict_family_separation = false\n[harness]"))
    c3 = fleet_install(Controller(f))
    r3 = Runner(c3, MockBackend(f.sessions_dir), cwd=str(f.root),
                max_workers=2, bin_path=BIN)
    t3 = c3.state().get("T24")
    assert r3._verdict_blocked("review", t3, "g") == "", \
        "strict-off dispatch must match the strict-off submit-time guard"
    # the focused review brief names the delta author
    p = agent_worker.resolution_review_prompt(
        "T24", t.projection(), res, "", "laws", evidence="e",
        submit_cmd="codic verdict ...")
    assert "Pairing binding (#243)" in p and "g" in p, p[:400]


# -- (e) the mechanical probe itself ----------------------------------------

def t_mechanical_probe(tmp):
    """#243: mechanical means PROVABLY the auto-merge - git itself decided
    nothing needed a judgment. Any content conflict is authored adjudication
    and reads substantive; the resolution must equal the auto-merge tree
    modulo whitespace."""
    def scenario(name, base_files, impl_files, tgt_files, res_files=None,
                 clean=False):
        b = tmp / f"sc-{name}"
        b.mkdir()
        git(b, "init", "-q")
        git(b, "branch", "-M", "main")

        def write(d):
            for rel, content in d.items():
                fp = b / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(content)

        write(base_files)
        git(b, "add", "-A")
        git(b, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
        git(b, "checkout", "-q", "-b", "impl")
        write(impl_files)
        git(b, "add", "-A")
        git(b, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "impl")
        impl_s = git(b, "rev-parse", "HEAD").stdout.strip()
        git(b, "checkout", "-q", "main")
        write(tgt_files)
        git(b, "add", "-A")
        git(b, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "target")
        tgt_s = git(b, "rev-parse", "HEAD").stdout.strip()
        if clean:
            git(b, "-c", "user.email=r@r", "-c", "user.name=r", "merge",
                "-m", "auto", impl_s)          # raises if not auto-merged
            if res_files:                      # resolver deviated: amend
                write(res_files)
                git(b, "add", "-A")
                git(b, "-c", "user.email=r@r", "-c", "user.name=r", "commit",
                    "--amend", "-m", "resolve")
        else:
            git(b, "merge", impl_s, check_rc=False)   # conflicts on purpose
            write(res_files)
            git(b, "add", "-A")
            git(b, "-c", "user.email=r@r", "-c", "user.name=r", "commit",
                "-m", "resolve")
        return b, impl_s, tgt_s, git(b, "rev-parse", "HEAD").stdout.strip()

    # honest mechanical: a new implementation file plus an unrelated target
    # tweak auto-merge; the resolution IS the auto-merge commit
    b1, i1, t1, r1 = scenario("auto", {"f.py": "a\nb\nc\n"},
                              {"f.py": "a\nb\nc\n", "impl.py": "i\n"},
                              {"f.py": "A\nb\nc\n"}, clean=True)
    assert worktree.delta_is_mechanical(b1, i1, r1, target=t1), \
        "the auto-merge commit itself must classify mechanical"
    # clean pair, resolver snuck a rewrite in: resolution != auto-merge
    b2, i2, t2, r2 = scenario("sneak", {"f.py": "a\nb\nc\n", "g.py": "x\n"},
                              {"f.py": "a\nb\nc\n", "impl.py": "i\n"},
                              {"f.py": "a\nb\nc\n", "g.py": "x\nV2\n"},
                              res_files={"g.py": "x\nREWRITTEN\n"},
                              clean=True)
    assert not worktree.delta_is_mechanical(b2, i2, r2, target=t2), \
        "a resolution beyond the auto-merge is authored work"
    # same-line whitespace clash IS a conflict: a judgment, not mechanical
    b3, i3, t3, r3 = scenario("wsconflict", {"f.py": "a\nb\n"},
                              {"f.py": "a\nimpl\n"},
                              {"f.py": "a\nimpl \n"},
                              {"f.py": "a\nimpl\n"})
    assert not worktree.delta_is_mechanical(b3, i3, r3, target=t3), \
        "keep-impl over a conflicted line is adjudication"
    # add-drop conflict
    b4, i4, t4, r4 = scenario("drop", {"f.py": "a\nb\n"},
                              {"f.py": "a\nimpl\n"},
                              {"f.py": "a\nb\nDROPPED\n"},
                              {"f.py": "a\nimpl\n"})
    assert not worktree.delta_is_mechanical(b4, i4, r4, target=t4), \
        "dropping the target's accepted line must read substantive"
    # delete/modify conflict, keep-impl (the reviewer's proven residual):
    # target deleted the line, impl rewrote it, resolver kept impl's rewrite
    b5, i5, t5, r5 = scenario("delmod",
                              {"f.py": "KEEP\nDELETED-BY-TARGET\n"},
                              {"f.py": "KEEP\nMODIFIED-BY-IMPL\n"},
                              {"f.py": "KEEP\n"},
                              {"f.py": "KEEP\nMODIFIED-BY-IMPL\n"})
    assert not worktree.delta_is_mechanical(b5, i5, r5, target=t5), \
        "delete/modify adjudication must take the focused review round"
    # non-ASCII paths: comparison is tree-level, no quoted-pathspec trap
    b6, i6, t6, r6 = scenario("unicode", {"g.py": "t\n"},
                              {"g.py": "t\n", "日本語.txt": "元\n"},
                              {"g.py": "T\n"},
                              res_files={"日本語.txt": "完全に新しい\n"},
                              clean=True)
    assert not worktree.delta_is_mechanical(b6, i6, r6, target=t6), \
        "unicode-path rewrite must read substantive"
    # unknown objects and absent target must not classify mechanical
    assert not worktree.delta_is_mechanical(b1, "deadbeef" * 4, r1,
                                            target=t1), \
        "unknown implementation reads substantive, not mechanical"
    try:
        worktree.delta_is_mechanical(b1, i1, r1, target="")
        raise AssertionError("absent target did not raise")
    except RuntimeError:
        pass


def main():
    tests = [
        ("resolution provenance journalled; default flow unchanged",
         t_provenance_and_default_flow),
        ("substantive delta: author's family cannot review or bless it",
         t_substantive_delta_pairing),
        ("mechanical delta carries the prior verdict; approval rebinds",
         t_mechanical_delta_carries_verdict),
        ("dispatch excludes the delta family; brief names the author",
         t_dispatch_and_prompt),
        ("mechanical probe: only the provable auto-merge qualifies",
         t_mechanical_probe),
    ]
    print("[resolution-pairing-243]")
    for name, fn in tests:
        check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        for fmsg in FAILURES:
            print(f"  - {fmsg}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
