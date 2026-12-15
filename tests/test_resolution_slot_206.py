#!/usr/bin/env python3
"""Resolution submit must release the integrator worker slot (issue #206).

Live failure: the recover path released the integrator's RESOURCES but
never ended the worker SLOT. T44's conflict at 06:55 dispatched
int-t44 (slot + resource); resolution_submit released the resource, the
ticket reviewed, approved and merged - and the reservation (role
integrator, model qwen, provider local) sat active 4 hours later.
usage_from showed 4/4 with 3 live panes; the single-qwen approver route
starved and T09's approval blocked 30 minutes until an operator released
the zombie by hand.

Fixes:
1. _finalize_agents ends the recover-kind slot when the ticket leaves
   integration_conflict (the landed branch), mirroring the scope release.
2. The dead-session sweep covers kind "recover": a dead int-<tid> pane
   releases its slot even when the intent is gone - and the stale
   reservation no longer blocks the recover stage's re-dispatch.
3. doctor's leaked_workers (sweepable) now surfaces recover zombies.

Run: python3 tests/test_resolution_slot_206.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.capacity import usage_from  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}

FAILURES: list[str] = []

CAP = """
[pool]
global = 4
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
[harness]
idle_grace_secs = 0
correction_grace_secs = 0
backend = "mock"
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-206-"))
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
        self.started: dict[str, str] = {}
        self.statuses: dict[str, str] = {}
        self.prompts: dict[str, str] = {}
        self.labels: dict[str, str] = {}

    def start(self, name, kind, cwd, args=None, label=""):
        self.started[name] = str(cwd)
        self.statuses[name] = "working"
        self.labels[name] = label
        return f"%{len(self.started)}"

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        self.prompts[name] = text

    def press_enter(self, name):
        pass

    def stop(self, name):
        self.statuses[name] = "gone"

    def list(self):
        return {n: {"cwd": cwd} for n, cwd in self.started.items()
                if self.statuses.get(n) != "gone"}


class NativeBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return [n for n, s in self.agents.statuses.items() if s != "gone"]

    def live(self, name):
        return self.agents.live(name)

    def terminate(self, name):
        self.agents.stop(name)


