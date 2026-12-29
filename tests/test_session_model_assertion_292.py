#!/usr/bin/env python3
"""Post-launch session model assertion (#292).

Per-role model pins are written before start, but a server-hosted
OpenCode session can still resolve a different (global/recent, possibly
paid) model, silently breaking role separation while Codicil records
the assigned model. The variant probe already reads the effective
model of live sessions during finalization; when the probe reports a
full provider/model that differs from the assigned agent_model, the
runner now stops the session and fences the attempt (protocol fail,
guard-bounded) instead of letting work continue on the wrong model.
Variant-only probe replies keep the existing degraded-only behavior,
and sessions without a configured probe are unchanged.

Run: python3 -B tests/test_session_model_assertion_292.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic_fleet  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
FAILURES: list[str] = []


class Agents:
    def __init__(self):
        self.statuses: dict[str, str] = {}
        self.stopped: list[str] = []
        self.prompts: list[tuple[str, str]] = []

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        self.prompts.append((name, text))

    def start(self, *a, **k):
        pass

    def stop(self, name):
        self.stopped.append(name)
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-292-"))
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


def rig(tmp: Path, probe_text: str | None):
    probe = tmp / "probe.txt"
    if probe_text is not None:
        probe.write_text(probe_text)
    cap = f"""
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.free]
family = "f"
provider = "p"
cost = "free"
agent_model = "LocalLLAMA/mistral#high"
agent = "opencode"
[roles.implementer]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
[harness]
idle_grace_secs = 1
correction_grace_secs = 1
[coding_agents.opencode]
launch = "opencode --auto"
"""
    if probe_text is not None:
        cap += f'variant_probe = "cat {probe}"\n'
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
    codic_fleet.install(c)
    c.add_ticket("add-T1", "T1", title="t", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 actor=MAINT)
    cl = c.claim("cl-T1", "T1", worker="w-T1", actor=IMPL, session="w-T1")
    ep = cl.result["lease_epoch"]
    agents = Agents()
    agents.statuses["w-T1"] = "idle"
    r = Runner(c, Backend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.intents.record("launch-T1-1", kind="worker", ticket="T1",
                     session="w-T1", cmd=[], cwd=str(f.repo),
                     env={"model": "free", "worker": "w-T1"}, lease_epoch=ep)
    return f, c, r, agents


def event_types(f):
    return [json.loads(p.read_text())["type"]
            for p in sorted((f.state / "events").glob("*.json"))]


def t_model_mismatch_stops_and_fences(tmp):
    f, c, r, agents = rig(tmp, "openrouter/moonshotai/kimi-k3.1-pro#max\n")
    r._finalize_agents()
    assert "w-T1" in agents.stopped, \
        "a wrong-model session must be stopped, not left running"
    assert "w-T1" not in r.intents.by_session(), \
        "the mismatched intent must be retired"
    t = c.state().get("T1")
    assert t.status != "implementing", \
        f"attempt must be fenced, got {t.status}"
    assert "model.degraded" in event_types(f)


def t_model_match_continues(tmp):
    f, c, r, agents = rig(tmp, "LocalLLAMA/mistral#high\n")
    r._finalize_agents()
    assert agents.stopped == [], agents.stopped
    assert "w-T1" in r.intents.by_session()
    assert c.state().get("T1").status == "implementing"
    assert "model.degraded" not in event_types(f)


def t_variant_only_mismatch_degrades_only(tmp):
    f, c, r, agents = rig(tmp, "medium\n")
    r._finalize_agents()
    assert agents.stopped == [], \
        "variant-only mismatch keeps the degraded-only behavior"
    assert c.state().get("T1").status == "implementing"
    assert "model.degraded" in event_types(f)


def t_no_probe_configured_unchanged(tmp):
    f, c, r, agents = rig(tmp, None)
    r._finalize_agents()
    assert agents.stopped == []
    assert "w-T1" in r.intents.by_session()


if __name__ == "__main__":
    for fn in [
        t_model_mismatch_stops_and_fences,
        t_model_match_continues,
        t_variant_only_mismatch_degrades_only,
        t_no_probe_configured_unchanged,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
