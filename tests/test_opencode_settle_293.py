#!/usr/bin/env python3
"""OpenCode startup settle + mismatch classification (#293).

HerdrAgents.prompt() must wait out the per-directory config
application window before the FIRST prompt to an opencode session:
interactive_ready alone can precede config.updated/model.updated/
agent.updated landing on the server, and a session created in that
window binds the global fallback model. The settle applies once per
opencode session (first prompt only), is configurable, and never
delays later prompts.

Separately, a #292 model-mismatch protocol failure is a launcher
startup race (infra), not ticket work product failure: it must not
charge the consecutive-failure chain that pauses dispatch behind
`dec-attempt_loop`.

Run: python3 -B tests/test_opencode_settle_293.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic_fleet  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import attloop  # noqa: E402
from codic_fleet.harness import HerdrAgents  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
FAILURES: list[str] = []

CAP = """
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
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-293-"))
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


def t_first_prompt_settles_for_opencode(tmp):
    h = HerdrAgents(settle_secs=0.4)
    h._ensure_workspace = lambda cwd=".": "w-test"  # noqa: SLF001
    sent = []

    def fake_json(argv, timeout=120):
        sent.append(list(argv))
        if argv[:2] == ["tab", "create"]:
            return {"result": {"root_pane": {"pane_id": "w1:p1"}}}
        return {"result": {}}
    h._json = fake_json  # noqa: SLF001
    h.get = lambda name: {"interactive_ready": True, "agent_status": "idle"}  # noqa: SLF001
    h.start("sess-a", "opencode", str(tmp), args=["--auto"], label="probe")
    t0 = time.monotonic()
    h.prompt("sess-a", "first prompt")
    first_elapsed = time.monotonic() - t0
    assert first_elapsed >= 0.35, \
        f"first opencode prompt must settle first, took {first_elapsed:.2f}s"
    t0 = time.monotonic()
    h.prompt("sess-a", "second prompt")
    second_elapsed = time.monotonic() - t0
    assert second_elapsed < 0.3, \
        f"later prompts must not settle again, took {second_elapsed:.2f}s"
    # non-opencode kinds never settle
    h.start("sess-b", "omp", str(tmp), args=[], label="probe")
    t0 = time.monotonic()
    h.prompt("sess-b", "first prompt")
    assert time.monotonic() - t0 < 0.3


def rig(tmp: Path) -> tuple[Codic, Controller]:
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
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
    return f, c


def t_mismatch_reason_does_not_charge_loop(tmp):
    f, c = rig(tmp)
    for i in range(3):
        cl = c.claim(f"cl-{i}", "T1", worker="w-1", actor=IMPL, session="s-1")
        c.attempt_fail(
            f"af-mm-{i}", "T1", worker="w-1",
            lease_epoch=cl.result["lease_epoch"],
            reason=("protocol failure: session model mismatch: assigned "
                    "LocalLLAMA/mistral#high, actual "
                    "openrouter/moonshotai/kimi-k3.1-pro#max (#292)"),
            actor=IMPL)
    t = c.state().get("T1")
    assert attloop.blocked(t) is None, \
        f"launcher-race mismatches must not park dispatch: {t.fail_chain}"


def t_ordinary_failures_still_charge_loop(tmp):
    f, c = rig(tmp)
    for i in range(3):
        cl = c.claim(f"cl-{i}", "T1", worker="w-1", actor=IMPL, session="s-1")
        c.attempt_fail(f"af-{i}", "T1", worker="w-1",
                       lease_epoch=cl.result["lease_epoch"],
                       reason="protocol failure: session exited without "
                              "a valid submission", actor=IMPL)
    t = c.state().get("T1")
    assert attloop.blocked(t) is not None, \
        "ordinary protocol failures still charge the loop"


if __name__ == "__main__":
    for fn in [
        t_first_prompt_settles_for_opencode,
        t_mismatch_reason_does_not_charge_loop,
        t_ordinary_failures_still_charge_loop,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
