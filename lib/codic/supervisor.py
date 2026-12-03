"""codic.supervisor — detached, bounded execution of resource lifecycle hooks.

A resource's pre-execution, restoration and health-verification hooks must run
outside the controller's single-writer transaction (they touch the real world)
and must survive a controller crash. So each hook phase runs as a detached,
bounded supervisor process that writes an atomic JSON result the reconciler
reads. The controller never blocks on a hook and never trusts a hook that did
not report success.

Nothing here knows what a GPU or a particular service is: a hook is just a
shell command from capacity.toml. Representative fixtures (a GPU lock, a local
inference service, a device reset) are ordinary commands in tests.

The supervisor is bounded twice over: each hook has a per-command timeout, and
the reconciler enforces an independent recovery deadline per phase — a hook
that never reports is treated as uncertain and quarantined, never assumed done.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

# stdlib-only child: runs each hook via bash, stops at the first failure,
# writes {ok, results:[{hook, rc}]} atomically. Bounded per hook by timeout.
_CHILD = r"""
import json, os, subprocess, sys
result_path, timeout, *hooks = sys.argv[1:]
timeout = float(timeout)
results, ok = [], True
for h in hooks:
    try:
        rc = subprocess.run(["bash", "-c", h], capture_output=True,
                            text=True, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        rc = 124
    results.append({"hook": h, "rc": rc})
    if rc != 0:
        ok = False
        break
tmp = result_path + ".tmp"
with open(tmp, "w") as fh:
    json.dump({"ok": ok, "results": results}, fh)
os.replace(tmp, result_path)
"""


class Supervisor:
    def __init__(self, results_dir: Path, pids_dir: Path | None = None):
        self.results = Path(results_dir)
        self.pids = Path(pids_dir) if pids_dir else self.results / "pids"
        self.results.mkdir(parents=True, exist_ok=True)
        self.pids.mkdir(parents=True, exist_ok=True)

    def _rp(self, session: str) -> Path:
        return self.results / f"{session}.json"

    def _pp(self, session: str) -> Path:
        return self.pids / f"{session}.pid"

    def launch(self, session: str, hooks: list[str], timeout: int = 120) -> int:
        """Start a detached supervisor for a hook phase. No hooks -> nothing to
        run; the caller treats that as immediate success."""
        self.clear(session)
        argv = [sys.executable, "-c", _CHILD, str(self._rp(session)), str(timeout), *hooks]
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        self._pp(session).write_text(f"{proc.pid}\n")
        return proc.pid

    def result(self, session: str) -> dict | None:
        try:
            return json.loads(self._rp(session).read_text())
        except (FileNotFoundError, ValueError):
            return None

    def live(self, session: str) -> bool:
        try:
            pid = int(self._pp(session).read_text().strip())
        except (FileNotFoundError, ValueError):
            return False
        try:
            w, _ = os.waitpid(pid, os.WNOHANG)   # reap our own finished child
            if w == pid:
                return False
        except ChildProcessError:
            pass
        except ProcessLookupError:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def terminate(self, session: str) -> None:
        try:
            pid = int(self._pp(session).read_text().strip())
        except (FileNotFoundError, ValueError):
            return
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

    def clear(self, session: str) -> None:
        for p in (self._rp(session), self._pp(session)):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
