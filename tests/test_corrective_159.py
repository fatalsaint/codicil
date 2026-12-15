#!/usr/bin/env python3
"""Bounded protocol correction for no-submit worker sessions (issue #159).

A real incident: the agent said "Done", the session exited, and the ledger
recorded an attempt failure with nothing to show for it. The shape - ended
normally, no changes, no commits, no submission - now gets ONE corrective
protocol turn on the same lease before the attempt is burned. A second
silence fails the attempt with a distinguishing reason.

Run: python3 tests/test_corrective_159.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner, read_corrections, write_corrections  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}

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
[roles.reviewer]
models = ["cheap"]
independent_of = ["implementer"]
[roles.approver]
models = ["cheap"]
independent_of = ["implementer", "reviewer"]
[roles.integrator]
models = ["cheap"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-c159-"))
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
    def __init__(self):
        self.statuses = {}
        self.started = []
        self.prompts = {}

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def start(self, name, kind, cwd, args=None, label=""):
        self.started.append(name)
        self.statuses[name] = "working"

    def prompt(self, name, text):
        self.prompts[name] = text

    def stop(self, name):
        self.statuses[name] = "gone"


class FakeBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def rig(tmp, ttl=None):
    repo = tmp / "repo"
    repo.mkdir()
    git("init", "-q", "-b", "main", str(repo))
    git("-C", str(repo), "config", "user.email", "t@t")
    git("-C", str(repo), "config", "user.name", "t")
    (repo / "seed.txt").write_text("s\n")
    git("-C", str(repo), "add", ".")
    git("-C", str(repo), "commit", "-qm", "base")
    base = git("-C", str(repo), "rev-parse", "HEAD")
    clone = repo / "clone"
    git("-C", str(repo), "worktree", "add", "-q", str(clone),
        "-b", "codic-A-e1", base)
    f = Codic(repo / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    c = Controller(f, **({"lease_ttl_secs": ttl} if ttl else {}))
    agents = FakeAgents()
    r = Runner(c, FakeBackend(agents), cwd=str(repo),
               bin_path=str(REPO / "bin" / "codic"))
    c.add_ticket("add-A", "A", title="t", role="implementer", question="Q?",
                 acceptance="true", files=["a.py"], deps=[], actor=MAINT)
    return f, c, r, agents, str(clone), base


def claim(c, session=None):
    return int(c.claim("cl-A", "A", worker="w-a", actor=IMPL,
                       session=session).result["lease_epoch"])


def intent(r, cwd, base, epoch, session="w-a", env_extra=None):
    env = {"model": "cheap", "worker": "w-a", "base": base}
    env.update(env_extra or {})
    r.intents.record(f"launch-{session}-{epoch}", kind="worker", ticket="A",
                     session=session, cmd=[], cwd=cwd, env=env,
                     lease_epoch=epoch)


def events(f):
    return Journal(f.events_dir).read()


def settle_old(r, name):
    from datetime import timezone as _tz
    old = (datetime.now(_tz.utc) - timedelta(seconds=200)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    r._lc_write(name, {"idle_since": old})


# -- the settled-with-nothing shape -------------------------------------------------

def t_idle_no_work_gets_one_corrective_turn(tmp):
    f, c, r, ag, clone, base = rig(tmp)
    epoch = claim(c)
    intent(r, clone, base, epoch)
    ag.statuses["w-a"] = "idle"
    settle_old(r, "w-a")
    r._finalize_agents()
    assert "corr-a-e1" in ag.started, ag.started
    p = ag.prompts["corr-a-e1"]
    assert "Protocol correction for ticket A" in p
    assert "attempt-fail A --worker w-a --epoch 1" in p   # same lease identity
    assert r.agents.status("w-a") == "gone"               # old pointer retired
    assert not [e for e in events(f) if e.type == "attempt.fail"]
    t = c.state().get("A")
    assert t.status == "implementing"                     # lease kept, spent
    notes = read_corrections(f)
    assert notes[f"A|e{epoch}"]["agent"] == "corr-a-e1"
    # the corrective session is an ordinary worker intent on the same lease
    corr = r.intents.by_session()["corr-a-e1"]
    assert corr["env"]["correct"] == "1"
    assert corr["env"]["worker"] == "w-a"
    assert corr["lease_epoch"] == epoch


def t_second_silence_burns_attempt(tmp):
    f, c, r, ag, clone, base = rig(tmp)
    epoch = claim(c)
    intent(r, clone, base, epoch)
    ag.statuses["w-a"] = "idle"
    settle_old(r, "w-a")
    r._finalize_agents()                                  # correction spent
    assert read_corrections(f)
    # the corrective session settles with nothing as well
    ag.statuses["corr-a-e1"] = "idle"
    settle_old(r, "corr-a-e1")
    r._finalize_agents()
    fails = [e for e in events(f) if e.type == "attempt.fail"]
    assert len(fails) == 1, [e.type for e in events(f)]
    assert "no changes" in fails[0].payload["reason"]
    assert c.state().get("A").status == "proposed"
    assert "corr-a-e1-2" not in ag.started                # exactly one turn


# -- the gone shape --------------------------------------------------------------

def t_gone_no_work_gets_turn(tmp):
    f, c, r, ag, clone, base = rig(tmp)
    epoch = claim(c)
    intent(r, clone, base, epoch)
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()
    r._finalize_agents()   # #198: two observations confirm the loss
    assert "corr-a-e1" in ag.started, ag.started
    assert not [e for e in events(f) if e.type == "attempt.fail"]
    assert c.state().get("A").status == "implementing"


def t_gone_after_turn_has_distinguishing_reason(tmp):
    f, c, r, ag, clone, base = rig(tmp)
    epoch = claim(c)
    intent(r, clone, base, epoch)
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()                                  # turn dispatched
    r._finalize_agents()                                  # #198: confirmed
    ag.statuses["corr-a-e1"] = "gone"
    r._finalize_agents()
    r._finalize_agents()                                  # #198: confirmed
    fails = [e for e in events(f) if e.type == "attempt.fail"]
    assert len(fails) == 1, fails
    reason = fails[0].payload["reason"]
    assert "after a corrective turn" in reason, reason
    assert c.state().get("A").status == "proposed"


# -- bounds ------------------------------------------------------------------------

def t_no_turn_when_lease_nearly_gone(tmp):
    f, c, r, ag, clone, base = rig(tmp, ttl=60)   # < 120s margin
    epoch = claim(c)
    intent(r, clone, base, epoch)
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()
    r._finalize_agents()   # #198: two observations confirm the loss
    assert ag.started == []
    fails = [e for e in events(f) if e.type == "attempt.fail"]
    assert len(fails) == 1
    assert "corrective" not in fails[0].payload["reason"]


def t_work_in_tree_is_not_the_shape(tmp):
    f, c, r, ag, clone, base = rig(tmp)
    epoch = claim(c)
    intent(r, clone, base, epoch)
    (Path(clone) / "a.py").write_text("done = True\n")
    ag.statuses["w-a"] = "idle"
    settle_old(r, "w-a")
    r._finalize_agents()
    assert ag.started == []                     # real work: finalize submits
    assert not read_corrections(f)
    t = c.state().get("A")
    assert t.status != "implementing", t.status
    assert not [e for e in events(f) if e.type == "attempt.fail"]


def t_evidence_only_change_is_the_shape(tmp):
    # The observed incident (#159): the worker wrote only
    # .codic-evidence.md and stopped. Finalize deletes that file pre-commit,
    # so it must read as the no-work shape, not as work in progress. Same
    # for the generated opencode.json every native clone carries (sampler
    # e2e: its presence silently disabled the whole corrective path).
    f, c, r, ag, clone, base = rig(tmp)
    epoch = claim(c)
    intent(r, clone, base, epoch)
    (Path(clone) / ".codic-evidence.md").write_text("gates green, done\n")
    (Path(clone) / "opencode.json").write_text('{"model": "x"}\n')
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()
    r._finalize_agents()   # #198: two observations confirm the loss
    assert "corr-a-e1" in ag.started, ag.started
    assert not [e for e in events(f) if e.type == "attempt.fail"]


def t_rework_section_only_after_engineering_rejection(tmp):
    # #169: infra losses used to count as repairs, so a never-reviewed
    # ticket got "# Repair (attempt 56) - the reviewed implementation is
    # checked out; fix the findings" with a quarantine note as the finding.
    # The model correctly found nothing to fix and settled empty, forever.
    import os
    os.environ["CODIC_ROOT"] = str(tmp / ".codic")
    from codic_fleet.agent_worker import implement_prompt
    base = {"title": "x", "role": "implementer", "files": ["a.py"]}
    infra = dict(base, repairs=55, findings=[
        {"quarantine": "stale worker session corr-t2-e1; lease superseded",
         "at": "2026-12-05T15:17:09Z"}])
    assert "# Repair (attempt" not in implement_prompt("T1", infra, "")
    eng = dict(base, repairs=1,
               findings=["missing tests for the flag",
                         {"rejected_commit": "abc123"}])
    p = implement_prompt("T1", eng, "")
    assert "# Repair (attempt 2)" in p, p
    assert "missing tests for the flag" in p and "was rejected" in p


def t_never_worked_names_prompt_not_accepted(tmp):
    # The #169 sampler shape: the prompt was typed into a loading TUI (or an
    # update dialog), the session never engaged, the tree stays empty. With
    # the corrective re-prompt unavailable, the failure must name THAT,
    # not the misleading "agent produced no changes".
    f, c, r, ag, clone, base = rig(tmp)
    epoch = claim(c)
    intent(r, clone, base, epoch)
    notes = read_corrections(f)
    notes[f"A|e{epoch}"] = {"agent": "corr-a-e1", "was": "w-a",
                            "at": "2020-01-01T00:00:00Z", "model": "cheap"}
    write_corrections(f, notes)                      # turn already spent
    ag.statuses["w-a"] = "idle"
    settle_old(r, "w-a")
    r._finalize_agents()
    fails = [e for e in events(f) if e.type == "attempt.fail"]
    assert len(fails) == 1, fails
    assert "prompt not accepted" in fails[0].payload["reason"], \
        fails[0].payload["reason"]


def t_done_then_empty_is_the_correction_shape(tmp):
    # A completed turn proves acceptance: idle-after-done with an empty
    # tree stays #159's corrective shape, never "prompt not accepted".
    f, c, r, ag, clone, base = rig(tmp)
    epoch = claim(c)
    intent(r, clone, base, epoch)
    ag.statuses["w-a"] = "done"
    r._finalize_agents()                             # first tick: stamp+window
    assert r._lc_read("w-a").get("worked") == 1, r._lc_read("w-a")
    settle_old(r, "w-a")
    r._finalize_agents()
    assert "corr-a-e1" in ag.started, ag.started
    assert not [e for e in events(f) if e.type == "attempt.fail"]


def t_live_correction_survives_orphan_sweep(tmp):
    # The sampler e2e defect: after the corrective turn is dispatched, the
    # retired worker session is gone and its intent pointer is removed -
    # the pointerless orphan sweep used to finalize over the correction and
    # burn the attempt in the same tick.
    f, c, r, ag, clone, base = rig(tmp)
    epoch = claim(c, session="w-a")
    intent(r, clone, base, epoch)
    ag.statuses["w-a"] = "idle"
    settle_old(r, "w-a")
    r._finalize_agents()                       # dispatch + sweep, one call
    assert "corr-a-e1" in ag.started
    assert not [e for e in events(f) if e.type == "attempt.fail"]
    assert c.state().get("A").status == "implementing"
    assert read_corrections(f)


def t_new_attempt_may_be_corrected_again(tmp):
    f, c, r, ag, clone, base = rig(tmp)
    epoch = claim(c)
    intent(r, clone, base, epoch)
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()                        # turn spent on e1
    r._finalize_agents()                        # #198: confirmed
    ag.statuses["corr-a-e1"] = "gone"
    r._finalize_agents()                        # e1 burned -> proposed
    r._finalize_agents()                        # #198: confirmed
    epoch2 = int(c.claim("cl-A-2", "A", worker="w-a2", actor=IMPL)
                 .result["lease_epoch"])
    intent(r, clone, base, epoch2, session="w-a2",
           env_extra={"worker": "w-a2"})
    ag.statuses["w-a2"] = "gone"
    r._finalize_agents()
    r._finalize_agents()                        # #198: confirmed
    assert f"corr-a-e{epoch2}" in ag.started, ag.started   # bounded per attempt


def t_corrections_prune_with_attempts(tmp):
    f, c, r, ag, clone, base = rig(tmp)
    epoch = claim(c)
    intent(r, clone, base, epoch)
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()
    r._finalize_agents()   # #198: two observations confirm the loss
    assert f"A|e{epoch}" in read_corrections(f)
    ag.statuses["corr-a-e1"] = "gone"
    r._finalize_agents()
    r._finalize_agents()   # #198: confirmed
    # a later corrective dispatch prunes stale attempt marks
    epoch2 = int(c.claim("cl-A-2", "A", worker="w-a2", actor=IMPL)
                 .result["lease_epoch"])
    intent(r, clone, base, epoch2, session="w-a2",
           env_extra={"worker": "w-a2"})
    ag.statuses["w-a2"] = "gone"
    r._finalize_agents()
    r._finalize_agents()   # #198: confirmed
    notes = read_corrections(f)
    assert "A|e1" not in notes and f"A|e{epoch2}" in notes, notes


if __name__ == "__main__":
    for name, fn in [
        ("idle no-work gets one corrective turn", t_idle_no_work_gets_one_corrective_turn),
        ("second silence burns attempt", t_second_silence_burns_attempt),
        ("gone no-work gets turn", t_gone_no_work_gets_turn),
        ("gone after turn: distinguishing reason", t_gone_after_turn_has_distinguishing_reason),
        ("no turn when lease nearly gone", t_no_turn_when_lease_nearly_gone),
        ("work in tree is not the shape", t_work_in_tree_is_not_the_shape),
        ("evidence-only change is the shape", t_evidence_only_change_is_the_shape),
        ("rework section only after engineering rejection",
         t_rework_section_only_after_engineering_rejection),
        ("never-worked names prompt not accepted",
         t_never_worked_names_prompt_not_accepted),
        ("done then empty is the correction shape",
         t_done_then_empty_is_the_correction_shape),
        ("live correction survives orphan sweep",
         t_live_correction_survives_orphan_sweep),
        ("new attempt may be corrected again", t_new_attempt_may_be_corrected_again),
        ("corrections prune with attempts", t_corrections_prune_with_attempts),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
