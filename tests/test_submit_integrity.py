#!/usr/bin/env python3
"""Submission integrity and the launch-failure loop (issue #140).

A GLM submission recorded a commit the main repository had never received:
`fetch_into` fetched a branch name reconstructed from ticket+epoch, which
can differ from the clone's actual checked-out branch, and its boolean
result was ignored. The next repair claim then failed its worktree checkout
- and because launch failures are non-substantive, the runner looped
claim -> attempt.fail forever with no blocker.

Guards here: (a) fetch pulls the clone's actual HEAD and verifies the
submitted commit exists in the main repo before anything is recorded;
(b) a failed fetch fails the attempt with explicit evidence and records no
submission; (c) consecutive launch failures pause claims at LAUNCH_LIMIT
and surface a `launch_blocked` decision; (d) `codic launch clear` - or any
successful launch - resumes claims.

Run: python3 tests/test_submit_integrity.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import blockers, laws, model

from codic_fleet import worktree  # noqa: E402
from codic_fleet.agent_worker import finalize_implement  # noqa: E402
from codicil_cli import main as cli_main  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner, read_launch_failures  # noqa: E402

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
agent_model = "local/pinned"
[roles.implementer]
models = ["cheap"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-integ-"))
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
    return f, Controller(f)


def add_claim(c, tid="T24"):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=["src/a.py"], deps=[],
                 actor=MAINT)
    c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", actor=IMPL)
    return c.state().get(tid).lease_epoch


def add_only(c, tid="T24"):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=["src/a.py"], deps=[],
                 actor=MAINT)


# -- (a) fetch by actual content, verified ------------------------------------

def t_fetch_head_verified(tmp):
    f, c = rig(tmp)
    epoch = add_claim(c)
    clone = worktree.ensure(f.repo, "T24", epoch, "main")
    (clone / "src/a.py").parent.mkdir(parents=True, exist_ok=True)
    (clone / "src/a.py").write_text("work\n")
    git(clone, "add", "-A")
    git(clone, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "w")
    sha = git(clone, "rev-parse", "HEAD").stdout.strip()
    assert worktree.fetch_into(f.repo, clone, sha)
    assert git(f.repo, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0
    # a sha the clone does not have must never verify
    assert not worktree.fetch_into(f.repo, clone, "0" * 40)


def t_finalize_fetches_despite_branch_mismatch(tmp):
    # The exact #140 shape: the clone's checked-out branch no longer matches
    # the reconstructed codic/<tid>-e<epoch>. The old fetch by name silently
    # failed and submitted a commit the main repo had never seen.
    f, c = rig(tmp)
    epoch = add_claim(c)
    clone = worktree.ensure(f.repo, "T24", epoch, "main")
    (clone / "src/a.py").parent.mkdir(parents=True, exist_ok=True)
    (clone / "src/a.py").write_text("work\n")
    git(clone, "checkout", "-q", "-B", "stray-branch")
    git(clone, "add", "-A")
    git(clone, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "w")
    sha = git(clone, "rev-parse", "HEAD").stdout.strip()
    assert git(f.repo, "cat-file", "-e", f"{sha}^{{commit}}").returncode != 0
    rc, err = finalize_implement(f.root, f.repo, str(REPO / "bin" / "codic"),
                                 "T24", epoch, "w-T24", "cheap", str(clone))
    assert rc == 0, err
    assert git(f.repo, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0, \
        "submitted commit must exist in the main repository"
    assert c.state().get("T24").status == "review_ready"


def t_failed_fetch_submits_nothing(tmp):
    f, c = rig(tmp)
    epoch = add_claim(c)
    clone = worktree.ensure(f.repo, "T24", epoch, "main")
    (clone / "src/a.py").parent.mkdir(parents=True, exist_ok=True)
    (clone / "src/a.py").write_text("work\n")
    git(clone, "add", "-A")
    git(clone, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "w")
    before = worktree.fetch_into
    worktree.fetch_into = lambda *a, **k: False       # transport broken
    try:
        rc, err = finalize_implement(f.root, f.repo,
                                     str(REPO / "bin" / "codic"),
                                     "T24", epoch, "w-T24", "cheap",
                                     str(clone))
    finally:
        worktree.fetch_into = before
    assert rc == 0, err
    t = c.state().get("T24")
    assert t.status == "proposed", t.status
    assert not t.commit, f"absent commit must not be recorded: {t.commit}"
    evs = Journal(f.events_dir).read()
    assert not [e for e in evs if e.type == "ticket.submit"]
    assert any(e.type == "attempt.fail" and "never reached the main"
               in str(e.payload) for e in evs), [e.type for e in evs]


# -- (e) submission gates attest the exact commit (#148) -----------------------

def t_submission_gate_failure_blocks_submit(tmp):
    # run.md claims the lint passed; the submitted tree says otherwise. The
    # harness must catch that before any reviewer, approver or integration
    # cycle is spent on it.
    f, c = rig(tmp)
    epoch = add_claim(c)
    clone = worktree.ensure(f.repo, "T24", epoch, "main")
    (clone / "src/a.py").parent.mkdir(parents=True, exist_ok=True)
    (clone / "src/a.py").write_text("work\n")
    (clone / ".codic-evidence.md").write_text("$ ./lint\nexit: 0\n")
    rc, err = finalize_implement(f.root, f.repo, str(REPO / "bin" / "codic"),
                                 "T24", epoch, "w-T24", "cheap", str(clone),
                                 sub_gates=["test ! -f src/a.py"],
                                 gate_timeout=30)
    assert rc == 0, err
    t = c.state().get("T24")
    assert t.status == "proposed", t.status
    assert not t.commit, f"gated tree must not be recorded: {t.commit}"
    evs = Journal(f.events_dir).read()
    fails = [e for e in evs if e.type == "attempt.fail"]
    assert fails and "submission gate failed" in str(fails[-1].payload), fails
    assert fails[-1].payload.get("substantive") is True, \
        "a failing gate is work product, not infra"


def t_submission_gate_attestation(tmp):
    f, c = rig(tmp)
    epoch = add_claim(c)
    clone = worktree.ensure(f.repo, "T24", epoch, "main")
    (clone / "src/a.py").parent.mkdir(parents=True, exist_ok=True)
    (clone / "src/a.py").write_text("work\n")
    rc, err = finalize_implement(f.root, f.repo, str(REPO / "bin" / "codic"),
                                 "T24", epoch, "w-T24", "cheap", str(clone),
                                 sub_gates=["test -f src/a.py", "true"],
                                 gate_timeout=30)
    assert rc == 0, err
    t = c.state().get("T24")
    assert t.status == "review_ready", t.status
    text = (f.evidence_dir / t.evidence).read_text()
    assert "# submission gates" in text, text
    assert t.commit in text, "attestation must name the exact commit"
    assert text.count("exit: 0") == 2, text


# -- (c)+(d) the loop breaks, visibly ------------------------------------------

class BoomAgents:
    """Backend agents whose launch always fails like a poisoned base."""

    def __init__(self):
        self.started: list[str] = []
        self.ok = False

    def start(self, name, kind, cwd, args=None, label=""):
        if not self.ok:
            raise RuntimeError("'origin/deadbeef' is not a commit and a "
                               "branch 'codic/T24-e26' cannot be created from it")
        self.started.append(name)

    def prompt(self, name, text):
        pass


class NativeBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return list(self.agents.started)

    def live(self, name):
        return False

    def terminate(self, name):
        pass


def test_launch_loop_blocks_and_clears(tmp):
    f, c = rig(tmp)
    add_only(c)
    agents = BoomAgents()
    r = Runner(c, NativeBackend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.tick()
    assert c.state().get("T24").attempts == 1
    n1 = read_launch_failures(f).get("T24", {})
    assert n1.get("count") == 1, n1
    r.tick()
    assert c.state().get("T24").attempts == 2
    n2 = read_launch_failures(f).get("T24", {})
    assert n2.get("count") == 2, n2
    assert "cannot be created" in n2.get("reason", ""), n2
    # claims pause: no third attempt burned, the pointer never even moved
    r.tick()
    assert c.state().get("T24").attempts == 2, "claim loop must stop"
    # and the condition is a visible decision, not silence
    ds = blockers.compute(c.state(), capacity=c.capacity, policy=c.policy,
                          laws_list=laws.load(f.laws_dir),
                          objectives_declared={},
                          launch_failures=read_launch_failures(f))
    lb = [d for d in ds if d["kind"] == "launch_blocked"]
    assert lb and lb[0]["tickets"] == ["T24"], ds
    assert "codic launch clear T24" in lb[0]["action"], lb[0]
    assert lb[0]["evidence"]["consecutive"] == 2
    # maintainer repairs the environment, clears the counter
    assert cli_main(["--codic", str(f.root), "launch", "clear", "T24"]) == 0
    assert "T24" not in read_launch_failures(f)
    agents.ok = True
    r.tick()
    assert c.state().get("T24").attempts == 3, "cleared ticket claims again"


def test_successful_launch_clears_counter(tmp):
    f, c = rig(tmp)
    add_only(c)
    agents = BoomAgents()
    r = Runner(c, NativeBackend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.tick()                                   # transient failure, count 1
    assert read_launch_failures(f)["T24"]["count"] == 1
    agents.ok = True                           # environment recovered
    r.tick()
    assert c.state().get("T24").attempts == 2
    assert "T24" not in read_launch_failures(f), "success resets the streak"


# -- (g) gate parity: the worker must meet the integration list (#156) --------

def t_submission_gates_default_to_parity(tmp):
    from codic.capacity import Capacity
    p = tmp / "cap.toml"
    p.write_text('[integration]\nbranch = "main"\n'
                 'gates = ["./scripts/nx fmt -- --check", "./scripts/nx clippy"]\n')
    c1 = Capacity.load(p)
    assert c1.integration_submission_gates == c1.integration_gates == \
        ["./scripts/nx fmt -- --check", "./scripts/nx clippy"], \
        c1.integration_submission_gates
    p.write_text('[integration]\ngates = ["slow-a", "slow-b"]\n'
                 'submission_gates = ["slow-a"]\n')
    c2 = Capacity.load(p)
    assert c2.integration_submission_gates == ["slow-a"]
    assert c2.integration_gates == ["slow-a", "slow-b"]


def t_implement_prompt_carries_gate_obligation(tmp):
    from codic_fleet.agent_worker import implement_prompt
    t = {"title": "x", "role": "implementer", "files": ["a.py"],
         "acceptance": "true"}
    text = implement_prompt("T1", t, "",
                            gates=["./scripts/nx fmt -- --check",
                                   "./scripts/nx clippy"])
    assert "Required pre-submit commands" in text, text[-400:]
    assert "./scripts/nx fmt -- --check" in text
    assert "./scripts/nx clippy" in text
    # no gates configured: no obligation noise
    assert "Required pre-submit" not in implement_prompt("T1", t, "")


def t_merge_fail_reason_carries_excerpt(tmp):
    from codic_fleet.merge import GitMergeBackend
    gb = GitMergeBackend(tmp / "refs")
    ev: list[str] = []
    prog = tmp / "noisy.py"
    prog.write_text("import sys\n"
                    "for i in range(60): sys.stderr.write(f'error: line {i}\\n')\n"
                    "sys.exit(101)\n")
    ok, _results, reason = gb._run_gates(
        tmp, [f"{sys.executable} {prog}"], 30, ev)
    assert not ok
    assert "exit 101" in reason and "error: line 0" in reason, reason[:200]
    assert "error: line 59" not in reason, "excerpt must be bounded"
    assert len(reason.splitlines()) <= 41, reason[:200]
    # silent failures still name the gate
    ok2, _r2, reason2 = gb._run_gates(tmp, ["false"], 30, ev)
    assert not ok2 and "exit 1" in reason2 and "\n" not in reason2.strip()


if __name__ == "__main__":
    for name, fn in [
        ("fetch HEAD verified", t_fetch_head_verified),
        ("finalize fetches despite branch mismatch",
         t_finalize_fetches_despite_branch_mismatch),
        ("failed fetch submits nothing", t_failed_fetch_submits_nothing),
        ("launch loop blocks and clears", test_launch_loop_blocks_and_clears),
        ("successful launch clears counter", test_successful_launch_clears_counter),
        ("submission gate failure blocks submit (#148)", t_submission_gate_failure_blocks_submit),
        ("submission gate attestation names the commit (#148)", t_submission_gate_attestation),
        ("submission gates default to integration parity (#156)",
         t_submission_gates_default_to_parity),
        ("implement prompt carries gate obligation (#156)",
         t_implement_prompt_carries_gate_obligation),
        ("merge failure reason carries a bounded excerpt (#156)",
         t_merge_fail_reason_carries_excerpt),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
