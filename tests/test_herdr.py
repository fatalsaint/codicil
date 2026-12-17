#!/usr/bin/env python3
"""Herdr backend targeting + lifecycle proof.

Run: python3 tests/test_herdr.py

The defect this guards: a command launched without an explicit pane lands in
whatever Herdr pane is focused, i.e. the operator's active workspace. These
tests drive HerdrBackend against a fake `herdr` that records every argv, and
assert the backend (a) uses a dedicated workspace, (b) never steals focus,
(c) always runs the worker in an explicit pane it created, (d) reuses an
existing workspace instead of creating a duplicate, (e) derives liveness from
the pane's foreground process (a running command is live, an idle shell is
not), and (f) closes only the pane it created on terminate.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet.backend import HerdrBackend  # noqa: E402

FAILURES: list[str] = []

FAKE = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ["FAKE_HERDR_LOG"]
argv = sys.argv[1:]
with open(log, "a") as fh:
    fh.write(json.dumps(argv) + "\n")
def out(d): print(json.dumps(d)); sys.exit(0)
cmd = argv
# strip a leading --session <name> global prefix before matching subcommands
if len(cmd) >= 2 and cmd[0] == "--session":
    cmd = cmd[2:]
if cmd[:2] == ["workspace", "list"]:
    ws = json.loads(os.environ.get("FAKE_HERDR_WS", "[]"))
    out({"result": {"workspaces": ws}})
if cmd[:2] == ["workspace", "create"]:
    out({"result": {"workspace": {"workspace_id": "w9"},
                    "tab": {"tab_id": "w9:t1"},
                    "root_pane": {"pane_id": "w9:p1"}}})
if cmd[:2] == ["tab", "create"]:
    out({"result": {"tab": {"tab_id": "w9:t2"},
                    "root_pane": {"pane_id": "w9:p2"}}})
if cmd[:2] == ["pane", "process-info"]:
    shell = int(os.environ.get("FAKE_HERDR_SHELL", "100"))
    fg = int(os.environ.get("FAKE_HERDR_FG", "200"))
    out({"result": {"process_info": {
        "shell_pid": shell, "pane_id": cmd[-1],
        "foreground_processes": [{"pid": fg, "name": "codic"}]}}})
if cmd[:2] in (["pane", "run"], ["pane", "close"]):
    out({"result": {}})
out({"result": {}})
'''


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-herdr-"))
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


def fake_herdr(tmp: Path, *, workspaces="[]"):
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    exe = bindir / "herdr"
    exe.write_text(FAKE)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP)
    log = tmp / "calls.jsonl"
    log.touch()
    os.environ["PATH"] = f"{bindir}{os.pathsep}{os.environ['PATH']}"
    os.environ["FAKE_HERDR_LOG"] = str(log)
    os.environ["FAKE_HERDR_WS"] = workspaces
    return log


def calls(log: Path) -> list[list[str]]:
    return [json.loads(l) for l in log.read_text().splitlines() if l.strip()]


def t_launch_targets_explicit_pane(tmp):
    log = fake_herdr(tmp)
    be = HerdrBackend(workspace="codic", track_dir=tmp / "track")
    be.launch("impl-1", ["python3", "codic", "worker"], "/proj", {"CODIC_TICKET": "1"})
    cs = calls(log)
    # dedicated workspace created, unfocused
    ws_create = [c for c in cs if c[:2] == ["workspace", "create"]]
    assert ws_create, "must create the dedicated workspace"
    assert "--label" in ws_create[0] and "codic" in ws_create[0]
    assert "--no-focus" in ws_create[0], "workspace create must not steal focus"
    # a tab created IN that workspace, unfocused, with the project cwd + env
    tab = [c for c in cs if c[:2] == ["tab", "create"]]
    assert tab, "must create a tab for the worker"
    assert "--workspace" in tab[0] and "w9" in tab[0], tab[0]
    assert "--no-focus" in tab[0], "tab create must not steal focus"
    assert "--cwd" in tab[0] and "/proj" in tab[0]
    assert "--env" in tab[0] and "CODIC_TICKET=1" in tab[0]
    # the command runs in the EXPLICIT pane the tab returned
    run = [c for c in cs if c[:2] == ["pane", "run"]]
    assert run, "must run the worker command"
    assert run[0][2] == "w9:p2", f"pane run MUST name the created pane, got {run[0]}"
    assert "codic worker" in run[0][3], run[0]
    # no pane run may target a pane other than the one we created
    assert all(c[2] == "w9:p2" for c in run)


def t_reuses_existing_workspace(tmp):
    log = fake_herdr(tmp, workspaces=json.dumps([{"label": "codic", "workspace_id": "w9"}]))
    be = HerdrBackend(workspace="codic", track_dir=tmp / "track")
    be.launch("impl-2", ["true"], "/proj", {})
    cs = calls(log)
    assert not [c for c in cs if c[:2] == ["workspace", "create"]], \
        "must reuse the existing workspace, not create a duplicate"
    tab = [c for c in cs if c[:2] == ["tab", "create"]]
    assert tab and "--workspace" in tab[0] and "w9" in tab[0]


def t_launch_records_pane(tmp):
    log = fake_herdr(tmp)
    be = HerdrBackend(workspace="codic", track_dir=tmp / "track")
    res = be.launch("impl-3", ["true"], "/proj", {})
    assert res["pane"] == "w9:p2" and res["workspace"] == "w9", res
    # the name->pane mapping is persisted so a restart can reconcile it
    rec = json.loads((tmp / "track" / "impl-3.json").read_text())
    assert rec["pane"] == "w9:p2", rec
    assert be.list_sessions() == ["impl-3"]


def t_live_is_foreground_process(tmp):
    fake_herdr(tmp)
    be = HerdrBackend(workspace="codic", track_dir=tmp / "track")
    (tmp / "track").mkdir(exist_ok=True)
    (tmp / "track" / "w-1.json").write_text(json.dumps({"pane": "w9:p2"}))
    # a command running (foreground pid != shell pid) is live
    os.environ["FAKE_HERDR_SHELL"] = "100"
    os.environ["FAKE_HERDR_FG"] = "200"
    assert be.live("w-1") is True
    # the shell back at its prompt (foreground pid == shell pid) is not live
    os.environ["FAKE_HERDR_FG"] = "100"
    assert be.live("w-1") is False
    # an untracked name is never live
    assert be.live("nope") is False


def t_terminate_closes_only_our_pane(tmp):
    log = fake_herdr(tmp)
    be = HerdrBackend(workspace="codic", track_dir=tmp / "track")
    be.launch("impl-4", ["true"], "/proj", {})
    be.terminate("impl-4")
    cs = calls(log)
    close = [c for c in cs if c[:2] == ["pane", "close"]]
    assert close and close[0][2] == "w9:p2", close
    assert be.list_sessions() == [], "terminate must drop the tracking record"


def t_session_prefix(tmp):
    log = fake_herdr(tmp)
    be = HerdrBackend(session="codic-demo", workspace="codic", track_dir=tmp / "track")
    be.launch("impl-5", ["true"], "/proj", {})
    # every call must carry the --session prefix so it never touches the
    # operator's default session
    for c in calls(log):
        assert c[:2] == ["--session", "codic-demo"], c


def t_native_agent_args(tmp):
    from codic_fleet.agent_worker import native_agent_args

    class OmpCap:
        # data-shaped fake: fleet_capacity reads parsed config, not methods
        models = {"impl": {"agent_model": "opencode-go/deepseek-v4.1-flash",
                           "agent": "omp"}}
        coding_agents = {"omp": {"cli_model": True, "model_flag": "--model",
                                 "extra_args": ["--auto-approve"]}}
        coding_agent_default = ""

    assert native_agent_args(OmpCap(), "impl") == [
        "--model", "opencode-go/deepseek-v4.1-flash", "--auto-approve"]

    class OpencodeCap:
        models = {"impl": {"agent_model": "opencode-go/deepseek-v4.1-flash#low",
                           "agent": "opencode"}}
        coding_agents = {"opencode": {"model_flag": "--model",
                                      "extra_args": ["--auto"]}}
        coding_agent_default = ""

    # #169: extra_args belong to the launcher, not the model flag - the
    # opencode TUI lost its --auto when args were gated on cli_model.
    assert native_agent_args(OpencodeCap(), "impl") == ["--auto"], \
        "opencode must not receive a TUI --model argument, but keeps flags"


def t_write_agent_model_config(tmp):
    """The interactive TUI drops '#variant' on the top-level model string
    for some models (Sol#high silently recorded medium). The emitted
    per-clone config must carry the variant on the agent-scoped entry and
    keep a plain model at top level for headless paths."""
    import json
    from codic_fleet.runner import Runner

    class Cap:
        models = {"sol": {"agent_model": "openai/gpt-6.1-sol#high",
                          "agent": "opencode"},
                  "luna": {"agent_model": "openai/gpt-5.2-luna#max",
                           "agent": "opencode"},
                  "plain": {"agent_model": "anthropic/claude-x",
                            "agent": "opencode"},
                  "none": {"agent_model": None, "agent": "opencode"}}
        coding_agents = {"opencode": {"default_agent": "ship"}}
        coding_agent_default = ""

    class C:
        capacity = Cap()

    fake = type("R", (), {"c": C(),
                          "_write_agent_model": Runner._write_agent_model})()

    def emit(m):
        d = tmp / m
        d.mkdir()
        fake._write_agent_model(d, m)
        p = d / "opencode.json"
        return json.loads(p.read_text()) if p.exists() else None

    sol = emit("sol")
    assert sol["model"] == "openai/gpt-6.1-sol", sol
    assert sol["agent"]["ship"] == {"model": "openai/gpt-6.1-sol",
                                    "variant": "high"}, sol
    # #169 root cause: an operator-level default_agent (e.g. an unprovisioned
    # "orchestrator") silently overrode every session; the clone config pins
    # the launcher's declared agent unconditionally.
    assert sol["default_agent"] == "ship", sol
    assert emit("luna")["agent"]["ship"]["variant"] == "max"
    plain = emit("plain")
    assert plain["model"] == "anthropic/claude-x"
    assert plain["agent"]["ship"] == {"model": "anthropic/claude-x"}, plain
    assert plain["default_agent"] == "ship"
    # #192 fail closed: an unbound agent model must never launch without a
    # project pin - that is the silent fallback to the operator's global
    # (possibly metered) config.
    try:
        emit("none")
        raise AssertionError("no bound agent model must refuse, not skip")
    except RuntimeError as e:
        assert "refusing to launch without a project pin" in str(e), e


def t_boot_planner_gets_project_pin(tmp):
    # #194: codic boot launches the planner pane through native_agent_args,
    # which carries no --model for config-file launchers (cli_model=false).
    # Without the per-project opencode.json the TUI drafted the plan on the
    # operator's global (possibly metered) model with nothing surfacing it.
    import json
    from codic import cli
    from codic_fleet import harness, cli as fcli
    from codic.controller import Controller
    from codic.paths import Codic

    cap_txt = """
[pool]
global = 1
[providers.p]
available = true
quota = "available"
[models.pm]
family = "pf"
provider = "p"
cost = "free"
agent_model = "local/planner#low"
agent = "oc"
[roles.planner]
models = ["pm"]
[coding_agents.oc]
launch = ["opencode", "run"]
cli_model = false
extra_args = ["--auto"]
default_agent = "ship"
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(cap_txt)
    spec = tmp / "SPEC.md"
    spec.write_text("# build a thing\n")
    starts: list = []
    pins: list = []

    class FakeH:
        def __init__(self, session="", workspace="", start_timeout_secs=60):
            pass

        def start(self, name, kind, cwd, args=None, label=""):
            starts.append((name, kind, str(cwd), list(args or [])))
            pin = Path(cwd) / "opencode.json"
            pins.append(json.loads(pin.read_text()) if pin.exists() else None)

        def prompt(self, name, text):
            pass

        def press_enter(self, name):
            pass

        def read(self, name, n):
            return '```json\n{"add": []}\n```'

        def get(self, name):
            return {"agent_status": "exited"}

        def stop(self, name):
            pass

    real_h = harness.HerdrAgents
    harness.HerdrAgents = FakeH
    try:
        fcli._plan_native(f, Controller(f), [spec])
    finally:
        harness.HerdrAgents = real_h
    assert starts, "planner pane launched"
    assert starts[0][3] == ["--auto"], "config launcher takes no --model arg"
    cfg = pins[0]
    assert cfg, "the planner base dir had no project pin: global fallback"
    assert cfg["model"] == "local/planner", cfg
    assert cfg["agent"]["ship"] == {"model": "local/planner",
                                    "variant": "low"}, cfg
    assert cfg["default_agent"] == "ship", cfg


def t_press_enter(tmp):
    log = fake_herdr(tmp)
    from codic_fleet.harness import HerdrAgents
    h = HerdrAgents(workspace="codic")
    h.press_enter("impl-1")
    cs = calls(log)
    assert ["agent", "send-keys", "impl-1", "Enter"] in cs, cs


def t_prompt_oversize_rides_file(tmp):
    """#271: the herdr CLI receives the prompt as ONE argv string; past
    MAX_ARG_STRLEN (128 KiB) exec dies with OSError(7) E2BIG and the stage
    retried identically forever. The adapter's supported transport is a
    spool file: the full prompt rides the file verbatim (byte-measured,
    multibyte counts larger), argv carries only a pointer, and the spool
    is bounded - retire clears the session's file, the sweep reaps stale
    ones, concurrent sessions never collide."""
    log = fake_herdr(tmp)
    from codic_fleet.harness import HerdrAgents, _PROMPT_ARGV_LIMIT
    spool = tmp / "spool"
    h = HerdrAgents(workspace="codic", spool_dir=spool)
    h.prompt("impl-1", "small prompt")
    sent = [c for c in calls(log) if c[:2] == ["agent", "prompt"]]
    assert sent and sent[-1][3] == "small prompt", \
        "small prompts must ride argv unchanged"
    big = "é" * (_PROMPT_ARGV_LIMIT + 1)   # 2 bytes/char: bytes > chars
    h.prompt("impl-2", big)
    sent = [c for c in calls(log) if c[:2] == ["agent", "prompt"]]
    last = sent[-1]
    assert len(last[3].encode("utf-8")) < 4096, \
        f"oversized prompt still rode argv ({len(last[3])} chars)"
    assert "Read the file" in last[3]
    path = last[3].split()[3]   # "Read the file <path> in full ..."
    assert path == str(spool / "impl-2.md"), "spool is per-session"
    assert Path(path).read_text(encoding="utf-8") == big, \
        "the file must carry the full prompt verbatim"
    # re-prompt supersedes the same session's spool (pointer names it)
    h.prompt("impl-2", "x" * (_PROMPT_ARGV_LIMIT + 1))
    # retire-time cleanup
    h.clear_spool("impl-2")
    assert not Path(path).exists(), "retire must reclaim the session spool"
    # crash-safety sweep: stale files reaped, fresh ones kept
    stale = spool / "ghost.md"
    stale.write_text("x")
    old = time.time() - 7 * 3600
    os.utime(stale, (old, old))
    h.prompt("impl-3", "x" * (_PROMPT_ARGV_LIMIT + 1))
    assert not stale.exists(), "the sweep must reap stale spools"
    assert (spool / "impl-3.md").exists(), "fresh spools must survive"
    # concurrent launches: distinct sessions, distinct spools
    import threading
    errs: list = []

    def go(n):
        try:
            h.prompt(f"par-{n}", (f"payload-{n}-") * 40000)
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=go, args=(n,)) for n in (1, 2)]
    for th in ts:
        th.start()
    for th in ts:
        th.join()
    assert not errs, errs
    assert "payload-1-" in (spool / "par-1.md").read_text()
    assert "payload-2-" in (spool / "par-2.md").read_text()


