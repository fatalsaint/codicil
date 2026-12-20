#!/usr/bin/env python3
"""Opt-in advisory architect scoping in declared mode (approved plan).

Declared mode retires qualification as a claim gate (#275/#288) but a
maintainer may opt selected tickets into ONE automatic advisory
architect attempt per contract digest via `[advisory_scope] tickets`
in policy.toml. Outcomes are advisory only: claims stay independent,
holds stay explicit, v2-compat is unchanged.

Retry identity is exact: the scheduler mints the per-dispatch qualify
op id, persists it in the scope intent before the agent can submit,
and settlement matches that op id against the ticket.qualified fold
for the ticket's current full digest. A maintainer `attempts clear`
projects a journal-backed retry authorization (seq + digest as of the
fold); consumption is retained per ticket/full digest in the journal
projection (worker.start scope folds), surviving ticks, restarts,
failed launches, and A->B->A digest round trips. Reservation rechecks
digest and authorization against fresh state before journaling the
slot, so a concurrent claim/amendment cannot debit the wrong digest.

Run: python3 tests/test_declared_advisory_scope.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic_fleet  # noqa: E402
from codic import contracts  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import runner as runner_mod  # noqa: E402
from codic_fleet.runner import Runner, clear_scope_retries, clear_stage_guards  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
ARCH = {"role": "architect", "id": "arch-1"}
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
limit = 4
[roles.architect]
models = ["cheap"]
limit = 1
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""

POLICY_ADVISORY = ('[preconditions]\nmode = "declared"\n'
                   '[advisory_scope]\ntickets = ["STATE-1", "A"]\n')


class Agents:
    def __init__(self):
        self.started: list[str] = []
        self.statuses: dict[str, str] = {}
        self.prompts: list[tuple[str, str]] = []
        self.cwd_of: dict[str, str] = {}
        self.fail_start = False

    def start(self, name, kind, cwd, args=None, label=""):
        if self.fail_start:
            raise RuntimeError("simulated launch failure")
        self.started.append(name)
        self.statuses[name] = "working"
        self.cwd_of[name] = str(cwd)
        return "%1"

    def list(self):
        return {n: {"cwd": c} for n, c in self.cwd_of.items()
                if self.statuses.get(n) != "gone"}

    def panes_with_cwd(self, cwd):
        return []

    def close_pane(self, pane):
        pass

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        self.prompts.append((name, text))

    def stop(self, name):
        self.statuses[name] = "gone"

    def press_enter(self, name):
        pass


class Backend:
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

    def launch(self, session, cmd, cwd, env):
        pass


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-adv-"))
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


def rig(tmp: Path, policy=POLICY_ADVISORY, agents=None):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    if policy is not None:
        f.policy_path.write_text(policy)
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    codic_fleet.install(c)
    agents = agents or Agents()
    r = Runner(c, Backend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, agents


def add(c, tid, question="Q?"):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question=question, acceptance="true",
                 files=[f"{tid}.py"], deps=[], actor=MAINT)


def launch(r, agents):
    """One scheduler pass; returns the scope intent env if launched."""
    out = r._scope_tickets()
    return out


def scope_intent(r, tid):
    agent = f"arch-{tid.lower()}"
    it = r.intents.by_session().get(agent) or {}
    return it


def verdict(c, tid, op_id, outcome="qualified", **kw):
    return c.ticket_qualify(op_id, tid, by=f"arch-{tid.lower()}",
                            outcome=outcome, actor=ARCH, **kw)


def attempts_clear(f, c, tid, op):
    c.attempts_clear(op, tid, actor=MAINT)
    clear_scope_retries(f, tid)
    clear_stage_guards(f, tid)


def t_opted_in_launches_once_and_settles(tmp):
    f, c, r, agents = rig(tmp)
    add(c, "STATE-1")
    assert launch(r, agents) == ["STATE-1"]
    assert agents.started == ["arch-state-1"], agents.started
    env = scope_intent(r, "STATE-1").get("env") or {}
    op = env.get("advisory_op_id") or ""
    assert op, f"intent must persist the advisory op id before submit: {env}"
    assert env.get("advisory_digest") == contracts.digest(
        c.state().get("STATE-1").contract)
    # prompt carries the exact op id
    assert op in agents.prompts[-1][1], agents.prompts[-1][1][-200:]
    verdict(c, "STATE-1", op, source_revision="abc")
    agents.statuses["arch-state-1"] = "idle"
    r._finalize_agents()
    assert "arch-state-1" not in r.intents.by_session(), \
        "own-op verdict settles and retires the intent"
    assert r._scope_tickets() == [] and agents.started.count("arch-state-1") == 1


def t_blocked_retry_same_second_settles_on_own_op(tmp):
    f, c, r, agents = rig(tmp)
    add(c, "A")
    assert launch(r, agents) == ["A"]
    op1 = (scope_intent(r, "A").get("env") or {})["advisory_op_id"]
    verdict(c, "A", op1, "blocked_reservation", reason="src held elsewhere")
    agents.statuses["arch-a"] = "idle"
    r._finalize_agents()   # settles attempt 1 on its own op
    assert "arch-a" not in r.intents.by_session()
    for _ in range(3):
        assert r._scope_tickets() == []
    assert agents.started.count("arch-a") == 1, \
        "blocked outcome at same digest must not relaunch (#288 loop)"
    attempts_clear(f, c, "A", "clear-A-1")
    assert launch(r, agents) == ["A"]
    assert agents.started.count("arch-a") == 2
    env2 = scope_intent(r, "A").get("env") or {}
    op2 = env2.get("advisory_op_id") or ""
    assert op2 and op2 != op1
    # pre-verdict tick: old blocked verdict must not retire the retry
    agents.statuses["arch-a"] = "idle"
    r._finalize_agents()
    assert "arch-a" in r.intents.by_session(), \
        "retry must survive a tick before its own result"
    verdict(c, "A", op2, source_revision="def")
    r._finalize_agents()
    assert "arch-a" not in r.intents.by_session(), \
        "retry settles on its own op event"
    assert r._scope_tickets() == []


def t_foreign_verdict_does_not_settle_retry(tmp):
    f, c, r, agents = rig(tmp)
    add(c, "A")
    launch(r, agents)
    op1 = (scope_intent(r, "A").get("env") or {})["advisory_op_id"]
    verdict(c, "A", op1, "blocked_reservation", reason="held")
    agents.statuses["arch-a"] = "idle"
    r._finalize_agents()
    attempts_clear(f, c, "A", "clear-A-1")
    assert launch(r, agents) == ["A"]
    op2 = (scope_intent(r, "A").get("env") or {})["advisory_op_id"]
    # unrelated manual verdict under a different op id, same digest
    verdict(c, "A", "q-manual-foreign", "blocked_reservation",
            reason="manual look")
    agents.statuses["arch-a"] = "idle"
    r._finalize_agents()
    assert "arch-a" in r.intents.by_session(), \
        "a different op_id verdict must not settle the retry"
    verdict(c, "A", op2, source_revision="fed")
    r._finalize_agents()
    assert "arch-a" not in r.intents.by_session()


def t_bound_survives_restart_and_failed_launch(tmp):
    agents = Agents()
    f, c, r, _ = rig(tmp, agents=agents)
    add(c, "A")
    agents.fail_start = True
    assert r._scope_tickets() == []
    assert agents.started == []
    # consumed despite the failed start: no relaunch loop
    assert r._scope_tickets() == []
    # fresh runner over same durable state: still consumed
    c2 = Controller(f)
    codic_fleet.install(c2)
    r2 = Runner(c2, Backend(agents), cwd=str(f.repo),
                bin_path=str(REPO / "bin" / "codic"))
    assert r2._scope_tickets() == []
    attempts_clear(f, c2, "A", "clear-A-1")
    agents.fail_start = False
    assert launch(r2, agents) == ["A"], \
        "one explicit clear yields exactly one retry after failed launch"
    assert agents.started == ["arch-a"]


def t_aba_digest_retention(tmp):
    f, c, r, agents = rig(tmp)
    add(c, "A", question="Q-A?")
    launch(r, agents)
    op_a = (scope_intent(r, "A").get("env") or {})["advisory_op_id"]
    verdict(c, "A", op_a, "blocked_reservation", reason="held at A")
    agents.statuses["arch-a"] = "idle"
    r._finalize_agents()
    d_a = contracts.digest(c.state().get("A").contract)
    c.amend_ticket("am-B", "A", question="Q-B?", actor=MAINT)
    assert launch(r, agents) == ["A"], "new digest earns its first attempt"
    op_b = (scope_intent(r, "A").get("env") or {})["advisory_op_id"]
    verdict(c, "A", op_b, "blocked_reservation", reason="held at B")
    agents.statuses["arch-a"] = "idle"
    r._finalize_agents()
    c.amend_ticket("am-A2", "A", question="Q-A?", actor=MAINT)
    assert contracts.digest(c.state().get("A").contract) == d_a
    assert r._scope_tickets() == [], \
        "A->B->A must not restore A's automatic attempt"
    attempts_clear(f, c, "A", "clear-A-1")
    assert launch(r, agents) == ["A"], "clear at A re-authorizes exactly one retry"


def t_held_opted_in_gets_advice_claim_independent(tmp):
    f, c, r, agents = rig(tmp)
    add(c, "STATE-1")
    c.hold("hold-1", "STATE-1", reason="advice first", actor=MAINT)
    assert launch(r, agents) == ["STATE-1"], \
        "held opted-in ticket must be adviseable"
    op = (scope_intent(r, "STATE-1").get("env") or {})["advisory_op_id"]
    verdict(c, "STATE-1", op, "blocked_reservation", reason="needs input")
    try:
        c.claim("cl-1", "STATE-1", worker="w-1", actor=IMPL, session="s-1")
        raise AssertionError("hold must still refuse claim")
    except Rejection:
        pass
    c.resume("res-1", "STATE-1", actor=MAINT)
    c.claim("cl-2", "STATE-1", worker="w-1", actor=IMPL, session="s-1")
    assert c.state().get("STATE-1").status == "implementing", \
        "blocked advisory outcome must not gate claim in declared mode"


def t_default_declared_and_v2compat_boundaries(tmp):
    # unlisted ticket in declared mode: nothing launches (RC18 behavior)
    f, c, r, agents = rig(tmp, policy=POLICY_ADVISORY.replace(
        'tickets = ["STATE-1", "A"]', 'tickets = ["STATE-1"]'))
    add(c, "A")
    assert r._scope_tickets() == []
    assert agents.started == []
    # v2-compat with the list present: enforced path governs, list ignored
    f2, c2, r2, agents2 = rig(tmp / "v2", policy=(
        '[advisory_scope]\ntickets = ["STATE-1"]\n'))
    add(c2, "A")
    out = r2._scope_tickets()
    assert out == ["A"] and agents2.started == ["arch-a"], \
        "v2-compat enforced qualification must launch regardless of the list"


def t_reservation_recheck_amend_aborts_without_consuming(tmp):
    f, c, r, agents = rig(tmp)
    add(c, "A", question="Q-A?")
    real_select = runner_mod.fc.select_model
    done = {"amended": False}

    def wrapper(*a, **kw):
        if not done["amended"]:
            done["amended"] = True
            c.amend_ticket("am-race", "A", question="Q-raced?", actor=MAINT)
        return real_select(*a, **kw)
    runner_mod.fc.select_model = wrapper
    try:
        out = r._scope_tickets()
    finally:
        runner_mod.fc.select_model = real_select
    assert out == [] and agents.started == [], \
        f"amend between selection and reservation must abort: {out} {agents.started}"
    st = c.state()
    assert not (st.get("A").advisory_launches or {}), \
        "aborted reservation must not consume either digest"
    # next tick launches exactly once at the new digest
    assert launch(r, agents) == ["A"]
    assert agents.started == ["arch-a"]


def t_claim_midflight_retires_advisory(tmp):
    f, c, r, agents = rig(tmp)
    add(c, "A")
    launch(r, agents)
    c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="s-a")
    agents.statuses["arch-a"] = "idle"
    r._finalize_agents()
    assert "arch-a" not in r.intents.by_session(), \
        "claim mid-flight must retire the advisory intent via generic cleanup"
    assert r._scope_tickets() == [] or agents.started.count("arch-a") == 1


if __name__ == "__main__":
    for fn in [
        t_opted_in_launches_once_and_settles,
        t_blocked_retry_same_second_settles_on_own_op,
        t_foreign_verdict_does_not_settle_retry,
        t_bound_survives_restart_and_failed_launch,
        t_aba_digest_retention,
        t_held_opted_in_gets_advice_claim_independent,
        t_default_declared_and_v2compat_boundaries,
        t_reservation_recheck_amend_aborts_without_consuming,
        t_claim_midflight_retires_advisory,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
