#!/usr/bin/env python3
"""Live recovery resolvers must survive reconciliation; failed resource
verification must not wedge a lane (issues #278 and #279).

#278: the reconciler classified every live session by kind. review/approve,
scope and implementing had busy branches; recover had none, so a live
integration resolver fell into the generic stale sweep: pane closed and
worker.end on every tick. Pane close does not stop a server-hosted agent,
so the survivor kept working while _recover dispatched a duplicate
resolver against it, every tick. A legitimate recover session (ticket in
integration_conflict, resolver and epoch matching the journal claim) is
busy; a superseded or settled one is terminated through the pane AND the
project abort hook, and dispatch never races a live or unconfirmed
resolver with a second claim.

#279: a failed quarantine re-verification deduped forever. The reconciler's
quarantine op id was scoped by the ledger gen, which resource.verify and
resource.recover never bumped, so the second failed round emitted no
event and the phase stayed draining with the failed supervisor attached.
The blockers decision auto-resolved as "condition cleared" the moment the
phase left quarantined, and `codic resource resume` on the stuck draining
resource cleared only the admission flag. Each verify/recover round is a
new gen round; the quarantine decision stays open until verified
resource.free; resume on a draining, unverified resource runs verified
recovery instead of reporting a no-op success.

Run: python3 tests/test_recovery_and_reverify_278_279.py
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import blockers  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import runner as runner_mod  # noqa: E402
from codic_fleet.cli import cmd_resource  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
FAILURES: list[str] = []


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-278279-"))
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


# ---------------------------------------------------------------------------
# #278 rig: a terminative herdr-like backend (pane close really removes the
# tracked session, as HerdrBackend does; the no-op terminate doubles in
# older suites masked this bug).
# ---------------------------------------------------------------------------

class Agents:
    def __init__(self):
        self.started: dict[str, str] = {}
        self.starts: list[str] = []
        self.statuses: dict[str, str] = {}
        self.prompts: dict[str, str] = {}

    def start(self, name, kind, cwd, args=None, label=""):
        self.started[name] = str(cwd)
        self.starts.append(name)
        self.statuses[name] = "working"
        return f"%{len(self.starts)}"

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return name in self.started and self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        self.prompts[name] = text

    def press_enter(self, name):
        pass

    def stop(self, name):
        self.statuses[name] = "gone"


class Backend:
    """list_sessions returns TRACKED names (pane gone != untracked), live()
    probes the process, terminate() closes the pane and untracks."""

    name = "herdr"

    def __init__(self, agents):
        self.agents = agents
        self.terminated: list[str] = []

    def available(self):
        return True

    def list_sessions(self):
        return sorted(self.agents.started)

    def live(self, name):
        return self.agents.live(name)

    def terminate(self, name):
        self.terminated.append(name)
        self.agents.stop(name)
        self.agents.started.pop(name, None)


def _recover_cap(tmp: Path, abort_log: Path) -> str:
    return f"""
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
backend = "herdr"
abort_command = "echo $CODIC_ABORT_SESSION >> {abort_log}"
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def _conflicting_repo(repo: Path) -> str:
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


def recover_rig(tmp: Path):
    abort_log = tmp / "aborts.log"
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(_recover_cap(tmp, abort_log))
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    c = Controller(f)
    impl = _conflicting_repo(f.repo)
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
    be = Backend(ag)
    r = Runner(c, be, cwd=str(f.repo), bin_path=str(REPO / "bin" / "codic"))
    assert r._recover() == ["T44"], "rig must dispatch one resolver"
    return f, c, r, be, ag, abort_log


def aborted(log: Path):
    try:
        return log.read_text().split()
    except OSError:
        return []


def t_live_recover_is_busy_not_terminated(tmp):
    f, c, r, be, ag, log = recover_rig(tmp)
    name = "int-t44"
    epoch0 = c.state().get("T44").integration["resolve_epoch"]
    for _ in range(3):
        rep = reconcile(c, be, supervisor=r.sup)
        assert name in rep["busy"], rep
        assert name not in rep["stale_terminated"], rep
    assert be.terminated == [], \
        f"a legitimate resolver must never be pane-closed: {be.terminated}"
    assert aborted(log) == [], "no abort hook may fire on a live resolver"
    assert ag.live(name), "the resolver session must still be running"
    assert name in c.state().reservations, "the resolver slot stays held"
    assert c.state().get("T44").integration["resolve_epoch"] == epoch0
    # and dispatch agrees: no duplicate claim against the live resolver
    assert r._recover() == [], "no second resolver may be dispatched"
    assert ag.starts.count(name) == 1, \
        f"duplicate resolver dispatched: {ag.starts}"
    assert c.state().get("T44").integration["resolve_epoch"] == epoch0