def t_backend_scoping_fails_safe(tmp):
    from codic_fleet.harness import AgentBackend

    class FakeAgents:
        def __init__(self, ws):
            self.ws = ws
        def list(self):
            return {"orchestrator": {"workspace_id": "w1"},
                    "impl-a": {"workspace_id": "w1"},
                    "impl-b": {"workspace_id": "w2"},
                    "mine": {"workspace_id": "wF"}}
        def workspace_id(self):
            return self.ws
        def live(self, n):
            return True
        def terminate(self, n):
            raise AssertionError(f"must not terminate {n}")

    be = AgentBackend(workspace="codic")
    be.agents = FakeAgents(None)
    assert be.list_sessions() == [], "an unresolved workspace must match NOTHING"
    be.agents = FakeAgents("wF")
    assert be.list_sessions() == ["mine"], be.list_sessions()


def t_prompt_submission_contract(tmp):
    """Agents are never responsible for marker destinations: prompts embed
    the controller-issued submission command and forbid treating chat or
    files as authority (sampler incidents: relative marker paths resolved
    against the wrong repository root)."""
    import os
    from codic_fleet import agent_worker as aw
    os.environ["CODIC_ROOT"] = str(tmp / ".codic")
    try:
        t = {"title": "x", "question": "q", "acceptance": "a",
             "objective": "m1", "files": [], "deps": [], "role": "implementer"}
        cmd = "python3 /bin/codic --codic /r verdict T1 accept|reject --op x"
        p = aw.review_prompt("T1", t, "c", "", "", submit_cmd=cmd)
        assert cmd in p and "authoritative submission" in p
        assert ".codic/decision" not in p and "current working directory" not in p
        p = aw.approve_prompt("T1", t, "c", "", "", submit_cmd=cmd)
        assert cmd in p and ".codic/decision" not in p
        p = aw.acceptance_prompt("T1", t, "", "", True, "", submit_cmd=cmd)
        assert cmd in p and "acceptance.json" not in p
        p = aw.implement_prompt("T1", t, "", attempt_fail_cmd=cmd)
        assert cmd in p and ".codic/DONE" not in p
        assert "controller commits" in p
    finally:
        os.environ.pop("CODIC_ROOT", None)


if __name__ == "__main__":
    for name, fn in [
        ("launch targets explicit pane", t_launch_targets_explicit_pane),
        ("reuses existing workspace", t_reuses_existing_workspace),
        ("launch records pane handle", t_launch_records_pane),
        ("liveness from foreground process", t_live_is_foreground_process),
        ("terminate closes only our pane", t_terminate_closes_only_our_pane),
        ("session prefix on every call", t_session_prefix),
        ("backend scoping fails safe", t_backend_scoping_fails_safe),
        ("native agent args by kind", t_native_agent_args),
        ("agent model config carries the variant", t_write_agent_model_config),
        ("boot planner gets project pin (#194)", t_boot_planner_gets_project_pin),
        ("explicit enter after prompt", t_press_enter),
        ("oversized prompt rides a file (#271)", t_prompt_oversize_rides_file),
        ("prompt submission contract", t_prompt_submission_contract),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print("ALL PASSED")
