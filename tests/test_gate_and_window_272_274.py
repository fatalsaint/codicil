#!/usr/bin/env python3
"""Scope-policy consistency at submission (#272), stale gate handling
(#273), and window force-close workload termination (#274).

#272: [scope] enforce=false must mean the same thing at the native
submission path as at integration: an empty declared file list is
coordination metadata, not a deny-all fence; protected globs stay
enforced in every mode.

#273: a gate whose objective scope moved is administratively invalid. It
must not be dispatched (no device window, no integrator attempt), and its
corrective proposals must not be applied - only substantive rejections
generate corrective planning.

#274: force-closing a window must terminate the owning session (pane +
the project's abort hook) before the ledger close, so the release path
verifies restoration of a device whose workload was told to stop; a
resource whose restoration cannot be verified stays fenced with a visible
decision.

Run: python3 tests/test_gate_and_window_272_274.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic_fleet  # noqa: E402
from codic import objectives as obj_mod  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.agent_worker import scope_violations  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "t"}
INTEG = {"role": "integrator", "id": "i"}
BIN = str(REPO / "bin" / "codic")
FAILURES: list[str] = []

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
[roles.implementer]
models = ["free"]
[roles.integrator]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
[qualification]
required = false
[harness]
device_resource = "dev0"
abort_command = "sh -c 'echo $CODIC_ABORT_SESSION >> ABORTMARK'"
[resources.dev0]
exclusive = true
window_scoped = true
recovery_deadline_secs = 30
[resources.dev0.hooks]
restore = ["sh -c 'test ! -f FAILFLAG'"]
"""

MILESTONE = """
[[objective]]
id = "m1"
title = "Milestone one"
tickets = ["T1"]
kind = "milestone"
acceptance = ["true"]
role = "integrator"
"""


class FakeBackend:
    name = "mock"

    def __init__(self, sessions_dir: Path):
        self.sessions_dir = sessions_dir
        self.terminated: list[str] = []

    def list_sessions(self):
        return []

    def live(self, name):
        return False

    def terminate(self, name):
        self.terminated.append(name)

    def launch(self, session, cmd, cwd, env):
        pass


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-gw2724-"))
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


