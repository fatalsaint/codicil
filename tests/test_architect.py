#!/usr/bin/env python3
"""Architect scoping stage (issue #162).

Between the booter's generic tickets and the implementer sits an
opportunistic, short-lived architect: one ticket per run, session ends when
the ticket is scoped, lowest priority (only capacity nothing else claimed).
The contract is untouched; guidance is advice bound to the contract digest,
and an amendment re-opens the ticket for scoping.

Run: python3 tests/test_architect.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import contracts  # noqa: E402
from codic.controller import Controller, Rejection, _fmt, _parse  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.fs import now_utc  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}

_BASE = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
agent_model = "local/cheap"
[models.arc]
family = "af"
provider = "p"
cost = "free"
agent_model = "local/arc"
[roles.implementer]
models = ["cheap"]
[roles.reviewer]
models = ["arc"]
independent_of = ["implementer"]
[roles.approver]
models = ["arc"]
independent_of = ["implementer", "reviewer"]
[roles.integrator]
models = ["arc"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""
CAP = _BASE + """
[roles.architect]
models = ["arc"]
[qualification]
required = false
"""
CAP_OFF = _BASE.replace('quota = "available"', 'quota = "available"', 1)
CAP_UNUSABLE = _BASE.replace("available = true", "available = false")


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-arch-"))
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


class FakeAgents:
    def __init__(self, **statuses):
        self.statuses = dict(statuses)
        self.cwds: dict[str, str] = {}
        self.panes: dict[str, str] = {}   # pane_id -> cwd; panes OUTLIVE
        self.closed_panes: list[str] = []  # agents unless closed (#192)
        self.prompts: list[tuple[str, str]] = []
        self.stopped: list[str] = []
        self.started: list[tuple[str, str, str, str]] = []

    def start(self, name, kind, cwd, args=None, label=""):
        self.started.append((name, kind, str(cwd), label))
        self.statuses[name] = "working"
        self.cwds[name] = str(cwd)
        self.panes[f"pane-{name}"] = str(cwd)
        return f"%{len(self.started)}"

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        self.prompts.append((name, text))

    def press_enter(self, name):
        pass

    def stop(self, name):
        self.stopped.append(name)
        self.statuses[name] = "gone"

    def list(self):
        return {n: {"cwd": self.cwds.get(n, "")}
                for n, s in self.statuses.items() if s != "gone"}

    def panes_with_cwd(self, prefix):
        return [p for p, cwd in self.panes.items() if cwd.startswith(prefix)]

    def close_pane(self, pane):
        self.closed_panes.append(pane)
        self.panes.pop(pane, None)


class FakeBackend:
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


def rig(tmp, cap=CAP, **statuses):
    # production layout: .codic lives INSIDE the checkout, so f.repo is
    # the clone the scope stage (issue #169) copies from
    repo = tmp / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    f = Codic(repo / ".codic")
    f.ensure()
    f.capacity_path.write_text(cap)
    c = Controller(f)
    # the scope stage checks the architect into a fresh clone (issue #169),
    # so the rig's checkout must be a real repository
    import subprocess
    (repo / "seed.txt").write_text("seed\n")
    for cmd in (["init", "-q"], ["-c", "user.email=t@t", "-c", "user.name=t",
                                 "add", "-A"],
                ["-c", "user.email=t@t", "-c", "user.name=t", "commit",
                 "-q", "-m", "seed"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True,
                       capture_output=True)
    agents = FakeAgents(**statuses)
    r = Runner(c, FakeBackend(agents), cwd=str(tmp / "repo"),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, agents


def add(c, tid="A", priority=0):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=[f"src/{tid}.py"],
                 deps=[], priority=priority, actor=MAINT)


def past(seconds=300):
    return _fmt(_parse(now_utc()) - timedelta(seconds=seconds))


# -- dispatch: one at a time, opt-in, capacity-bound --------------------------

def t_scope_one_ticket_at_a_time(tmp):
    f, c, r, ag = rig(tmp)
    add(c, "A", priority=10)
    add(c, "B")
    out = r._scope_tickets()
    assert out == ["A"], out        # priority orders which one, never both
    assert len(ag.started) == 1 and ag.started[0][0] == "arch-a"
    assert ag.started[0][3] == "A architect: tA", ag.started
    # a live scope job blocks another, and it is never re-dispatched
    assert r._scope_tickets() == []
    assert len(ag.started) == 1


def t_scope_off_without_models(tmp):
    f, c, r, ag = rig(tmp, cap=CAP_OFF)
    add(c)
    assert r._scope_tickets() == []
    assert ag.started == []


def t_scope_needs_free_capacity(tmp):
    # no usable architect model: the pass takes nothing
    f, c, r, ag = rig(tmp, cap=CAP_UNUSABLE)
    add(c)
    assert r._scope_tickets() == []
    assert ag.started == []


def t_claimed_ticket_is_never_scoped(tmp):
    f, c, r, ag = rig(tmp)
    add(c, "A")
    add(c, "B")
    out = c.claim("cl-B", "B", worker="w-B", actor=IMPL)
    assert out.result["lease_epoch"]
    out = r._scope_tickets()
    assert out == ["A"], out        # B is leased; scoping waits


# -- controller rules ----------------------------------------------------------

def t_controller_scope_rules(tmp):
    f, c, r, ag = rig(tmp)
    add(c)
    add(c, "B")
    t = c.state().get("A")
    d = contracts.digest(t.contract)
    # stale digest: refused
    try:
        c.ticket_scope("sc-y", "A", by="arch-a", guidance="plan",
                       contract="00000000", actor=
                       {"role": "architect", "id": "x"})
        raise AssertionError("scoped against a stale contract")
    except Rejection as e:
        assert "changed" in str(e), e
    # leased: refused
    c.claim("cl-B", "B", worker="w-B", actor=IMPL)
    try:
        c.ticket_scope("sc-x", "B", by="arch-b", guidance="plan", actor=
                       {"role": "architect", "id": "x"})
        raise AssertionError("scoped a leased ticket")
    except Rejection as e:
        assert "unclaimed" in str(e), e
    # scoped: binds the current digest, stores guidance as evidence
    o = c.ticket_scope("sc-A", "A", by="arch-a",
                       guidance="read src/a.py first", actor=
                       {"role": "architect", "id": "arch-a"})
    t = c.state().get("A")
    assert t.scoped_digest == d, (t.scoped_digest, d)
    assert (f.evidence_dir / t.guidance).read_text().startswith(
        "read src/a.py")
    # idempotent retry
    o2 = c.ticket_scope("sc-A", "A", by="arch-a", guidance="dup", actor=
                        {"role": "architect", "id": "arch-a"})
    assert o2.deduped
    # amendment re-opens scoping
    c.amend_ticket("am-A", "A", question="Q2?", actor=MAINT)
    t = c.state().get("A")
    assert t.scoped_digest != contracts.digest(t.contract), "re-opened"
    c.ticket_scope("sc-A2", "A", by="arch-a", guidance="new plan",
                   actor={"role": "architect", "id": "arch-a"})
    t = c.state().get("A")
    assert t.scoped_digest == contracts.digest(t.contract)
    assert "new plan" in r._guidance_text(t)


def t_mechanical_tickets_are_not_scoped(tmp):
    f, c, r, ag = rig(tmp)
    add(c)
    c.ticket_scope("sc-A", "A", by="arch-a", actor=
                   {"role": "architect", "id": "arch-a"})
    assert c.state().get("A").scoped_digest   # marker-only is valid
    # validation window: refused
    c.add_ticket("add-W", "W", title="w", role="validation", question="Q?",
                 acceptance="true", files=[], deps=[], actor=MAINT,
                 kind="validation", workload="true", resources=["gpu"])
    try:
        c.ticket_scope("sc-W", "W", by="arch-w", actor=
                       {"role": "architect", "id": "arch-w"})
        raise AssertionError("scoped a validation window")
    except Rejection as e:
        assert "mechanical" in str(e), e


# -- lifecycle: landed retires, idle corrects, guard bounds -------------------

def _dispatched(tmp):
    f, c, r, ag = rig(tmp)
    add(c)
    assert r._scope_tickets() == ["A"]
    return f, c, r, ag


def t_scope_launch_failure_surfaces(tmp):
    # #169: a swallowed launch exception made dead architects identical to
    # idle ticks. The failure must be journalled and printed, and retries
    # bounded on this contract.
    f, c, r, ag = rig(tmp)
    add(c)

    class Broken(FakeAgents):
        def start(self, name, kind, cwd, args=None, label=""):
            raise RuntimeError("pane exploded")

    r.agents = ag = Broken()
    for _ in range(4):
        assert r._scope_tickets() == []
    evs = [e for e in Journal(f.events_dir).read()
           if e.type == "scope.launch_failed"]
    assert len(evs) == 3, [e.type for e in evs]      # bounded, then silent
    assert evs[0].payload["reason"] == "RuntimeError('pane exploded')"
    t = c.state().get("A")
    assert t.status == "proposed"                    # scoping never a gate
    assert t.scope_fail["reason"] == "RuntimeError('pane exploded')"
    assert t.projection()["scope_fail"]["session"] == "arch-a"


def t_scope_retry_rearms_on_amend(tmp):
    f, c, r, ag = rig(tmp)
    add(c)

    class Broken(FakeAgents):
        def start(self, name, kind, cwd, args=None, label=""):
            raise RuntimeError("pane exploded")

    r.agents = Broken()
    for _ in range(3):
        r._scope_tickets()
    assert r._scope_tickets() == []                  # blocked on this digest
    contract = dict(c.state().get("A").contract)
    contract["acceptance"] = "true, verified differently"
    c.amend_ticket("am-A", "A", acceptance=contract["acceptance"],
                   actor=MAINT)
    assert not r._scope_blocked(c.state().get("A"))
    r.agents = rig_agents = FakeAgents()             # launch works again
    assert r._scope_tickets() == ["A"]


def t_attempts_clear_rearms_scoping(tmp):
    from codic_fleet.runner import clear_scope_retries
    f, c, r, ag = rig(tmp)
    add(c)

    class Broken(FakeAgents):
        def start(self, name, kind, cwd, args=None, label=""):
            raise RuntimeError("pane exploded")

    r.agents = Broken()
    for _ in range(3):
        r._scope_tickets()
    assert r._scope_blocked(c.state().get("A"))
    assert clear_scope_retries(f, "A")
    assert not r._scope_blocked(c.state().get("A"))


def t_scope_session_gets_generated_config_and_checkout(tmp):
    # #169 root cause: the scope session starts in a FRESH CLONE - its own
    # opencode project, never the operator checkout (which carries a stale
    # first-use pin) - and its prompt names that absolute checkout.
    f, c, r, ag = rig(tmp)
    add(c)
    assert r._scope_tickets() == ["A"]
    name, kind, cwd, label = ag.started[0]
    assert cwd.endswith("/state/reviews/scope-a"), cwd
    assert (Path(cwd) / ".git").exists(), "not an independent clone"
    prompt = ag.prompts[0][1]
    assert str(cwd) in prompt
    intent = r.intents.by_session()[name]
    assert intent["cwd"] == cwd
    # a re-dispatch gets a NEW clone, not the retired one's residue
    r._retire_agent(name, intent)
    assert not Path(cwd).exists()


def t_scoped_retires_without_nudge(tmp):
    f, c, r, ag = _dispatched(tmp)
    t = c.state().get("A")
    d12 = contracts.digest(t.contract)[:12]
    # the agent runs exactly the command the prompt carried
    cmd = r._submission_command("scope", t, name="arch-a", epoch=t.lease_epoch)
    assert f"--contract {d12}" in cmd and f"--op q-A-{d12}" in cmd, cmd
    assert "ticket qualify" in cmd and "--source-revision" in cmd, cmd
    c.ticket_scope(f"sc-A-{d12}", "A", by="arch-a", guidance="the plan",
                   contract=d12, actor={"role": "architect", "id": "arch-a"})
    ag.statuses["arch-a"] = "idle"
    acts = r._finalize_agents()
    assert "arch-a" in acts
    assert "arch-a" in ag.stopped
    assert not [p for p in ag.prompts if "without recording" in p[1]], \
        "landed scope was nudged"
    assert r.intents.by_session() == {}


def t_idle_without_scope_gets_correction_then_fences(tmp):
    f, c, r, ag = _dispatched(tmp)
    ag.statuses["arch-a"] = "idle"
    r._lc_write("arch-a", {"idle_since": past()})
    acts = r._finalize_agents()
    nudges = [p for p in ag.prompts if "without recording" in p[1]]
    assert len(nudges) == 1 and "ticket qualify A --by arch-a" in nudges[0][1], \
        ag.prompts
    # the correction expires: protocol failure, bounded
    r._lc_write("arch-a", {"idle_since": past(), "nudged_at": past()})
    acts = r._finalize_agents()
    assert "arch-a" in acts and "arch-a" in ag.stopped
    assert r.intents.by_session() == {}
    assert [v for k, v in r._guards_read().items()
            if k.startswith("scope:A")] == [1], r._guards_read()
    # three failures: the ticket proceeds on its generic contract forever
    for _ in range(2):
        r._scope_tickets()
        ag.statuses.pop("arch-a", None)
        ag.statuses["arch-a"] = "gone"
        r._finalize_agents()
        r._finalize_agents()         # #198: two observations confirm
    assert [v for k, v in r._guards_read().items()
            if k.startswith("scope:A")] == [3], r._guards_read()
    assert r._scope_tickets() == []


# -- guidance reaches the implementer prompt ----------------------------------

def t_implementer_prompt_renders_guidance(tmp):
    from codic_fleet.agent_worker import implement_prompt, architect_scope_prompt
    t = {"title": "x", "role": "implementer", "files": ["a.py"]}
    text = implement_prompt("T1", t, "",
                            guidance="1. open a.py\n2. change f()\n")
    assert "# Architect qualification report" in text
    assert "2. change f()" in text
    assert "the contract wins" in text
    assert "# Architect qualification report" not in implement_prompt("T1", t, "")
    sp = architect_scope_prompt("T1", {"title": "x", "question": "Q?",
                                       "acceptance": "ok", "files": ["a.py"],
                                       "deps": []}, "", "SCOPE_CMD")
    assert "READ-ONLY" in sp and "SCOPE_CMD" in sp


def t_live_scope_session_survives_reconcile(tmp):
    # #189: the busy classification only matched implementing tickets; a
    # scope session does not lease its ticket (it stays proposed), so every
    # live architect fell to the "wasted process" fallback and was
    # terminated one tick after launch - scoping silently never happened.
    f, c, r, ag = rig(tmp)
    add(c, "A")
    assert r._scope_tickets() == ["A"]
    rep = reconcile(c, r.backend)
    assert "arch-a" in rep["busy"], rep
    assert ag.statuses["arch-a"] == "working", "live architect was killed"
    # a superseded epoch (claim/requeue after launch) still fences: the
    # read is of a contract state the ticket has moved on from
    cl = c.claim("cl-A", "A", worker="w1", actor=IMPL)
    c.attempt_fail("af-A", "A", worker="w1",
                   lease_epoch=cl.result["lease_epoch"],
                   reason="simulated loss", actor=IMPL)
    rec_epoch = r.intents.by_session()["arch-a"]["lease_epoch"]
    assert c.state().get("A").lease_epoch != rec_epoch
    rep = reconcile(c, r.backend)
    assert "arch-a" in rep["stale_terminated"], rep


if __name__ == "__main__":
    for name, fn in [
        ("scope one ticket at a time", t_scope_one_ticket_at_a_time),
        ("scope off without models", t_scope_off_without_models),
        ("scope needs free capacity", t_scope_needs_free_capacity),
        ("claimed ticket is never scoped", t_claimed_ticket_is_never_scoped),
        ("controller scope rules", t_controller_scope_rules),
        ("mechanical tickets are not scoped", t_mechanical_tickets_are_not_scoped),
        ("scope launch failure surfaces", t_scope_launch_failure_surfaces),
        ("scope retry re-arms on amend", t_scope_retry_rearms_on_amend),
        ("attempts clear re-arms scoping", t_attempts_clear_rearms_scoping),
        ("scope session gets config dir and checkout path",
         t_scope_session_gets_generated_config_and_checkout),
        ("scoped retires without nudge", t_scoped_retires_without_nudge),
        ("idle without scope corrects then fences",
         t_idle_without_scope_gets_correction_then_fences),
        ("implementer prompt renders guidance",
         t_implementer_prompt_renders_guidance),
        ("live scope session survives reconcile (#189)",
         t_live_scope_session_survives_reconcile),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
