#!/usr/bin/env python3
"""Effective-variant verification (issue #160).

A route named `openai/sol#high` must not silently run at the model default.
After a native session exists, the runner asks the deployment's probe command
what variant the agent actually recorded and journals `model.degraded` on a
mismatch - visible in `codic status` and `codic agents`, never a silent
degradation. Probes are best-effort: bounded retries, never a gate.

Run: python3 tests/test_variant_probe.py
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner, read_variant_probes  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}

CAP = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.sol_high]
family = "s"
provider = "p"
cost = "free"
agent_model = "openai/sol#high"
agent = "a"
[models.plain]
family = "s"
provider = "p"
cost = "free"
agent_model = "openai/plain"
agent = "a"
[coding_agents.a]
launch = "true"
variant_probe = '{probe}'
[roles.implementer]
models = ["sol_high"]
[roles.reviewer]
models = ["sol_high"]
independent_of = ["implementer"]
[roles.approver]
models = ["sol_high"]
independent_of = ["implementer", "reviewer"]
[roles.integrator]
models = ["sol_high"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-vp-"))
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
    def live(self, name):
        return False

    def status(self, name):
        return "gone"


class FakeBackend:
    name = "herdr"

    def __init__(self):
        self.agents = FakeAgents()

    def available(self):
        return True


def rig(tmp, probe="echo unknown"):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP.format(probe=probe))
    c = Controller(f)
    r = Runner(c, FakeBackend(), cwd=str(tmp / "repo"),
               bin_path=str(REPO / "bin" / "codic"))
    c.add_ticket("add-1", "T1", title="t", role="implementer", question="Q?",
                 acceptance="true", files=["a.py"], deps=[], actor=MAINT)
    return f, c, r


def intent(r, *, model="sol_high", session="w-1", ticket="T1"):
    r.intents.record(f"i-{session}", kind="worker", ticket=ticket,
                     session=session, cmd=[], cwd="/tmp",
                     env={"model": model, "worker": session})


# -- verdicts ------------------------------------------------------------------

def t_mismatch_journals_degraded(tmp):
    f, c, r = rig(tmp, probe="echo low")
    intent(r)
    r._probe_variants()
    t = c.state().get("T1")
    assert t.degraded == {"session": "w-1", "model": "openai/sol#high",
                          "requested": "high", "effective": "low"}, t.degraded
    assert read_variant_probes(f)["w-1"].get("done")
    # one verdict per session: repeating changes nothing
    r._probe_variants()
    assert c.state().get("T1").degraded["effective"] == "low"
    # projection surfaces it (status/agents read this)
    assert t.projection()["model_degraded"]["effective"] == "low"


def t_match_is_silent_and_done(tmp):
    f, c, r = rig(tmp, probe="echo high")
    intent(r)
    r._probe_variants()
    assert c.state().get("T1").degraded == {}
    assert read_variant_probes(f)["w-1"] == {"done": True,
                                             "effective": "high"}


def t_no_variant_and_no_probe_skip(tmp):
    f, c, r = rig(tmp, probe="echo low")
    intent(r, model="plain", session="w-2")   # no #variant in the spec
    intent(r, session="w-1")                  # variant but probe answers low?
    r._probe_variants()
    notes = read_variant_probes(f)
    # #292: a plain (variant-less) spec still probes for model identity
    # when a probe is configured; a variant-only reply records effective
    # without any model verdict.
    assert notes["w-2"].get("done") and notes["w-2"].get("effective") == "low", notes
    assert notes["w-1"].get("done")                    # probe ran once


def t_probe_absent_after_five_tries_gives_up(tmp):
    f, c, r = rig(tmp, probe="echo unknown")
    intent(r)
    for _ in range(5):
        r._probe_variants()
    assert c.state().get("T1").degraded == {}          # never guessed
    n = read_variant_probes(f)["w-1"]
    assert n.get("done") and n.get("gave_up"), n
    r._probe_variants()                                # stays done
    assert read_variant_probes(f)["w-1"].get("gave_up")


def t_failing_command_retries_then_gives_up(tmp):
    f, c, r = rig(tmp, probe="exit 3")
    intent(r)
    for _ in range(5):
        r._probe_variants()
    n = read_variant_probes(f)["w-1"]
    assert n.get("done") and n.get("gave_up"), n
    assert c.state().get("T1").degraded == {}


def t_bad_template_dropped_not_crash(tmp):
    f, c, r = rig(tmp)
    r.c.capacity.coding_agents["a"]["variant_probe"] = "echo {bogus}"
    intent(r)
    r._probe_variants()
    n = read_variant_probes(f)["w-1"]
    assert n.get("done") and n.get("bad_template"), n
    assert c.state().get("T1").degraded == {}


def t_placeholders_expand(tmp):
    f, c, r = rig(tmp, probe='echo "{name}|{model}|{requested}"')
    intent(r)
    r._probe_variants()
    # effective is the whole rendered line, which differs from "high"
    t = c.state().get("T1")
    assert t.degraded["effective"] == "w-1|openai/sol|high", t.degraded


def t_replay_survives(tmp):
    f, c, r = rig(tmp, probe="echo medium")
    intent(r)
    r._probe_variants()
    fresh = Controller(f)                 # full replay from the journal
    assert fresh.state().get("T1").degraded["effective"] == "medium"


def t_retry_idempotent_op(tmp):
    f, c, r = rig(tmp, probe="echo low")
    intent(r, session="w-9")
    o = c.model_degraded("mdeg-w-9", "T1", session="w-9",
                         model="openai/sol#high", requested="high",
                         effective="low",
                         actor={"role": "controller", "id": "runner"})
    assert o.seq > 0
    o2 = c.model_degraded("mdeg-w-9", "T1", session="w-9",
                          model="openai/sol#high", requested="high",
                          effective="low",
                          actor={"role": "controller", "id": "runner"})
    assert o2.deduped


if __name__ == "__main__":
    for name, fn in [
        ("mismatch journals degraded", t_mismatch_journals_degraded),
        ("match is silent and done", t_match_is_silent_and_done),
        ("no variant / no probe skip", t_no_variant_and_no_probe_skip),
        ("silent probe gives up after five", t_probe_absent_after_five_tries_gives_up),
        ("failing command retries then gives up",
         t_failing_command_retries_then_gives_up),
        ("bad template dropped not crash", t_bad_template_dropped_not_crash),
        ("placeholders expand", t_placeholders_expand),
        ("replay survives", t_replay_survives),
        ("retry idempotent op", t_retry_idempotent_op),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
