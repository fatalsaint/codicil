"""codic.harness — native Herdr agent launch and observation.

Reuses Codicil V1's Herdr mechanism: named agents started in explicit panes,
prompted through Herdr, and read back through Herdr. This is the visible
counterpart of the headless worker wrapper: the operator can list, get, read,
and watch each agent, and Herdr reports its lifecycle (idle/working/done).

The controller still owns submission: after an agent reports done (a sentinel
in its output), the runner finalizes the commit and journal transition itself,
so determinism, fencing, and recovery are unchanged.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


# #271: Linux caps one argv string at MAX_ARG_STRLEN = 128 KiB. Keep headroom
# for the rest of the herdr command line.
_PROMPT_ARGV_LIMIT = 96 * 1024


class HarnessError(Exception):
    pass


def validate_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise HarnessError(f"agent name {name!r} must match [a-z][a-z0-9_-]{{0,31}}")
    return name


class HerdrAgents:
    # longer than any bounded turn (gate timeouts, lease TTLs); a spool file
    # older than this has no live session (#271)
    _SPOOL_RETENTION_SECS = 6 * 3600

    def __init__(self, session: str = "", workspace: str = "codic",
                 start_timeout_secs: int = 60, spool_dir=None,
                 settle_secs: float = 3.0):
        self.session = session
        self.workspace = workspace or "codic"
        # #293: seconds to wait after interactive_ready before the
        # FIRST prompt to an opencode session, so per-directory
        # config/model/agent state has applied server-side before the
        # session binds a model. 0 disables.
        self.settle_secs = max(0.0, float(settle_secs or 0.0))
        self._settle_pending: set[str] = set()
        # #271: where oversized prompts ride (see prompt()). The runner
        # points this at the project's state dir so retire-time cleanup
        # and the startup sweep see one bounded directory; standalone
        # callers (CLI verbs) get a shared temp location.
        self.spool_dir = Path(spool_dir) if spool_dir else \
            Path(tempfile.gettempdir()) / "codic-prompt-spool"
        # #203: a fresh recovery worktree can take longer than a minute to
        # bring the TUI up (cold model cache, large tree); the hardcoded
        # 60s readiness turned slow starts into silent launch failures.
        self.start_timeout_secs = max(5, int(start_timeout_secs or 60))
        self._ws: str | None = None

    def available(self) -> bool:
        return shutil.which("herdr") is not None

    def _prefix(self) -> list[str]:
        return ["herdr"] + (["--session", self.session] if self.session else [])

    def _run(self, argv: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run(self._prefix() + argv, capture_output=True,
                              text=True, timeout=timeout)

    def _json(self, argv: list[str], timeout: int = 120) -> dict:
        cp = self._run(argv, timeout)
        if cp.returncode != 0:
            raise HarnessError(f"herdr {' '.join(argv)} failed: "
                               f"{(cp.stderr or cp.stdout).strip()}")
        try:
            return json.loads(cp.stdout)
        except (json.JSONDecodeError, ValueError) as e:
            raise HarnessError(f"herdr {' '.join(argv)} returned non-JSON: {e}")

    @staticmethod
    def _res(data: dict) -> dict:
        return data.get("result", data) if isinstance(data, dict) else {}

    def list(self) -> dict:
        try:
            data = self._json(["agent", "list"], timeout=30)
        except HarnessError:
            return {}
        out = {}
        agents = self._res(data).get("agents", [])
        for a in agents if isinstance(agents, list) else []:
            if isinstance(a, dict) and a.get("name"):
                out[a["name"]] = a
        return out

    def get(self, name: str) -> dict | None:
        cp = self._run(["agent", "get", name], timeout=30)
        if cp.returncode != 0:
            return None
        try:
            return self._res(json.loads(cp.stdout)).get("agent")
        except (json.JSONDecodeError, ValueError):
            return None

    def live(self, name: str) -> bool:
        a = self.get(name)
        return bool(a) and a.get("agent_status") not in ("exited", "stopped")

    def status(self, name: str) -> str:
        """Normalized Herdr lifecycle state for owned sessions: working, idle,
        blocked (awaiting approval/question input), done, unknown, or gone
        (no live agent). Only ever called for controller-owned names."""
        a = self.get(name)
        if not a:
            return "gone"
        st = str(a.get("agent_status") or "unknown")
        if st in ("exited", "stopped"):
            return "gone"
        return st if st in ("working", "idle", "blocked", "done") else "unknown"

    def _ensure_workspace(self, cwd: str) -> str:
        if self._ws:
            return self._ws
        data = self._json(["workspace", "list"], timeout=30)
        for w in self._res(data).get("workspaces", []):
            if w.get("label") == self.workspace:
                self._ws = w.get("workspace_id")
                return self._ws
        r = self._json(["workspace", "create", "--label", self.workspace,
                        "--cwd", cwd, "--no-focus"])
        self._ws = self._res(r).get("workspace", {}).get("workspace_id")
        if not self._ws:
            raise HarnessError("herdr workspace create returned no workspace id")
        return self._ws

    def workspace_id(self) -> str | None:
        if self._ws:
            return self._ws
        data = self._json(["workspace", "list"], timeout=30)
        for w in self._res(data).get("workspaces", []):
            if w.get("label") == self.workspace:
                self._ws = w.get("workspace_id")
                return self._ws
        return None

    def ensure_workspace(self, cwd: str = ".") -> str:
        """Resolve (creating if needed) the dedicated workspace. Run this
        before any reconciliation so a sweep is never unscoped."""
        return self._ensure_workspace(cwd)

    def start(self, name: str, kind: str, cwd: str, args: list[str] | None = None,
              label: str = "") -> str:
        """Create a tab (no focus) in the dedicated workspace and start a named
        agent in its pane. Returns the pane id. The tab label says what the
        pane is doing (ticket + role + title); tabs without one are only ever
        numbered strips, which the operator cannot read."""
        validate_name(name)
        ws = self._ensure_workspace(cwd)
        argv = ["tab", "create", "--workspace", ws, "--cwd", cwd, "--no-focus"]
        argv += ["--label", (label or name)[:60]]
        r = self._json(argv)
        pane = self._res(r).get("root_pane", {}).get("pane_id")
        if not pane:
            raise HarnessError("herdr tab create returned no root pane")
        argv = ["agent", "start", name, "--kind", kind, "--pane", pane,
                "--timeout", str(self.start_timeout_secs * 1000)]
        if args:
            argv += ["--", *args]
        self._json(argv, timeout=self.start_timeout_secs + 60)
        if kind == "opencode":
            self._settle_pending.add(name)
        return pane

    def prompt(self, name: str, text: str, wait_ready: float = 90.0) -> None:
        """Submit a prompt without waiting for the answer; the runner polls
        lifecycle. Wait first for the pane's TUI to report
        `interactive_ready`: a prompt typed while the interface is still
        loading lands on a spinner and is lost (observed repeatedly -
        sessions settling idle seconds after launch with no task, the same
        startup race behind the fleet's dead architect sessions, #169).
        A vanished agent breaks out and the send fails naturally.

        #271 transport: herdr's `agent prompt` takes the text as ONE argv
        string, Linux caps one argv string at MAX_ARG_STRLEN (128 KiB), and
        the CLI offers no stdin transport - so this adapter's supported
        equivalent is a spool file: past the headroom the full prompt rides
        the file (written verbatim, UTF-8) and argv carries only a pointer.
        Transport is a per-harness decision - the headless worker launcher
        rides its own mechanism (#229); neither assumes the other's."""
        validate_name(name)
        deadline = time.time() + wait_ready
        while time.time() < deadline:
            a = self.get(name)
            if a is None or a.get("interactive_ready"):
                break
            time.sleep(1.0)
        if name in self._settle_pending:
            # #293: first prompt to an opencode session waits out the
            # per-directory config application window (config/model/
            # agent.updated landing server-side) so the session binds
            # the pinned model instead of the global fallback.
            self._settle_pending.discard(name)
            if self.settle_secs > 0:
                time.sleep(self.settle_secs)
        if len(text.encode("utf-8", "replace")) > _PROMPT_ARGV_LIMIT:
            text = self._spool_prompt(name, text)
        self._json(["agent", "prompt", name, text], timeout=60)

    def _spool_prompt(self, name: str, text: str) -> str:
        """Write the oversized prompt to the session's spool file and
        return the pointer prompt. One file per session name: concurrent
        launches are distinct sessions, and a re-prompt to the same session
        supersedes its previous spool - the pointer always names the file
        holding the CURRENT prompt."""
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        self.sweep_spool()
        path = self.spool_dir / f"{name}.md"
        path.write_text(text, encoding="utf-8")
        return (f"Read the file {path} in full and follow the instructions "
                "it contains exactly. Do not edit or delete that file.")

    def sweep_spool(self) -> None:
        """Crash-safety cleanup: a spooled prompt belongs to a live session
        (retire-time clear_spool is the primary path). A file older than the
        retention cannot - sweep it so the directory stays bounded."""
        cutoff = time.time() - self._SPOOL_RETENTION_SECS
        try:
            for p in self.spool_dir.glob("*.md"):
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def clear_spool(self, name: str) -> None:
        """Retire-time cleanup: the session is finished with its spool."""
        try:
            (self.spool_dir / f"{name}.md").unlink()
        except OSError:
            pass

    def press_enter(self, name: str) -> None:
        """Some TUIs (omp) receive the prompt text but not the final newline
        from `agent prompt`; send Enter explicitly to start the turn."""
        validate_name(name)
        self._json(["agent", "send-keys", name, "Enter"], timeout=30)

    def read(self, name: str, lines: int = 200) -> str:
        cp = self._run(["agent", "read", name, "--source", "recent-unwrapped",
                        "--lines", str(lines)], timeout=30)
        if cp.returncode != 0:
            return ""
        try:
            data = json.loads(cp.stdout)
            return self._res(data).get("text", cp.stdout)
        except (json.JSONDecodeError, ValueError):
            return cp.stdout

    def observe(self, name: str, lines: int = 60, source: str = "visible") -> tuple[bool, str]:
        """Live viewport read, safe while an agent is working (scrollback reads
        are refused by Herdr unless the agent is idle)."""
        cp = self._run(["agent", "read", name, "--source", source, "--lines", str(lines)],
                       timeout=30)
        if cp.returncode != 0:
            return False, (cp.stderr or cp.stdout).strip()
        try:
            return True, self._res(json.loads(cp.stdout)).get("text", cp.stdout)
        except (json.JSONDecodeError, ValueError):
            return True, cp.stdout

    def focus(self, name: str) -> bool:
        return self._run(["agent", "focus", name], timeout=30).returncode == 0

    def stop(self, name: str) -> None:
        a = self.get(name)
        if a and a.get("pane_id"):
            self._run(["pane", "close", a["pane_id"]], timeout=30)

    def panes_with_cwd(self, prefix: str) -> list[str]:
        """Pane ids whose cwd starts with prefix.

        A pane can outlive its project directory (the cwd then points at a
        deleted path) and such a pane carries no reliable agent name, so
        cwd prefix matching is the only way to find these orphans."""
        try:
            data = self._json(["pane", "list",
                               "--workspace", self.workspace_id() or ""],
                              timeout=30)
        except Exception:  # noqa: BLE001 - discovery is best-effort
            return []
        return [p.get("pane_id") for p in self._res(data).get("panes", [])
                if p.get("pane_id")
                and str(p.get("cwd") or "").startswith(prefix)]

    def close_pane(self, pane: str) -> None:
        self._json(["pane", "close", pane], timeout=30)


class AgentBackend:
    """Backend adapter over native Herdr agents for the runner and reconciler.
    Liveness and termination are Herdr's own agent lifecycle."""

    name = "herdr"

    def __init__(self, session: str = "", workspace: str = "codic",
                 start_timeout_secs: int = 60, spool_dir=None,
                 settle_secs: float = 3.0):
        self.agents = HerdrAgents(session=session, workspace=workspace,
                                  start_timeout_secs=start_timeout_secs,
                                  spool_dir=spool_dir,
                                  settle_secs=settle_secs)

    def sweep_spool(self) -> None:
        self.agents.sweep_spool()

    def clear_spool(self, name: str) -> None:
        self.agents.clear_spool(name)

    def available(self) -> bool:
        return self.agents.available()

    def list_sessions(self) -> list[str]:
        agents = self.agents.list()
        try:
            ws = self.agents.workspace_id()
        except Exception:  # noqa: BLE001
            ws = None
        if not ws:
            # Never enumerate the whole session: if our workspace is unknown we
            # must not touch any agent we did not create.
            return []
        return [n for n, a in agents.items()
                if a.get("workspace_id") == ws]

    def live(self, name: str) -> bool:
        return self.agents.live(name)

    def terminate(self, name: str) -> None:
        self.agents.stop(name)
