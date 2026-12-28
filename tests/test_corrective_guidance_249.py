#!/usr/bin/env python3
"""Ticket guidance survives corrective dispatch (issue #249).

Fleet incident (ninox T17): a PA-authorized procedure lived in the
ticket's architect-guidance file. Every fresh-claim prompt carried it;
every corrective-turn prompt did not. Each rescue session re-ran blind,
correctly concluded "content complete", and burned a full attempt on a
one-line deliverable. Required instructions must survive corrective
dispatch: the corrective prompt embeds the same guidance section the
original attempt received, plus the open findings and the failing shape
that triggered the turn.

Run: python3 tests/test_corrective_guidance_249.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet import agent_worker  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
ARCH = {"role": "architect", "id": "arch-t"}

GUIDANCE = ("PA procedure for T17: capture fresh acceptance evidence under "
            "$NX_EVIDENCE_ROOT and preserve the historical bundle.")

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
    tmp = Path(tempfile.mkdtemp(prefix="codic-g249-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  ERR  {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# -- prompt construction (unit) -------------------------------------------------

PROJ = {"title": "t", "question": "Q?", "acceptance": "A",
        "findings": ["submit fresh exact-commit acceptance evidence",
                     {"rejected_commit": "abc123"},
                     "multi\nline   finding"]}


def t_corrective_embeds_guidance_findings_reason(tmp):
    p = agent_worker.corrective_prompt(
        "T17", PROJ, "LAWS", attempt_fail_cmd="AF", guidance=GUIDANCE,
        failing_reason="the previous turn ended with no changes")
    assert agent_worker._guidance_section(GUIDANCE).strip() in p
    assert "submit fresh exact-commit acceptance evidence" in p
    assert "- multi line finding" in p          # whitespace squeezed
    assert "abc123" not in p                    # reject markers are not text
    assert "What went wrong last time: the previous turn ended" in p
    assert p.endswith("AF")                     # failure command still last


def t_corrective_without_context_unchanged(tmp):
    bare = {"title": "t", "question": "Q?", "acceptance": "A"}
    p = agent_worker.corrective_prompt("T1", bare, "LAWS",
                                       attempt_fail_cmd="AF")
    assert "no outcome was recorded. The tree" in p
    assert "# Architect" not in p
    assert "Unresolved findings" not in p
    assert "What went wrong" not in p


def t_same_section_as_implement_prompt(tmp):
    # "the same guidance the original attempt received": one shared
    # section builder, byte-identical.
    import os
    os.environ.setdefault("CODIC_ROOT", str(tmp / ".codic"))
    sec = agent_worker._guidance_section(GUIDANCE)
    impl = agent_worker.implement_prompt("T17", PROJ, "L", guidance=GUIDANCE)
    corr = agent_worker.corrective_prompt("T17", PROJ, "L",
                                          guidance=GUIDANCE)
    assert sec in impl and sec.strip() in corr
    # implement_prompt without guidance is byte-identical to before the
    # section existed (no stray header when there is no brief).
    assert "# Architect" not in agent_worker.implement_prompt(
        "T17", PROJ, "L", guidance="   ")


# -- dispatch (e2e) ---------------------------------------------------------------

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


def rig(tmp):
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
    c = Controller(f)
    agents = FakeAgents()
    r = Runner(c, FakeBackend(agents), cwd=str(repo),
               bin_path=str(REPO / "bin" / "codic"))
    c.add_ticket("add-A", "A", title="t", role="implementer", question="Q?",
                 acceptance="true", files=["a.py"], deps=[], actor=MAINT)
    c.ticket_scope("sc-A", "A", by="arch-t", guidance=GUIDANCE, actor=ARCH)
    epoch = int(c.claim("cl-A", "A", worker="w-a", actor=IMPL,
                        session="w-a").result["lease_epoch"])
    env = {"model": "cheap", "worker": "w-a", "base": base}
    r.intents.record(f"launch-w-a-{epoch}", kind="worker", ticket="A",
                     session="w-a", cmd=[], cwd=str(clone), env=env,
                     lease_epoch=epoch)
    return f, c, r, agents, base


def settle_old(r, name, worked=False):
    old = (datetime.now(timezone.utc) - timedelta(seconds=200)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    r._lc_write(name, {"idle_since": old, **({"worked": 1} if worked else {})})


def t_guidance_survives_idle_dispatch(tmp):
    # Idle since launch with an empty tree (the never-taken shape).
    f, c, r, ag, base = rig(tmp)
    ag.statuses["w-a"] = "idle"
    settle_old(r, "w-a")
    r._finalize_agents()
    assert "corr-a-e1" in ag.started, ag.started
    p = ag.prompts["corr-a-e1"]
    assert agent_worker._guidance_section(GUIDANCE).strip() in p
    assert "What went wrong last time: prompt not accepted" in p


def t_guidance_survives_no_submit_dispatch(tmp):
    # Settled after a worked turn with nothing in the tree (the #159 shape).
    f, c, r, ag, base = rig(tmp)
    ag.statuses["w-a"] = "idle"
    settle_old(r, "w-a", worked=True)
    r._finalize_agents()
    assert "corr-a-e1" in ag.started, ag.started
    p = ag.prompts["corr-a-e1"]
    assert GUIDANCE in p
    assert "What went wrong last time: the previous turn ended" in p


def t_gone_dispatch_carries_protocol_reason(tmp):
    # The clean-exit/gone shape routes through _protocol_fail's why.
    f, c, r, ag, base = rig(tmp)
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()
    r._finalize_agents()   # #198: two observations confirm the loss
    assert "corr-a-e1" in ag.started, ag.started
    p = ag.prompts["corr-a-e1"]
    assert GUIDANCE in p
    assert "What went wrong last time:" in p


def t_empty_guidance_keeps_prompt_clean(tmp):
    # No qualification: the corrective prompt keeps its #159 shape.
    f, c, r, ag, base = rig(tmp)
    t = c.state().get("A")
    (f.evidence_dir / t.guidance).write_text("\n")
    ag.statuses["w-a"] = "idle"
    settle_old(r, "w-a")
    r._finalize_agents()
    assert "corr-a-e1" in ag.started, ag.started
    p = ag.prompts["corr-a-e1"]
    assert "# Architect" not in p
    assert "What went wrong last time:" in p   # reason is always available


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_") and callable(fn):
            check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for x in FAILURES:
            print(f"  {x}")
        sys.exit(1)
    print("all passed")
