"""codic.backend — external session backends the controller supervises.

A backend is an external resource the controller does NOT own: launching a
worker is a side effect that cannot be atomic with a journal commit. The
reconciler classifies each backend session against the intent journal and the
current lease, so a restart never double-launches or trusts a stray session.

Backends here:
  * MockBackend — real OS subprocesses tracked by pidfile. This is the
    reference backend for tests and the deterministic mock-worker demo: the
    external resource is a real process that can die, hang, or outlive its
    lease, so reconciliation is exercised against genuine external state, not
    a stub.
  * HerdrBackend — thin adapter over the `herdr` CLI (V1's reference harness).
    Sessions are Herdr agents; liveness is Herdr's own state.
  * NoneBackend — no external execution; scheduling still works, launches are
    refused. Keeps board/status/tickets usable with no harness installed.

Every backend addresses sessions by NAME only; pane ids and pids are internal
bookkeeping, never an addressing surface (V1 rule R2).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
from pathlib import Path

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def validate_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise ValueError(f"session name {name!r} must match [a-z][a-z0-9_-]{{0,31}}")
    return name


class BackendError(Exception):
    pass


class Backend:
    name = "base"

    def available(self) -> bool:
        return False

    def list_sessions(self) -> list[str]:
        return []

    def live(self, name: str) -> bool:
        return False

    def launch(self, name: str, cmd: list[str], cwd: str, env: dict | None = None) -> dict:
        raise BackendError(f"backend {self.name!r} cannot launch sessions")

    def terminate(self, name: str) -> None:
        raise BackendError(f"backend {self.name!r} cannot terminate sessions")


class NoneBackend(Backend):
    name = "none"

    def available(self) -> bool:
        return True


class MockBackend(Backend):
    """Sessions are real detached subprocesses tracked by pidfile.

    Liveness reaps a zombie child when the caller is still the parent (so a
    finished worker is reported dead, not a lingering zombie), and falls back
    to kill(pid, 0) after a restart when the worker has been reparented to
    init. This is what makes restart reconciliation testable against a real
    external process."""
    name = "mock"

    def __init__(self, sessions_dir: Path):
        self.dir = Path(sessions_dir)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _pidfile(self, name: str) -> Path:
        return self.dir / f"{name}.pid"

    def available(self) -> bool:
        return True

    def list_sessions(self) -> list[str]:
        return sorted(p.stem for p in self.dir.glob("*.pid"))

    def _pid(self, name: str) -> int | None:
        try:
            return int(self._pidfile(name).read_text().strip())
        except (FileNotFoundError, ValueError):
            return None

    def _rm(self, name: str) -> None:
        try:
            self._pidfile(name).unlink()
        except FileNotFoundError:
            pass

    def live(self, name: str) -> bool:
        pid = self._pid(name)
        if pid is None:
            return False
        try:  # if it is our child and has exited, reap it and report dead
            w, _ = os.waitpid(pid, os.WNOHANG)
            if w == pid:
                self._rm(name)
                return False
        except ChildProcessError:
            pass  # not our child (runner restarted); use kill(0)
        except ProcessLookupError:
            self._rm(name)
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            self._rm(name)
            return False
        except PermissionError:
            return True

    def launch(self, name: str, cmd: list[str], cwd: str, env: dict | None = None) -> dict:
        validate_name(name)
        if self.live(name):
            raise BackendError(f"session {name!r} is already live")
        log = self.dir / f"{name}.log"
        with open(log, "ab") as fh:
            proc = subprocess.Popen(
                cmd, cwd=cwd, env={**os.environ, **(env or {})},
                stdout=fh, stderr=fh, start_new_session=True)
        self._pidfile(name).write_text(f"{proc.pid}\n")
        return {"pid": proc.pid, "log": str(log)}

    def terminate(self, name: str) -> None:
        pid = self._pid(name)
        if pid is None:
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        self._rm(name)


class HerdrBackend(Backend):
    """Adapter over the `herdr` CLI for the real fleet demonstration.

    Workers are one-shot commands (the same `codic worker` / `reviewer` /
    `approver` the mock backend runs), executed inside an EXPLICIT Herdr pane
    in a dedicated Codicil workspace — never the focused pane. Herdr places a
    command in the focused pane when no target is given, which is exactly how
    an agent ends up in the operator's active workspace; this backend always
    names the pane it created and never steals focus.

    Flow per launch: find-or-create the named workspace (no focus steal) ->
    create a tab in THAT workspace with the worker's cwd and env (no focus) ->
    `pane run <that pane> <command>`. Liveness is the pane's foreground
    process: a worker is live while the pane's foreground pid differs from its
    shell pid; when it exits the shell returns to the prompt and the session is
    reported dead. name->pane is persisted so a runner restart reconciles the
    real panes it started, and termination closes only panes we created.
    """
    name = "herdr"

    def __init__(self, session: str = "", workspace: str = "codic", track_dir=None):
        self.session = session
        self.workspace = workspace or "codic"
        self._ws_id: str | None = None
        self.track = Path(track_dir) if track_dir else None
        if self.track:
            self.track.mkdir(parents=True, exist_ok=True)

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
            raise BackendError(f"herdr {' '.join(argv)} failed: "
                               f"{(cp.stderr or cp.stdout).strip()}")
        try:
            return json.loads(cp.stdout)
        except (json.JSONDecodeError, ValueError) as e:
            raise BackendError(f"herdr {' '.join(argv)} returned non-JSON: {e}")

    @staticmethod
    def _result(data: dict) -> dict:
        return data.get("result", data) if isinstance(data, dict) else {}

    # -- name -> pane tracking (survives a runner restart) -----------------
    def _rec(self, name: str):
        return self.track / f"{name}.json" if self.track else None

    def _pane_of(self, name: str) -> str | None:
        rec = self._rec(name)
        if not rec:
            return None
        try:
            return json.loads(rec.read_text()).get("pane")
        except (FileNotFoundError, ValueError):
            return None

    def list_sessions(self) -> list[str]:
        if not self.track:
            return []
        return sorted(p.stem for p in self.track.glob("*.json"))

    def live(self, name: str) -> bool:
        pane = self._pane_of(name)
        if not pane:
            return False
        cp = self._run(["pane", "process-info", "--pane", pane], timeout=30)
        if cp.returncode != 0:
            return False
        try:
            info = self._result(json.loads(cp.stdout)).get("process_info", {})
        except (json.JSONDecodeError, ValueError):
            return False
        shell = info.get("shell_pid")
        # live iff a foreground process other than the shell is running
        return any(p.get("pid") != shell for p in info.get("foreground_processes", []))

    def _find_workspace(self) -> str | None:
        data = self._json(["workspace", "list"], timeout=30)
        for w in self._result(data).get("workspaces", []):
            if isinstance(w, dict) and w.get("label") == self.workspace:
                return w.get("workspace_id") or w.get("id")
        return None

    def _ensure_workspace(self, cwd: str) -> str:
        """Return the dedicated workspace id, creating it (unfocused) once.
        Never touches the operator's active workspace."""
        if self._ws_id:
            return self._ws_id
        ws = self._find_workspace()
        if not ws:
            r = self._json(["workspace", "create", "--label", self.workspace,
                            "--cwd", cwd, "--no-focus"])
            ws = self._result(r).get("workspace", {}).get("workspace_id")
            if not ws:
                raise BackendError("herdr workspace create returned no workspace id")
        self._ws_id = ws
        return ws

    def _new_pane(self, cwd: str, env: dict | None, label: str = "") -> str:
        """Create a tab in the dedicated workspace and return its root pane id.
        --no-focus keeps the operator's view where it was; --cwd/--env bind the
        pane to the project and the Codicil context; --label names the tab so
        the strip says what it runs instead of a bare number."""
        ws = self._ensure_workspace(cwd)
        envargs: list[str] = []
        for k, v in (env or {}).items():
            envargs += ["--env", f"{k}={v}"]
        lab = ["--label", label[:60]] if label else []
        r = self._json(["tab", "create", "--workspace", ws, "--cwd", cwd,
                        "--no-focus", *lab, *envargs])
        pane = self._result(r).get("root_pane", {}).get("pane_id")
        if not pane:
            raise BackendError("herdr tab create returned no root pane")
        return pane

    def launch(self, name: str, cmd: list[str], cwd: str, env: dict | None = None) -> dict:
        validate_name(name)
        if self.live(name):
            raise BackendError(f"herdr session {name!r} is already live")
        pane = self._new_pane(cwd, env, label=name)
        line = " ".join(shlex.quote(x) for x in cmd)
        cp = self._run(["pane", "run", pane, line], timeout=60)
        if cp.returncode != 0:
            # the pane exists but the command did not start: close what we made
            self._run(["pane", "close", pane], timeout=30)
            raise BackendError(f"herdr pane run failed: {(cp.stderr or cp.stdout).strip()}")
        rec = self._rec(name)
        if rec:
            rec.write_text(json.dumps({"pane": pane, "workspace": self._ws_id}))
        return {"name": name, "pane": pane, "workspace": self._ws_id}

    def terminate(self, name: str) -> None:
        pane = self._pane_of(name)
        if pane:
            self._run(["pane", "close", pane], timeout=30)
        rec = self._rec(name)
        if rec:
            try:
                rec.unlink()
            except FileNotFoundError:
                pass