def t_live_recover_survives_runner_restart(tmp):
    f, c, r, be, ag, log = recover_rig(tmp)
    name = "int-t44"
    epoch0 = c.state().get("T44").integration["resolve_epoch"]
    # full restart: fresh controller + runner over the same journal,
    # intents and tracked panes
    c2 = Controller(f)
    r2 = Runner(c2, be, cwd=str(f.repo), bin_path=str(REPO / "bin" / "codic"))
    rep = reconcile(c2, be, supervisor=r2.sup)
    assert name in rep["busy"], rep
    assert be.terminated == [] and aborted(log) == []
    assert r2._recover() == [], "a restarted runner must not re-dispatch"
    assert ag.starts.count(name) == 1
    assert c2.state().get("T44").integration["resolve_epoch"] == epoch0


def t_superseded_recover_terminated_with_abort(tmp):
    f, c, r, be, ag, log = recover_rig(tmp)
    name = "int-t44"
    # a re-claim supersedes the epoch: the old session is now stale and
    # must be stopped everywhere it exists (pane + server abort hook)
    integ = c.state().get("T44").integration
    c.recover_claim(f"rc-t44-{int(integ['resolve_epoch']) + 1}", "T44",
                    integrator=name, actor=MAINT)
    rep = reconcile(c, be, supervisor=r.sup)
    assert name in rep["stale_terminated"], rep
    assert be.terminated == [name], "stale resolver pane must be closed"
    assert aborted(log) == [name], \
        f"the abort hook must reach the server session: {aborted(log)}"
    assert not ag.live(name)


def t_settled_recover_pane_closed_with_abort(tmp):
    f, c, r, be, ag, log = recover_rig(tmp)
    name = "int-t44"
    # resolution lands: the ticket leaves integration_conflict while the
    # pane tracking remains but the process is gone (settled sweep)
    c.resolve_submit("rs-1", "T44", integrator=name, commit="a" * 40,
                     evidence="ev", actor=MAINT)
    ag.statuses[name] = "gone"
    rep = reconcile(c, be, supervisor=r.sup)
    assert name in rep["settled"], rep
    assert be.terminated == [name], "settled recover pane must be closed"
    assert aborted(log) == [name], \
        "a settled recover session must still be aborted server-side"


def t_unconfirmed_dead_recover_blocks_redispatch(tmp):
    # pane liveness says dead but the sweep has not confirmed the loss
    # (first observation): dispatch must wait, not race a survivor.
    f, c, r, be, ag, log = recover_rig(tmp)
    name = "int-t44"
    epoch0 = c.state().get("T44").integration["resolve_epoch"]
    ag.statuses[name] = "gone"
    r.intents.by_session()  # intent on disk, as a crashed runner left it
    assert r._recover() == [], \
        "an unconfirmed-dead resolver (reservation + intent) blocks re-dispatch"
    assert c.state().get("T44").integration["resolve_epoch"] == epoch0
    # two reconciliations confirm the loss and release the slot; only
    # then may the next resolver dispatch
    reconcile(c, be, supervisor=r.sup)
    reconcile(c, be, supervisor=r.sup)
    assert name not in c.state().reservations, \
        "the confirmed-dead resolver slot must be swept"
    assert r._recover() == ["T44"], "re-dispatch proceeds after the sweep"
    assert c.state().get("T44").integration["resolve_epoch"] == epoch0 + 1


# ---------------------------------------------------------------------------
# #279 rig: quarantine re-verification with a flaky restore hook.
# ---------------------------------------------------------------------------

HOOK = "import os,sys; sys.exit(1 if os.path.exists(sys.argv[1]) else 0)"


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