# -- #272: scope policy at submission ---------------------------------------
def _scope_repo(tmp: Path) -> tuple[Codic, str, str]:
    f = Codic(tmp / ".codic")
    f.ensure()
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    base = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    (f.repo / "src").mkdir()
    (f.repo / "src" / "x.py").write_text("x = 1\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "work")
    sha = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    return f, base, sha


def t_scope_enforce_off_undeclared_ok(tmp):
    f, base, sha = _scope_repo(tmp)
    f.policy_path.write_text('[scope]\nenforce = false\nprotected = ["SECURE.md"]\n')
    assert scope_violations(f.root, f.repo, sha, [], base=base) == [], \
        "enforce=false: an empty declared list must not deny everything"
    assert scope_violations(f.root, f.repo, sha, ["src/x.py"], base=base) == []


def t_scope_protected_enforced_always(tmp):
    f, base, _sha = _scope_repo(tmp)
    (f.repo / "SECURE.md").write_text("crown jewels\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "touch-secure")
    sha = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    f.policy_path.write_text('[scope]\nenforce = false\nprotected = ["SECURE.md"]\n')
    assert scope_violations(f.root, f.repo, sha, [], base=base) == ["SECURE.md"], \
        "protected globs are boundaries in every mode"


def t_scope_enforce_on_keeps_deny_all(tmp):
    f, base, sha = _scope_repo(tmp)
    f.policy_path.write_text('[scope]\nenforce = true\n')
    assert scope_violations(f.root, f.repo, sha, [], base=base) == ["src/x.py"], \
        "enforced mode keeps the declared-list fence"


# -- #273: stale gates -------------------------------------------------------
def _gate_rig(tmp: Path):
    f = Codic(tmp / ".codic")
    f.ensure()
    (f.repo / "product.py").write_text("print('ok')\n")
    (f.repo / "SPEC.md").write_text("# Spec\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "seed")
    f.capacity_path.write_text(CAP)
    f.policy_path.write_text('[amendment]\nauto = "all"\nscope_files = ["*"]\n')
    f.objectives_path.write_text(MILESTONE)
    c = Controller(f)
    codic_fleet.install(c)
    return f, c


def _gate_ticket(c, f, tid, digest):
    c.add_ticket(f"add-{tid}", tid, title=f"Accept m1", role="integrator",
                 question="cohesive?", acceptance="independent evidence",
                 files=[], deps=["T1"], priority=0, actor=MAINT, objective="m1",
                 kind="acceptance", gate_for="m1", scope_digest=digest,
                 spec=str(f.repo / "SPEC.md"), commands=["true"], attempt=1)


def t_stale_gate_not_dispatched(tmp):
    f, c = _gate_rig(tmp)
    r = Runner(c, FakeBackend(tmp / "sessions"), cwd=str(f.root), bin_path=BIN)
    c.add_ticket("add-T1", "T1", title="t", role="implementer", question="Q?",
                 acceptance="true", files=["product.py"], deps=[], priority=0,
                 actor=MAINT, objective="m1")
    _gate_ticket(c, f, "gate-m1-1", "stale-digest")
    t = c.state().tickets["gate-m1-1"]
    assert r._prepare_acceptance(t, 1, 1, "gate-m1-1") is False, \
        "a stale gate must not be prepared: no device window, no attempt"
    assert c.state().tickets["gate-m1-1"].status == "cancelled", \
        "the stale gate must be cancelled so a fresh one can be created"


def t_stale_rejection_applies_no_corrective(tmp):
    f, c = _gate_rig(tmp)
    c.add_ticket("add-T1", "T1", title="t", role="implementer", question="Q?",
                 acceptance="true", files=["product.py"], deps=[], priority=0,
                 actor=MAINT, objective="m1")
    cl = c.claim("c-T1", "T1", worker="w1", actor=IMPL, session="w-T1")
    ep = cl.result["lease_epoch"]
    c.submit("s-T1", "T1", worker="w1", lease_epoch=ep, commit="c1",
             evidence="ev", actor=IMPL)
    c.verdict("v-T1", "T1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", model_id="free", actor=IMPL)
    c.approve("a-T1", "T1", approver="a1", decision="accept", findings=[],
              review_of="c1", model_id="free", actor=IMPL)
    c.merge_start("ms-T1", "T1", actor=MAINT)
    c.merge_complete("mc-T1", "T1", merge_commit="c1", actor=MAINT)
    state = c.state()
    obj = next(o for o in obj_mod.load(f.objectives_path) if o.id == "m1")
    digest = obj_mod.scope_digest(state, obj, {o.id: o for o in
                                               obj_mod.discover(state, [obj])})
    _gate_ticket(c, f, "gate-m1-1", digest)
    # the objective scope moves after the gate was created
    c.add_ticket("add-T2", "T2", title="late", role="implementer",
                 question="Q?", acceptance="true", files=["product.py"],
                 deps=[], priority=0, actor=MAINT, objective="m1")
    cl = c.claim("c-g", "gate-m1-1", worker="i1", actor=INTEG, session="gate-m1-1")
    gep = cl.result["lease_epoch"]
    corr = tmp / "corr.json"
    corr.write_text(json.dumps({"add": [{"id": "T9", "title": "cohesion repair",
                                         "role": "implementer", "question": "fix",
                                         "acceptance": "true",
                                         "files": ["product.py"], "deps": [],
                                         "priority": 0, "objective": "m1"}]}))
    ev = tmp / "ev.md"
    ev.write_text("assessment evidence\n")
    p = subprocess.run([sys.executable, BIN, "--codic", str(f.root), "accept",
                        "gate-m1-1", "--worker", "i1", "--epoch", str(gep),
                        "--decision", "reject", "--commit", "c1",
                        "--reason", "engineered gap", "--evidence-file", str(ev),
                        "--corrective-file", str(corr), "--role", "integrator"],
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, f"{p.stdout} {p.stderr}"
    assert '"stale": true' in p.stdout, f"decide must report staleness: {p.stdout}"
    st = c.state()
    assert st.tickets["gate-m1-1"].status == "cancelled"
    assert "T9" not in st.tickets, \
        "a stale (administratively invalidated) rejection must not apply " \
        "corrective proposals"


def t_substantive_rejection_still_applies_corrective(tmp):
    f, c = _gate_rig(tmp)
    c.add_ticket("add-T1", "T1", title="t", role="implementer", question="Q?",
                 acceptance="true", files=["product.py"], deps=[], priority=0,
                 actor=MAINT, objective="m1")
    cl = c.claim("c-T1", "T1", worker="w1", actor=IMPL, session="w-T1")
    ep = cl.result["lease_epoch"]
    c.submit("s-T1", "T1", worker="w1", lease_epoch=ep, commit="c1",
             evidence="ev", actor=IMPL)
    c.verdict("v-T1", "T1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", model_id="free", actor=IMPL)
    c.approve("a-T1", "T1", approver="a1", decision="accept", findings=[],
              review_of="c1", model_id="free", actor=IMPL)
    c.merge_start("ms-T1", "T1", actor=MAINT)
    c.merge_complete("mc-T1", "T1", merge_commit="c1", actor=MAINT)
    state = c.state()
    obj = next(o for o in obj_mod.load(f.objectives_path) if o.id == "m1")
    digest = obj_mod.scope_digest(state, obj, {o.id: o for o in
                                               obj_mod.discover(state, [obj])})
    _gate_ticket(c, f, "gate-m1-1", digest)
    cl = c.claim("c-g", "gate-m1-1", worker="i1", actor=INTEG, session="gate-m1-1")
    gep = cl.result["lease_epoch"]
    corr = tmp / "corr.json"
    corr.write_text(json.dumps({"add": [{"id": "T9", "title": "cohesion repair",
                                         "role": "implementer", "question": "fix",
                                         "acceptance": "true",
                                         "files": ["product.py"], "deps": [],
                                         "priority": 0, "objective": "m1"}]}))
    ev = tmp / "ev.md"
    ev.write_text("assessment evidence\n")
    p = subprocess.run([sys.executable, BIN, "--codic", str(f.root), "accept",
                        "gate-m1-1", "--worker", "i1", "--epoch", str(gep),
                        "--decision", "reject", "--commit", "c1",
                        "--reason", "real engineering gap",
                        "--evidence-file", str(ev),
                        "--corrective-file", str(corr), "--role", "integrator"],
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, f"{p.stdout} {p.stderr}"
    assert "T9" in c.state().tickets, \
        "a substantive rejection must still generate corrective planning"


# -- #274: window force-close terminates the owner ---------------------------
def _win_rig(tmp: Path):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(
        CAP.replace("ABORTMARK", str(tmp / "abort.log"))
           .replace("FAILFLAG", str(tmp / "fail.flag")))
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    codic_fleet.install(c)
    be = FakeBackend(tmp / "sessions")
    r = Runner(c, be, cwd=str(f.root), bin_path=BIN)
    return f, c, r, be


def _open_window(c, tid="T9"):
    c.add_ticket(f"add-{tid}", tid, title="dev", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 requires_device=True, actor=MAINT)
    ep = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", session=f"w-{tid}",
                 actor=IMPL).result["lease_epoch"]
    c.window_open(f"wo-{tid}", tid, resource="dev0", worker=f"w-{tid}",
                  lease_epoch=ep, actor=IMPL)
    return ep


def t_force_close_terminates_owner_before_release(tmp):
    f, c, r, be = _win_rig(tmp)
    ep = _open_window(c)
    mark = tmp / "abort.log"
    assert not mark.exists()
    c.attempt_fail("af-1", "T9", worker="w-T9", lease_epoch=ep,
                   reason="lost", actor=IMPL)
    reconcile(c, be, supervisor=r.sup)
    assert "w-T9" in be.terminated, \
        "force-close must terminate the owning session, not just the ledger"
    assert mark.exists() and "w-T9" in mark.read_text(), \
        "the project's abort hook must run so the host workload is stopped"
    st = c.state()
    led = st.resource_ledger["dev0"]
    assert not led.get("windows"), "window must be closed"
    assert led["phase"] in ("draining", "free"), \
        "release must route through verified restoration, not straight to free"


def t_unverified_restoration_fences_with_decision(tmp):
    f, c, r, be = _win_rig(tmp)
    ep = _open_window(c)
    (tmp / "fail.flag").write_text("x")   # restore hook fails
    c.attempt_fail("af-1", "T9", worker="w-T9", lease_epoch=ep,
                   reason="lost", actor=IMPL)
    deadline = time.monotonic() + 30
    phase = ""
    while time.monotonic() < deadline:
        r._resources()
        reconcile(c, be, supervisor=r.sup)
        phase = c.state().resource_ledger["dev0"]["phase"]
        if phase == "quarantined":
            break
        time.sleep(0.05)
    assert phase == "quarantined", \
        f"failed restoration must keep the resource fenced, got {phase}"
    dec = c.state().decisions.get("resource-quarantine:dev0")
    assert dec and dec.get("status") == "open", \
        "an unverifiable restoration must be a visible decision naming the resource"


def t_protocol_fail_terminates_window_owner_first(tmp):
    f, c, r, be = _win_rig(tmp)
    ep = _open_window(c)
    r.intents.record("i-T9", kind="worker", ticket="T9", session="w-T9",
                     cmd=[], cwd="", env={"model": "free", "worker": "w-T9"},
                     lease_epoch=ep)
    mark = tmp / "abort.log"
    t = c.state().tickets["T9"]
    r._protocol_fail("w-T9", r.intents.by_session()["w-T9"], t, "test death")
    assert mark.exists() and "w-T9" in mark.read_text(), \
        "an attempt dying with a window open must stop its host workload " \
        "before the failure transition lands"


if __name__ == "__main__":
    for fn in [t_scope_enforce_off_undeclared_ok,
               t_scope_protected_enforced_always,
               t_scope_enforce_on_keeps_deny_all,
               t_stale_gate_not_dispatched,
               t_stale_rejection_applies_no_corrective,
               t_substantive_rejection_still_applies_corrective,
               t_force_close_terminates_owner_before_release,
               t_unverified_restoration_fences_with_decision,
               t_protocol_fail_terminates_window_owner_first]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