def run_abort_hook(capacity, session: str, root) -> str:
    """#263: project-supplied server-side abort ([harness] abort_command).

    Pane close stops the pane process only. A server-hosted agent (for
    example `opencode serve --service`) keeps its session running headless
    after the pane is gone: it can keep burning model spend and mutating
    shared device state with no lease behind it. The hook receives the
    session name in CODIC_ABORT_SESSION and the project root in CODIC_ROOT
    and is the mechanism that actually stops such a session. Best-effort by
    design: an abort is opportunistic; failures are reported, never raised.
    Returns '' on success or no-hook, else a one-line note."""
    cmd = str(dict(getattr(capacity, "harness", {}) or {}).get(
        "abort_command", "") or "")
    if not cmd:
        return ""
    env = {**os.environ, "CODIC_ABORT_SESSION": str(session),
           "CODIC_ROOT": str(root)}
    try:
        cp = subprocess.run(cmd, shell=True, env=env, capture_output=True,
                            text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"abort hook error for {session}: {e}"
    if cp.returncode != 0:
        return (f"abort hook rc={cp.returncode} for {session}: "
                f"{(cp.stderr or cp.stdout).strip()[:200]}")
    return ""


def get_backend(name: str, f) -> Backend:
    if name == "mock":
        return MockBackend(f.sessions_dir)
    if name == "herdr":
        harness = {}
        try:
            from codic.capacity import Capacity
            harness = Capacity.load(f.capacity_path).harness
        except Exception:  # noqa: BLE001 - config is best-effort for the backend
            harness = {}
        be = HerdrBackend(session=str(harness.get("herdr_session", "")),
                          workspace=str(harness.get("workspace", "codic")),
                          track_dir=f.sessions_dir / "herdr")
        return be if be.available() else NoneBackend()
    return NoneBackend()
