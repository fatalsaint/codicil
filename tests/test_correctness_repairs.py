#!/usr/bin/env python3
"""Regression audit: merge recovery evidence, acceptance identity, async gates.

Run: python3 tests/test_correctness_repairs.py
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import objectives as obj_mod  # noqa: E402
from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic_fleet.merge import GitMergeBackend  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "a1"}
INTEG = {"role": "integrator", "id": "i1"}
BIN = str(REPO / "bin" / "codic")

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.free]
family = "f"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[models.rev]
family = "rf"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[models.app]
family = "af"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[roles.implementer]
models = ["free"]
[roles.reviewer]
models = ["rev"]
[roles.approver]
models = ["app"]
[roles.integrator]
models = ["app"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-repair-"))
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


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def base(tmp: Path, *, gates=None) -> tuple[Codic, Path]:
    f = Codic(tmp / ".codic")
    f.ensure()
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "base.txt").write_text("base\n")
    (f.repo / ".gitignore").write_text(".codic/\n")
    (f.repo / "SPEC.md").write_text("SPEC v1\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    f.capacity_path.write_text(CAP.replace("gates = []", f"gates = {json.dumps(gates or [])}"))
    return f, f.repo


def commit_file(repo: Path, name: str, path: str, content: str) -> str:
    base_sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "-B", name, base_sha)
    (repo / path).write_text(content)
    git(repo, "add", path)
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", name)
    sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    return sha


def add_approved(c: Controller, tid: str, sha: str, files: list[str]) -> None:
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=files, deps=[],
                 priority=0, actor=MAINT)
    cl = c.claim(f"c-{tid}", tid, worker="w1", actor=IMPL, session=f"w-{tid}")
    ep = cl.result["lease_epoch"]
    c.submit(f"s-{tid}", tid, worker="w1", lease_epoch=ep, commit=sha,
             evidence=f"ev-{tid}", actor=IMPL)
    c.verdict(f"v-{tid}", tid, reviewer="r1", decision="accept", findings=[],
              review_of=sha, actor=REV)
    c.approve(f"a-{tid}", tid, approver="a1", decision="accept", findings=[],
              review_of=sha, actor=APP)


def runner(f: Codic, gates=None) -> Runner:
    return Runner(Controller(f), MockBackend(f.sessions_dir),
                  cwd=str(f.root), max_workers=3,
                  merge_backend=GitMergeBackend(f.repo), bin_path=BIN)


def run_until(r: Runner, pred, ticks: int = 300):
    for _ in range(ticks):
        r.tick()
        st = r.c.state()
        if pred(st):
            return st
        time.sleep(0.02)
    return r.c.state()


def t_merge_recovery_needs_verification(tmp):
    f, repo = base(tmp, gates=["false"])
    a = commit_file(repo, "fa", "a.txt", "A\n")
    # publish the candidate, then revert it on the target branch
    cp = git(repo, "merge", "--no-ff", "-m", "land A", a)
    assert cp.returncode == 0, cp.stderr
    landed = git(repo, "rev-parse", "HEAD").stdout.strip()
    cp = git(repo, "revert", "--no-edit", "-m", "1", landed)
    assert cp.returncode == 0, cp.stderr
    before = git(repo, "rev-parse", "HEAD").stdout.strip()
    c = Controller(f)
    add_approved(c, "A", a, ["a.txt"])
    c.merge_start("ms-A", "A", actor=MAINT)
    r = runner(f, gates=["false"])
    r.tick()
    # integration runs as a detached child: wait for it to settle instead of
    # assuming the fast-path window is enough (a slow gate ticks past 0.4s)
    run_until(r, lambda st: st.get("A").status != "merging", ticks=400)
    t = c.state().get("A")
    assert t.status != "done", "ancestry alone must not complete a reverted integration"
    integ = t.integration
    assert integ.get("evidence"), "failed gate must leave durable evidence"
    assert integ.get("classification") == "gate", integ
    ev = (f.evidence_dir / integ["evidence"]).read_text()
    assert "integration gate failed" in ev, ev
    assert git(repo, "rev-parse", "HEAD").stdout.strip() == before


def t_scope_digest_tracks_spec_contents(tmp):
    f, repo = base(tmp)
    f.objectives_path.write_text(
        "[[objective]]\nid='project'\ntitle='P'\nkind='project'\n"
        "spec='SPEC.md'\nacceptance=['true']\nrole='integrator'\n")
    c = Controller(f)
    o1 = obj_mod.load(f.objectives_path)[0]
    d1 = obj_mod.scope_digest(c.state(), o1)
    (repo / "SPEC.md").write_text("SPEC v2, different acceptance scope\n")
    o2 = obj_mod.load(f.objectives_path)[0]
    d2 = obj_mod.scope_digest(c.state(), o2)
    assert d1 != d2, "scope digest must bind the SPEC contents"


def t_project_acceptance_wrong_commit_rejected(tmp):
    f, repo = base(tmp)
    f.objectives_path.write_text(
        "[[objective]]\nid='project'\ntitle='P'\nkind='project'\n"
        "spec='SPEC.md'\nacceptance=['true']\nrole='integrator'\n")
    c = Controller(f)
    obj = obj_mod.load(f.objectives_path)[0]
    good = git(repo, "rev-parse", "HEAD").stdout.strip()
    c.add_ticket("gate", "gate-project-1", title="Accept project",
                 role="integrator", question="P?", acceptance="evidence",
                 files=[], deps=[], priority=0, actor=MAINT, objective="project",
                 kind="acceptance", gate_for="project",
                 scope_digest=obj_mod.scope_digest(c.state(), obj),
                 spec=str(repo / "SPEC.md"), commands=["true"], attempt=1)
    cl = c.claim("c-gate", "gate-project-1", worker="i1", actor=INTEG,
                 session="gate")
    c.acceptance_evidence("ae", "gate-project-1", worker="i1",
                          lease_epoch=cl.result["lease_epoch"], commit=good,
                          evidence="commands passed", ok=True, actor=INTEG)
    out = c.acceptance_decide(
        "acc", "gate-project-1", worker="i1", lease_epoch=cl.result["lease_epoch"],
        decision="accept", reason="ok", evidence="commands passed",
        commit="wrong-revision", actor=INTEG)
    assert out.result["decision"] == "reject", out.result
    assert c.state().get("gate-project-1").status != "done"


def t_spec_change_cancels_stale_gate(tmp):
    f, repo = base(tmp)
    f.objectives_path.write_text(
        "[[objective]]\nid='project'\ntitle='P'\nkind='project'\n"
        "spec='SPEC.md'\nacceptance=['true']\nrole='integrator'\n")
    c = Controller(f)
    obj = obj_mod.load(f.objectives_path)[0]
    good = git(repo, "rev-parse", "HEAD").stdout.strip()
    c.add_ticket("gate", "gate-project-1", title="Accept project",
                 role="integrator", question="P?", acceptance="evidence",
                 files=[], deps=[], priority=0, actor=MAINT, objective="project",
                 kind="acceptance", gate_for="project",
                 scope_digest=obj_mod.scope_digest(c.state(), obj),
                 spec=str(repo / "SPEC.md"), commands=["true"], attempt=1)
    cl = c.claim("c-gate", "gate-project-1", worker="i1", actor=INTEG,
                 session="gate")
    c.acceptance_evidence("ae", "gate-project-1", worker="i1",
                          lease_epoch=cl.result["lease_epoch"], commit=good,
                          evidence="passed", ok=True, actor=INTEG)
    (repo / "SPEC.md").write_text("SPEC changed while assessing\n")
    out = c.acceptance_decide(
        "acc", "gate-project-1", worker="i1", lease_epoch=cl.result["lease_epoch"],
        decision="accept", reason="ok", evidence="passed", commit=good,
        actor=INTEG)
    assert out.result["stale"] is True and out.result["decision"] == "reject", out.result
    assert c.state().get("gate-project-1").status == "cancelled"


def t_acceptance_resource_lifecycle(tmp):
    f, repo = base(tmp)
    pre = tmp / "pre.marker"
    restore = tmp / "restore.marker"
    with f.capacity_path.open("a") as fh:
        fh.write(
            "\n[resources.svc]\nexclusive = true\n"
            "[resources.svc.hooks]\n"
            f"pre_exec = [\"touch {pre}\"]\n"
            f"restore = [\"touch {restore}\"]\n"
            "health = [\"true\"]\n")
    f.objectives_path.write_text(
        "[[objective]]\nid='m1'\ntitle='M'\ntickets=['T1']\nkind='milestone'\n"
        f"acceptance=['test -f {pre}']\nresources=['svc']\nrole='integrator'\n")
    c = Controller(f)
    c.add_ticket("add-T1", "T1", title="T1", role="implementer",
                 question="Q?", acceptance="true", files=["t.txt"], deps=[],
                 priority=0, actor=MAINT, objective="m1")
    sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    cl = c.claim("c-T1", "T1", worker="w1", actor=IMPL, session="w-T1")
    ep = cl.result["lease_epoch"]
    c.submit("s-T1", "T1", worker="w1", lease_epoch=ep, commit=sha,
             evidence="ev", actor=IMPL)
    c.verdict("v-T1", "T1", reviewer="r1", decision="accept", findings=[],
              review_of=sha, actor=REV)
    c.approve("a-T1", "T1", approver="a1", decision="accept", findings=[],
              review_of=sha, actor=APP)
    c.merge_start("ms-T1", "T1", actor=MAINT)
    c.merge_complete("mc-T1", "T1", merge_commit=sha, actor=MAINT)
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.root), max_workers=3,
               bin_path=BIN)
    st = run_until(r, lambda x: (x.get("gate-m1-1") is not None
                                 and x.get("gate-m1-1").status == "done"))
    gate = st.get("gate-m1-1")
    assert gate is not None and gate.status == "done", gate and gate.status
    assert pre.exists() and restore.exists(), (pre.exists(), restore.exists())
    ev = (f.evidence_dir / gate.evidence).read_text()
    assert "$ test -f" in ev and "exit: 0" in ev, ev


def t_long_integration_does_not_block_scheduling(tmp):
    f, repo = base(tmp, gates=["sleep 2"])
    a = commit_file(repo, "fa", "a.txt", "A\n")
    c = Controller(f)
    add_approved(c, "A", a, ["a.txt"])
    c.add_ticket("add-B", "B", title="B", role="implementer", question="Q?",
                 acceptance="true", files=["b.txt"], deps=[], priority=0,
                 actor=MAINT)
    r = runner(f, gates=["sleep 2"])
    started = time.monotonic()
    r.tick()
    elapsed = time.monotonic() - started
    assert elapsed < 1.2, f"tick blocked on integration gate for {elapsed:.2f}s"
    assert c.state().get("B").status in ("implementing", "review_ready", "done")
    st = run_until(r, lambda x: x.get("A") is not None and x.get("A").status == "done")
    assert st.get("A").status == "done", st.get("A").status


def t_long_acceptance_does_not_block_scheduling(tmp):
    f, repo = base(tmp)
    f.objectives_path.write_text(
        "[[objective]]\nid='m1'\ntitle='M'\ntickets=['T1']\nkind='milestone'\n"
        "acceptance=['sleep 2']\nrole='integrator'\n")
    c = Controller(f)
    c.add_ticket("add-T1", "T1", title="T1", role="implementer",
                 question="Q?", acceptance="true", files=["t.txt"], deps=[],
                 priority=0, actor=MAINT, objective="m1")
    # manually mark T1 done and create the gate, without running agents
    cl = c.claim("c-T1", "T1", worker="w1", actor=IMPL, session="w-T1")
    ep = cl.result["lease_epoch"]
    sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    c.submit("s-T1", "T1", worker="w1", lease_epoch=ep, commit=sha,
             evidence="ev", actor=IMPL)
    c.verdict("v-T1", "T1", reviewer="r1", decision="accept", findings=[],
              review_of=sha, actor=REV)
    c.approve("a-T1", "T1", approver="a1", decision="accept", findings=[],
              review_of=sha, actor=APP)
    c.merge_start("ms-T1", "T1", actor=MAINT)
    c.merge_complete("mc-T1", "T1", merge_commit=sha, actor=MAINT)
    obj = obj_mod.load(f.objectives_path)[0]
    c.add_ticket("gate", "gate-m1-1", title="Accept m1", role="integrator",
                 question="Q?", acceptance="evidence", files=[], deps=["T1"],
                 priority=100, actor=MAINT, objective="m1", kind="acceptance",
                 gate_for="m1", scope_digest=obj_mod.scope_digest(c.state(), obj),
                 spec=str(repo / "SPEC.md"), commands=["sleep 2"], attempt=1)
    c.add_ticket("add-B", "B", title="B", role="implementer", question="Q?",
                 acceptance="true", files=["b.txt"], deps=[], priority=0,
                 actor=MAINT)
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.root), max_workers=3,
               bin_path=BIN)
    started = time.monotonic()
    r.tick()
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"tick blocked on acceptance command for {elapsed:.2f}s"
    assert c.state().get("B").status in ("implementing", "review_ready", "done"), \
        c.state().get("B").status


class FakeAgents:
    def __init__(self):
        self.started = []
        self.prompts = {}

    def live(self, name):
        return False

    def start(self, name, kind, cwd, args=None, label=""):
        self.started.append((name, str(cwd)))
        return True

    def prompt(self, name, text):
        self.prompts[name] = text

    def press_enter(self, name):
        pass


def t_repair_clone_starts_at_rejected_commit_with_findings(tmp):
    from codic_fleet import worktree
    f, repo = base(tmp)
    c = Controller(f)
    a = commit_file(repo, "A", "a.txt", "A\n")
    c.add_ticket("add-1", "1", title="t1", role="implementer", question="Q?",
                 acceptance="true", files=["a.txt"], deps=[], priority=0,
                 actor=MAINT)
    cl = c.claim("c-1", "1", worker="w-1", actor=IMPL, session="w-1")
    c.submit("s-1", "1", worker="w-1", lease_epoch=cl.result["lease_epoch"],
             commit=a, evidence="e1", actor=IMPL)
    c.verdict("v-1", "1", reviewer="r1", decision="reject",
              findings=["missing empty-file handling"], review_of=a, actor=REV)
    t = c.state().get("1")
    assert t.status == "proposed" and t.repairs == 1 and t.commit == a, \
        "reject must requeue with the rejected commit retained"
    assert t.projection().get("findings"), "projection must carry findings"
    # a fresh ticket in the same pass must still branch from the target
    c.add_ticket("add-2", "2", title="t2", role="implementer", question="Q?",
                 acceptance="true", files=["b.txt"], deps=[], priority=0,
                 actor=MAINT)
    main_tip = git(repo, "rev-parse", "HEAD").stdout.strip()

    r = runner(f)
    ag = FakeAgents()
    r.agents = ag
    import os
    os.environ["CODIC_ROOT"] = str(f.root)  # normally set by Runner.run
    acts = r._schedule_native()
    assert set(acts) == {"1", "2"}, acts
    t1 = c.state().get("1")
    clone1 = worktree.path_for(repo, "1", t1.lease_epoch)
    head1 = git(clone1, "rev-parse", "HEAD").stdout.strip()
    assert head1 == a, "repair clone must start at the rejected commit"
    t2 = c.state().get("2")
    clone2 = worktree.path_for(repo, "2", t2.lease_epoch)
    head2 = git(clone2, "rev-parse", "HEAD").stdout.strip()
    assert head2 == main_tip, "a fresh attempt must branch from the target"
    name = next(n for n, cwd in ag.started if cwd == str(clone1))
    p = ag.prompts[name]
    assert "missing empty-file handling" in p, "repair prompt must carry findings"
    assert a in p, "repair prompt must name the rejected commit"
    assert "continue from it" in p


def t_repair_scope_covers_the_whole_branch(tmp):
    from codic_fleet import worktree
    f, repo = base(tmp)
    # implementation A adds its file plus an out-of-scope sneaky file
    sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "-B", "repairdemo", sha)
    (repo / "a.txt").write_text("A\n")
    (repo / "sneaky.txt").write_text("out of scope\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "A")
    a = git(repo, "rev-parse", "HEAD").stdout.strip()
    # the repair touches only the declared scope
    (repo / "a.txt").write_text("A fixed\n")
    git(repo, "add", "a.txt")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "repair")
    repair = git(repo, "rev-parse", "HEAD").stdout.strip()
    # the repair delta alone is scope-blind: that is the bug
    assert worktree.verify_scope(repo, repair, ["a.txt"]) == [], \
        "single-commit diff should (by design) miss the earlier violation"
    # with the integration base the cumulative violation is caught
    viol = worktree.verify_scope(repo, repair, ["a.txt"], base="main")
    assert viol == ["sneaky.txt"], viol


def t_resource_pass_ignores_ordinary_dead_workers(tmp):
    # T24: the resource pass relaunched every implementing ticket whose
    # session had died, whatever its resources, and crashed with
    # AttributeError on the interactive backend (no raw launch).
    f, repo = base(tmp)
    c = Controller(f)
    c.add_ticket("add-1", "1", title="t1", role="implementer", question="Q?",
                 acceptance="true", files=["a.txt"], deps=[], priority=0,
                 actor=MAINT)
    out = c.claim("c-1", "1", worker="w-1", actor=IMPL, session="w-1")
    r = runner(f)
    r.intents.record("wi-1", kind="worker", ticket="1", session="w-1",
                     cmd=["worker", "1"], cwd="/tmp", env={},
                     lease_epoch=out.result["lease_epoch"])
    recorded: list[str] = []

    class Interactive:  # AgentBackend shape: wraps Herdr agents only
        def live(self, name):
            return False

    class Raw:
        def live(self, name):
            return False

        def launch(self, session, cmd, cwd, env):
            recorded.append(session)

    r.backend = Interactive()
    r._resources()  # must not raise
    r.backend = Raw()
    acts = r._resources()
    assert recorded == [], \
        "an ordinary dead worker is reconciled and re-dispatched by the " \
        "lifecycle path, not relaunched by the resource pass"
    assert acts == []


def t_worker_run_log_lands_in_submission_evidence(tmp):
    # T24: an implementer ran the full gate yet submitted evidence with
    # only `model=... commit=...`; the reviewer could not verify the tip.
    from codic_fleet import agent_worker, worktree
    f, repo = base(tmp)
    c = Controller(f)
    c.add_ticket("add-1", "1", title="t1", role="implementer", question="Q?",
                 acceptance="run the suite and report", files=["a.txt"],
                 deps=[], priority=0, actor=MAINT)
    out = c.claim("c-1", "1", worker="w-1", actor=IMPL, session="s-1")
    epoch = out.result["lease_epoch"]
    clone = worktree.ensure(repo, "1", epoch, "main")
    git(clone, "config", "user.email", "w@e")
    git(clone, "config", "user.name", "w")
    (clone / "a.txt").write_text("B\n")
    (clone / ".codic-evidence.md").write_text(
        "gate: `make test` exit 0\nsuite: 42 passed\ncontainer: devbox-7\n")
    rc, err = agent_worker.finalize_implement(f.root, repo, BIN, "1", epoch,
                                              "w-1", "free", str(clone))
    assert rc == 0, err
    t = c.state().get("1")
    assert t.status == "review_ready", t.status
    art = (f.evidence_dir / t.evidence).read_text()
    assert "# run.md" in art and "42 passed" in art, art
    assert "container: devbox-7" in art, art
    assert f"commit={t.commit}" in art, "the log must sit beside the bound commit"
    # the log is evidence, not source: it must not reach the tree
    files = git(repo, "show", "--name-only", "--format=",
                t.commit).stdout.splitlines()
    assert ".codic-evidence.md" not in files, files


def t_verdict_op_is_unique_per_evidence(tmp):
    # T24: a re-review of the SAME commit after the evidence changed got
    # the old verdict op id; _transact replayed "duplicate of prior op"
    # and the new decision was never journalled.
    f, repo = base(tmp)
    c = Controller(f)
    c.add_ticket("add-1", "1", title="t1", role="implementer", question="Q?",
                 acceptance="true", files=["a.txt"], deps=[], priority=0,
                 actor=MAINT)
    out = c.claim("c-1", "1", worker="w-1", actor=IMPL)
    c.submit("su-1", "1", worker="w-1", lease_epoch=out.result["lease_epoch"],
             commit="c1", evidence="e1", actor=IMPL)
    r = runner(f)
    t = c.state().get("1")
    cmd1 = r._submission_command("review", t, name="rev-1", epoch=1,
                                 env={"model": "rev"})
    op1 = cmd1.split("--op ")[1]
    assert re.fullmatch(r"verdict-1-c1-[0-9a-f]{12}", op1), op1
    # same evidence -> same stable op (idempotent retry stays idempotent)
    assert r._submission_command("review", t, name="rev-1", epoch=1,
                                 env={"model": "rev"}).split("--op ")[1] == op1
    # reject, then resubmit the SAME commit with new evidence: refused
    # (#154). The verdict op key binds (ticket, commit, evidence); it is
    # spent for that revision, and new evidence cannot change a code verdict.
    c.verdict("vd-1", "1", decision="reject", reviewer="rev-1", review_of="c1",
              model_id="rev", findings=["gap"], actor=REV)
    out2 = c.claim("c-2", "1", worker="w-1", actor=IMPL)
    try:
        c.submit("su-2", "1", worker="w-1",
                 lease_epoch=out2.result["lease_epoch"],
                 commit="c1", evidence="e2", actor=IMPL)
        raise AssertionError("evidence-only resubmission accepted")
    except Rejection as why:
        assert "already-rejected" in str(why), why
    # A real repair changes the commit; its verdict op differs from op1.
    c.submit("su-2", "1", worker="w-1",
             lease_epoch=out2.result["lease_epoch"],
             commit="c2", evidence="e2", actor=IMPL)
    t = c.state().get("1")
    cmd2 = r._submission_command("review", t, name="rev-2",
                                 epoch=out2.result["lease_epoch"],
                                 env={"model": "rev"})
    op2 = cmd2.split("--op ")[1]
    assert op2 != op1, \
        f"a new revision must be a new verdict op, both were {op1}"
    # approvals bind the same way
    c.verdict("vd-2", "1", decision="accept", reviewer="rev-2", review_of="c2",
              model_id="rev", findings=[], actor=REV)
    t = c.state().get("1")
    cmda = r._submission_command("approve", t, name="app-1", epoch=t.lease_epoch,
                                 env={"model": "app"})
    assert cmda.split("--op ")[1] == f"approve-1-c2-{t.evidence[:12]}", cmda


if __name__ == "__main__":
    for name, fn in [
        ("merge recovery requires verification evidence", t_merge_recovery_needs_verification),
        ("scope digest binds SPEC contents", t_scope_digest_tracks_spec_contents),
        ("project acceptance rejects wrong commit", t_project_acceptance_wrong_commit_rejected),
        ("SPEC change cancels stale gate", t_spec_change_cancels_stale_gate),
        ("acceptance resources use the window lifecycle", t_acceptance_resource_lifecycle),
        ("long integration does not block scheduling", t_long_integration_does_not_block_scheduling),
        ("long acceptance does not block scheduling", t_long_acceptance_does_not_block_scheduling),
        ("repair clone starts at rejected commit with findings", t_repair_clone_starts_at_rejected_commit_with_findings),
        ("repair scope covers the whole branch", t_repair_scope_covers_the_whole_branch),
        ("resource pass ignores ordinary dead workers", t_resource_pass_ignores_ordinary_dead_workers),
        ("worker run log lands in submission evidence", t_worker_run_log_lands_in_submission_evidence),
        ("verdict op is unique per evidence", t_verdict_op_is_unique_per_evidence),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  {x}")
        sys.exit(1)
    print("ALL PASSED")