def res_rig(tmp: Path):
    hook = tmp / "hook.py"
    hook.write_text(HOOK)
    fail = tmp / "fail"
    fail.write_text("contended")
    hookline = f"{sys.executable} {hook} {fail}"
    cap = f"""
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
[integration]
branch = "main"
gates = []
timeout_secs = 30

[resources.gpu0]
exclusive = true
recovery_deadline_secs = 30

[resources.gpu0.hooks]
restore = [{hookline!r}]
"""
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(cap)
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    r = Runner(c, FakeBackend(), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, fail


def settle(c, r, want, seconds=30.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        reconcile(c, FakeBackend(), supervisor=r.sup)
        phase = c.state().resource_ledger.get("gpu0", {}).get("phase")
        if phase == want:
            return phase
        time.sleep(0.05)
    return c.state().resource_ledger.get("gpu0", {}).get("phase")


def read_notes(f):
    try:
        return json.loads((f.state / "lifecycle" / "quarverify.json").read_text())
    except (OSError, ValueError):
        return {}


def compute_decisions(c):
    return blockers.compute(c.state(), capacity=c.capacity, policy=c.policy,
                            laws_list=[], objectives_declared={})


def t_second_failed_verify_requarantines(tmp):
    orig = runner_mod._QUAR_VERIFY_BACKOFF
    runner_mod._QUAR_VERIFY_BACKOFF = [0, 0, 0, 0, 0]
    try:
        f, c, r, fail = res_rig(tmp)
        c.resource_quarantine("rq-1", "gpu0", reason="restore failed",
                              actor=MAINT)
        gen0 = int(c.state().resource_ledger["gpu0"].get("gen", 0))
        for round_no in (1, 2, 3):
            acts = r._resources()
            assert "quar-verify:gpu0" in acts, (round_no, acts)
            phase = settle(c, r, "quarantined")
            assert phase == "quarantined", \
                f"failed round {round_no} must re-quarantine, got {phase}"
            e = c.state().resource_ledger["gpu0"]
            assert e.get("sup") in (None, ""), \
                f"failed round {round_no} leaves a stale supervisor: {e}"
        gen1 = int(c.state().resource_ledger["gpu0"].get("gen", 0))
        assert gen1 > gen0, "each verify round is a new gen round (#279)"
        assert read_notes(f).get("gpu0", {}).get("count") == 3
        # the cause clears: the next round verifies and frees
        fail.unlink()
        assert "quar-verify:gpu0" in r._resources()
        assert settle(c, r, "free") == "free", \
            "a clean verification after repeated failures must free the lane"
    finally:
        runner_mod._QUAR_VERIFY_BACKOFF = orig


def t_quarantine_decision_open_until_verified_free(tmp):
    orig = runner_mod._QUAR_VERIFY_BACKOFF
    runner_mod._QUAR_VERIFY_BACKOFF = [0, 0, 0]
    try:
        f, c, r, fail = res_rig(tmp)
        c.resource_quarantine("rq-1", "gpu0", reason="restore failed",
                              actor=MAINT)
        blockers.sync(c, compute_decisions(c), actor=MAINT)
        open_ids = [d for d, rec in c.state().decisions.items()
                    if rec.get("status") == "open"
                    and rec.get("kind") == "resource_quarantine"]
        assert open_ids, "quarantine must open a human decision"
        # a verification round starts: phase leaves quarantined, but the
        # restoration is unverified - the decision must NOT auto-resolve
        assert "quar-verify:gpu0" in r._resources()
        e = c.state().resource_ledger["gpu0"]
        assert e["phase"] == "draining" and e.get("verify"), e
        cond = [d for d in compute_decisions(c)
                if d["kind"] == "resource_quarantine"]
        assert cond, "the quarantine condition persists while verifying"
        blockers.sync(c, compute_decisions(c), actor=MAINT)
        still_open = [d for d in cond if c.state().decisions.get(d["id"], {})
                      .get("status") == "open"]
        assert still_open, "sync must not clear the decision mid-verification"
        # the round fails: back to quarantined, decision still open
        assert settle(c, r, "quarantined") == "quarantined"
        blockers.sync(c, compute_decisions(c), actor=MAINT)
        assert any(rec.get("status") == "open"
                   for rec in c.state().decisions.values()
                   if rec.get("kind") == "resource_quarantine"), \
            "a failed verification keeps the human decision open"
        # verified restoration is the only thing that clears it
        fail.unlink()
        assert "quar-verify:gpu0" in r._resources()
        assert settle(c, r, "free") == "free"
        blockers.sync(c, compute_decisions(c), actor=MAINT)
        assert not [d for d in compute_decisions(c)
                    if d["kind"] == "resource_quarantine"]
        assert not any(rec.get("status") == "open"
                       for rec in c.state().decisions.values()
                       if rec.get("kind") == "resource_quarantine"), \
            "verified free clears the quarantine decision"
        note = c.state().decisions.get("resource-quarantine:gpu0")
        assert note is None or note.get("status") == "resolved", note
    finally:
        runner_mod._QUAR_VERIFY_BACKOFF = orig


def t_resume_on_draining_failed_sup_runs_verified_recovery(tmp):
    orig = runner_mod._QUAR_VERIFY_BACKOFF
    runner_mod._QUAR_VERIFY_BACKOFF = [0, 0, 0]
    try:
        f, c, r, fail = res_rig(tmp)
        c.resource_quarantine("rq-1", "gpu0", reason="restore failed",
                              actor=MAINT)
        # start a verification round by hand and let its hook fail, but do
        # NOT reconcile it yet: the ledger is draining+verify with a dead,
        # failed supervisor - the exact stuck shape from #279.
        from codic.fs import now_utc  # noqa: E402
        from datetime import timedelta  # noqa: E402
        from codic.controller import _fmt, _parse  # noqa: E402
        deadline = _fmt(_parse(now_utc()) + timedelta(seconds=30))
        c.resource_verify("rqv-manual-1", "gpu0", session="sup-gpu0-verify",
                          deadline=deadline, actor=MAINT)
        hooks = (c.capacity.resource_hooks("gpu0").get("restore") or []) + \
            (c.capacity.resource_hooks("gpu0").get("health") or [])
        r.sup.launch("sup-gpu0-verify", hooks, timeout=30)
        for _ in range(200):
            if r.sup.result("sup-gpu0-verify") is not None and \
                    not r.sup.live("sup-gpu0-verify"):
                break
            time.sleep(0.05)
        e = c.state().resource_ledger["gpu0"]
        assert e["phase"] == "draining" and e.get("verify") and e.get("sup"), e
        # the supported recovery command must start verified restoration,
        # not report a flag-clearing success over an unverified lane
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cmd_resource(f, SimpleNamespace(
                action="resume", name="gpu0", op_id="resume-op-1"))
        assert rc == 0, buf.getvalue()
        out = json.loads(buf.getvalue())
        assert out.get("verification") == "started", out
        e = c.state().resource_ledger["gpu0"]
        assert e["phase"] == "draining" and e.get("verify"), e
        assert e.get("sup") not in (None, "", "sup-gpu0-verify"), \
            f"a fresh recovery supervisor must be attached: {e}"
        # still failing: reconciliation re-quarantines instead of wedging
        assert settle(c, r, "quarantined") == "quarantined"
        # cause clears: resume from quarantined verifies and frees
        fail.unlink()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cmd_resource(f, SimpleNamespace(
                action="resume", name="gpu0", op_id="resume-op-2"))
        assert rc == 0, buf.getvalue()
        assert settle(c, r, "free") == "free"
    finally:
        runner_mod._QUAR_VERIFY_BACKOFF = orig


def t_resume_while_verify_running_reports_in_progress(tmp):
    f, c, r, fail = res_rig(tmp)
    c.resource_quarantine("rq-1", "gpu0", reason="restore failed",
                          actor=MAINT)
    from codic.fs import now_utc  # noqa: E402
    from datetime import timedelta  # noqa: E402
    from codic.controller import _fmt, _parse  # noqa: E402
    deadline = _fmt(_parse(now_utc()) + timedelta(seconds=60))
    c.resource_verify("rqv-manual-1", "gpu0", session="sup-gpu0-verify",
                      deadline=deadline, actor=MAINT)
    r.sup.launch("sup-gpu0-verify", ["sleep 30"], timeout=60)
    try:
        sup0 = c.state().resource_ledger["gpu0"].get("sup")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cmd_resource(f, SimpleNamespace(
                action="resume", name="gpu0", op_id="resume-op-1"))
        assert rc == 0, buf.getvalue()
        out = json.loads(buf.getvalue())
        assert "running" in str(out.get("verification", "")), out
        e = c.state().resource_ledger["gpu0"]
        assert e.get("sup") == sup0 and e["phase"] == "draining", e
    finally:
        r.sup.terminate("sup-gpu0-verify")


def t_failed_verify_survives_runner_restart(tmp):
    orig = runner_mod._QUAR_VERIFY_BACKOFF
    runner_mod._QUAR_VERIFY_BACKOFF = [0, 0, 0]
    try:
        f, c, r, fail = res_rig(tmp)
        c.resource_quarantine("rq-1", "gpu0", reason="restore failed",
                              actor=MAINT)
        assert "quar-verify:gpu0" in r._resources()
        # restart before the failed result is reconciled (the result file
        # and the draining ledger both survive on disk)
        for _ in range(200):
            if r.sup.result("sup-gpu0-verify") is not None and \
                    not r.sup.live("sup-gpu0-verify"):
                break
            time.sleep(0.05)
        c2 = Controller(f)
        r2 = Runner(c2, FakeBackend(), cwd=str(f.repo),
                    bin_path=str(REPO / "bin" / "codic"))
        phase = settle(c2, r2, "quarantined")
        assert phase == "quarantined", \
            f"a restarted runner must fence the failed round, got {phase}"
        # and the backoff schedule survived the restart: round two runs
        # only through the new runner's _resources, then frees cleanly
        fail.unlink()
        assert "quar-verify:gpu0" in r2._resources()
        assert settle(c2, r2, "free") == "free"
    finally:
        runner_mod._QUAR_VERIFY_BACKOFF = orig


if __name__ == "__main__":
    for fn in [
        t_live_recover_is_busy_not_terminated,
        t_live_recover_survives_runner_restart,
        t_superseded_recover_terminated_with_abort,
        t_settled_recover_pane_closed_with_abort,
        t_unconfirmed_dead_recover_blocks_redispatch,
        t_second_failed_verify_requarantines,
        t_quarantine_decision_open_until_verified_free,
        t_resume_on_draining_failed_sup_runs_verified_recovery,
        t_resume_while_verify_running_reports_in_progress,
        t_failed_verify_survives_runner_restart,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
