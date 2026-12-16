#!/usr/bin/env python3
"""Planner JSON extraction must survive transport artifacts (issue #262).

`opencode run` renders TUI content (ANSI, redraws, prompt echoes) into
stdout, so extract_json cannot trust the first fence pair or a single
json.loads attempt: a broken fence region must not skip the raw_decode
fallback, every fence candidate must be tried, and an unterminated final
fence must still yield the object. plan_from_spec gets exactly one nudge
retry before abandoning a planning pass.

Run: python3 tests/test_planner_extract_262.py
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

from codic.capacity import Capacity  # noqa: E402
from codic_fleet import agent_worker as aw  # noqa: E402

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
[harness]
idle_grace_secs = 0
correction_grace_secs = 0
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""

PLAN_OBJ = {"objectives": [], "add": [{"id": "T1"}, {"id": "T2"}], "amend": []}
VALID_PLAN = "```json\n" + json.dumps(PLAN_OBJ) + "\n```"

# TUI transport noise of the kind opencode run leaves in stdout: cursor
# saves, spinner redraws, line clears.
ANSI = ("\x1b[?25l\x1b[1G\x1b[K⠋ thinking...\r\x1b[1G\x1b[K⠙ thinking...\r"
        "\x1b[?25h\x1b[0m\x1b[1;32m✔ done\x1b[0m\r\n")


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-extract-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except (AssertionError, SystemExit) as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  FAIL {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp):
    """Git repo with SPEC.md and capacity.toml, for plan_from_spec tests."""
    (tmp / "SPEC.md").write_text("# Spec\nBuild the thing.\n")
    (tmp / "capacity.toml").write_text(CAP)
    git(tmp, "init", "-q")
    git(tmp, "branch", "-M", "main")
    git(tmp, "add", "-A")
    git(tmp, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    return tmp


# -- extract_json hardening ---------------------------------------------------

def t_plain_fence(tmp):
    assert aw.extract_json(VALID_PLAN) == PLAN_OBJ


def t_bare_json(tmp):
    assert aw.extract_json('prefix {"a": 1} suffix') == {"a": 1}


def t_ansi_noise(tmp):
    assert aw.extract_json(ANSI + VALID_PLAN + ANSI) == PLAN_OBJ


def t_broken_fence_then_valid(tmp):
    # The #262 core: an earlier fence region fails json.loads; the old code
    # returned {} there without trying the fallback or the next candidate.
    text = ("```json\n{\"add\": [broken\n```\n\nsure, here it is:\n"
            + VALID_PLAN)
    assert aw.extract_json(text) == PLAN_OBJ


def t_fence_trailing_junk(tmp):
    text = '```json\n{"a": 1}\n\nand some trailing prose inside the fence\n```'
    assert aw.extract_json(text) == {"a": 1}


def t_unclosed_fence(tmp):
    text = "```json\n" + json.dumps(PLAN_OBJ)  # output cut before the close
    assert aw.extract_json(text) == PLAN_OBJ


def t_no_json(tmp):
    assert aw.extract_json("no json here at all") == {}
    assert aw.extract_json("") == {}


def t_issue_scenario(tmp):
    # Reconstruction of the reported stdout: prompt echo containing a
    # ```bash example, spinner/ANSI redraws, then the agent's final
    # message with a valid 26-proposal fence.
    adds = [{"id": f"T{n}"} for n in range(1, 27)]
    body = json.dumps({"objectives": [], "add": adds, "amend": []}, indent=2)
    # A cursor-only redraw lands INSIDE the fenced region: the old code
    # captured the region, json.loads choked on the ESC bytes, and the
    # fallback was skipped - the exact reported failure.
    redraw = "\x1b[2K\x1b[1G\x1b[?25h"
    plan = "```json\n" + body.replace('\n  "amend"', redraw + '\n  "amend"') \
                             + "\n```"
    text = ("Output ONLY a fenced ```json block of the form ...\n"
            "```bash\ncodic status\n```\n"
            + ANSI + "I have decomposed the spec.\n" + ANSI + plan + ANSI)
    data = aw.extract_json(text)
    assert len(data.get("add") or []) == 26, data


# -- plan_from_spec nudge retry -----------------------------------------------

def scripted_agent(scripted, calls):
    def fake(cap, model, prompt, cwd):
        calls.append(prompt)
        return scripted.pop(0)
    return fake


def run_plan(tmp, scripted):
    calls: list[str] = []
    orig_run, orig_cap = aw._run_agent, aw._cap
    aw._run_agent = scripted_agent(scripted, calls)
    aw._cap = lambda: Capacity.load(tmp / "capacity.toml")
    try:
        data = aw.plan_from_spec([tmp / "SPEC.md"], tmp)
        return data, calls
    finally:
        aw._run_agent, aw._cap = orig_run, orig_cap


def t_plan_extracts_through_ansi(tmp):
    tmp = rig(tmp)
    data, calls = run_plan(tmp, [(0, ANSI + VALID_PLAN, "")])
    assert len(data.get("add") or []) == 2, data
    assert len(calls) == 1, "parseable output must not trigger a nudge"


def t_plan_nudge_retry(tmp):
    tmp = rig(tmp)
    prose = "I analyzed the spec and described my proposals in prose above."
    data, calls = run_plan(tmp, [(0, prose, ""), (0, VALID_PLAN, "")])
    assert len(data.get("add") or []) == 2, data
    assert len(calls) == 2, "unparseable output must get exactly one nudge"
    assert "ONLY" in calls[1], f"nudge must demand the JSON block: {calls[1][:200]}"
    assert prose in calls[1], "nudge must carry the previous response back"


def t_plan_abandons_after_nudge(tmp):
    tmp = rig(tmp)
    prose = "prose again, no JSON"
    try:
        run_plan(tmp, [(0, prose, ""), (0, prose, "")])
    except SystemExit as e:
        assert "no JSON proposals" in str(e)
        return
    raise AssertionError("second unparseable pass must abandon the pass")


def t_plan_empty_output_no_nudge(tmp):
    # Nothing to re-emit: an empty first response must not burn a second
    # agent session.
    tmp = rig(tmp)
    calls: list[str] = []
    orig_run, orig_cap = aw._run_agent, aw._cap
    aw._run_agent = scripted_agent([(0, "", "")], calls)
    aw._cap = lambda: Capacity.load(tmp / "capacity.toml")
    try:
        try:
            aw.plan_from_spec([tmp / "SPEC.md"], tmp)
            raise AssertionError("empty output must abandon the pass")
        except SystemExit:
            pass
    finally:
        aw._run_agent, aw._cap = orig_run, orig_cap
    assert len(calls) == 1, f"empty output must not trigger a nudge: {len(calls)}"


if __name__ == "__main__":
    for fn in [t_plain_fence, t_bare_json, t_ansi_noise,
               t_broken_fence_then_valid, t_fence_trailing_junk,
               t_unclosed_fence, t_no_json, t_issue_scenario,
               t_plan_extracts_through_ansi, t_plan_nudge_retry,
               t_plan_abandons_after_nudge, t_plan_empty_output_no_nudge]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