def conflicting_repo(repo: Path) -> str:
    (repo / "same.txt").write_text("base\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    (repo / "same.txt").write_text("target\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "target")
    git(repo, "checkout", "-q", "-b", "impl", "HEAD~1")
    (repo / "same.txt").write_text("implementation\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "impl")
    impl = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    return impl


def conflicted(tmp):
    """Ticket driven to integration_conflict with a live resolver pane."""
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    c = Controller(f)
    impl = conflicting_repo(f.repo)
    c.add_ticket("add-T44", "T44", title="t", role="implementer",
                 question="Q?", acceptance="ok", files=["same.txt"], deps=[],
                 actor=MAINT)
    cl = c.claim("cl-T44", "T44", worker="w1", actor=MAINT)
    c.submit("su-T44", "T44", worker="w1",
             lease_epoch=cl.result["lease_epoch"], commit=impl,
             evidence="ev", actor=MAINT)
    c.verdict("vd-T44", "T44", decision="accept", reviewer="rv",
              review_of=impl, findings=["ok"], actor=MAINT)
    c.approve("ap-T44", "T44", decision="accept", approver="ap",
              review_of=impl, findings=["ok"], actor=MAINT)
    c.merge_start("ms-T44", "T44", actor=MAINT)
    head = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    c.integration_conflict("ic-T44", "T44", classification="conflict",
                           reason="merge conflict: same.txt", base=head,
                           conflict_paths=["same.txt"], actor=MAINT)
    ag = Agents()
    r = Runner(c, NativeBackend(ag), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r._recover()
    return f, c, r, ag, impl


def recover_sessions(c):
    return [s for s, res in c.state().reservations.items()
            if res.get("kind") == "recover"]


# -- 1: the leak itself -----------------------------------------------------------

def t_resolution_submit_releases_the_slot(tmp):
    # the live failure: submit -> review -> approve -> merge, and the
    # integrator slot must not outlive the conflict
    f, c, r, ag, impl = conflicted(tmp)
    name = "int-t44"
    assert recover_sessions(c) == [name], "slot held while resolving"
    t = c.state().get("T44")
    # the resolver resolves the conflicted merge in its worktree
    recdir = Path(ag.started[name])
    (recdir / "same.txt").write_text("resolved\n")
    git(recdir, "add", "-A")
    git(recdir, "-c", "user.email=t@e", "-c", "user.name=t",
        "commit", "-qm", "resolved")
    sha = git(recdir, "rev-parse", "HEAD").stdout.strip()
    c.resolve_submit("rs-1", "T44", integrator=name, commit=sha,
                     evidence="ev", actor=MAINT)
    assert c.state().get("T44").status == "review_ready"
    acts = r._finalize_agents()
    assert name in acts, acts
    assert recover_sessions(c) == [], \
        f"resolution_submit leaked the integrator slot: {c.state().reservations}"
    used = usage_from(c.state())
    assert not any(s == name for s in c.state().reservations)


def t_second_conflict_round_also_releases(tmp):
    # int-<tid> is reused across recovery rounds: a stable release op id
    # would dedup the second round's worker_end right back into a leak
    f, c, r, ag, impl = conflicted(tmp)
    name = "int-t44"

    def resolve(tag):
        # the recovery worktree is per-epoch: resolve in the CURRENT one
        recdir = Path(ag.started[name]) if not (
            (f.sessions_dir / "recoveries").exists()) else max(
            (f.sessions_dir / "recoveries").glob("t44-r*"),
            key=lambda p: p.stat().st_mtime)
        (recdir / "same.txt").write_text(f"resolved {tag}\n")
        git(recdir, "add", "-A")
        git(recdir, "-c", "user.email=t@e", "-c", "user.name=t",
            "commit", "-qm", f"resolved {tag}")
        sha = git(recdir, "rev-parse", "HEAD").stdout.strip()
        c.resolve_submit(f"rs-{tag}", "T44", integrator=name, commit=sha,
                         evidence="ev", actor=MAINT)

    resolve("e1")
    r._finalize_agents()
    assert recover_sessions(c) == []
    # the resolved review rejects: the work returns to implementation,
    # runs again, and conflicts on merge a SECOND time under the same
    # session name
    resolved_sha = c.state().get("T44").commit
    c.verdict("vd-r1", "T44", decision="reject", reviewer="rv2",
              review_of=resolved_sha, findings=["bad"], actor=MAINT)
    cl = c.claim("cl-r2", "T44", worker="w2", actor=MAINT, session="w-r2")
    c.submit("su-r2", "T44", worker="w2",
             lease_epoch=cl.result["lease_epoch"], commit=impl,
             evidence="ev2", actor=MAINT)
    c.verdict("vd-r2", "T44", decision="accept", reviewer="rv",
              review_of=impl, findings=["ok"], actor=MAINT)
    c.approve("ap-r2", "T44", decision="accept", approver="ap",
              review_of=impl, findings=["ok"], actor=MAINT)
    c.merge_start("ms-r2", "T44", actor=MAINT)
    head = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    c.integration_conflict("ic-r2", "T44", classification="conflict",
                           reason="merge conflict again", base=head,
                           conflict_paths=["same.txt"], actor=MAINT)
    r._recover()
    assert recover_sessions(c) == [name], "second round holds a slot"
    resolve("e2")
    r._finalize_agents()
    assert recover_sessions(c) == [], \
        f"second round leaked: {c.state().reservations}"


# -- 2: the sweep backstop ----------------------------------------------------------

def t_dead_recover_session_swept(tmp):
    # the pane dies mid-recovery: the slot must not outlive it, and the
    # stale reservation must not block the recover stage's re-dispatch
    f, c, r, ag, impl = conflicted(tmp)
    name = "int-t44"
    ag.statuses[name] = "gone"
    reconcile(c, r.backend)
    reconcile(c, r.backend)   # #198: two observations confirm the loss
    assert recover_sessions(c) == [], \
        f"dead recover session leaked: {c.state().reservations}"
    assert r._recover() == ["T44"], "re-dispatch proceeds after the sweep"
    assert recover_sessions(c) == [name]


# -- 3: the doctor invariant ----------------------------------------------------------

def t_doctor_reports_recover_zombie(tmp):
    import contextlib
    import io
    import json
    from types import SimpleNamespace
    from codic_fleet.cli import cmd_doctor
    f, c, r, ag, impl = conflicted(tmp)
    name = "int-t44"
    ag.statuses[name] = "gone"
    # the intent is gone (retired by an older build); only the
    # reservation survives - exactly the 4-hour zombie
    op = str(r.intents.by_session()[name].get("op_id") or "")
    r.intents.remove(op)
    f.sessions_dir.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cmd_doctor(f, SimpleNamespace(lease_ttl=3600, now=None))
    assert rc == 0, buf.getvalue()
    leaked = json.loads(buf.getvalue()).get("leaked_workers")
    assert leaked and leaked[0]["session"] == name \
        and leaked[0]["kind"] == "recover", leaked


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
