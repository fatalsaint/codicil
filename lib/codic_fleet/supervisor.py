"""codic.supervisor — detached, bounded execution of resource lifecycle hooks.

A resource's pre-execution, restoration and health-verification hooks must run
outside the controller's single-writer transaction (they touch the real world)
and must survive a controller crash. So each hook phase runs as a detached,
bounded supervisor process that writes an atomic JSON result the reconciler
reads. The controller never blocks on a hook and never trusts a hook that did
not report success.

Nothing here knows what a particular resource or service is: a hook is just a
shell command from capacity.toml. Representative fixtures (an accelerator
lock, a local inference service, a device reset) are ordinary commands in
tests.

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
result_path, timeout, env_json, *hooks = sys.argv[1:]
timeout = float(timeout)
env = os.environ.copy()
env.update(json.loads(env_json))
results, ok = [], True
for h in hooks:
    try:
        rc = subprocess.run(["bash", "-c", h], capture_output=True,
                            text=True, timeout=timeout, env=env).returncode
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


_WINDOW_CHILD = r"""
import json, os, subprocess, sys, time

result_path, plan_path, prefix, timeout = sys.argv[1:5]
timeout = float(timeout)
plan = json.load(open(plan_path))
outdir = os.path.dirname(result_path)
env = os.environ.copy()
env.update(plan.get("env") or {})   # #248: authenticated handoff inputs

def run(cmd, kind, index):
    out_path = os.path.join(outdir, f"{prefix}.{kind}.{index}.out")
    err_path = os.path.join(outdir, f"{prefix}.{kind}.{index}.err")
    started = time.time()
    try:
        cp = subprocess.run(["bash", "-c", cmd], capture_output=True,
                            text=True, timeout=timeout, env=env)
        rc, out, err = cp.returncode, cp.stdout, cp.stderr
    except subprocess.TimeoutExpired as e:
        rc = 124
        out = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = (e.stderr or b"").decode() if isinstance(e.stderr, bytes) else (e.stderr or "")
        err += "\ntimeout"
    with open(out_path, "w") as fh:
        fh.write(out or "")
    with open(err_path, "w") as fh:
        fh.write(err or "")
    return {"hook": cmd, "rc": rc, "stdout": out_path, "stderr": err_path,
            "duration": round(time.time() - started, 3)}

pre, pre_ok = [], True
for i, hook in enumerate(plan.get("pre") or []):
    r = run(hook, "pre", i)
    pre.append(r)
    if r["rc"] != 0:
        pre_ok = False
        break

workload, workload_ok = None, True
if pre_ok and plan.get("workload"):
    workload = run(plan["workload"], "workload", 0)
    workload_ok = workload["rc"] == 0

restore, restore_ok = [], True
for i, hook in enumerate((plan.get("restore") or []) + (plan.get("health") or [])):
    r = run(hook, "restore", i)
    restore.append(r)
    if r["rc"] != 0:
        restore_ok = False

result = {"ok": bool(pre_ok and workload_ok and restore_ok),
          "pre_ok": pre_ok, "pre": pre,
          "workload": workload, "workload_ok": workload_ok,
          "restore_ok": restore_ok, "restored": restore_ok,
          "restore": restore}
tmp = result_path + ".tmp"
with open(tmp, "w") as fh:
    json.dump(result, fh)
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

    def launch_window(self, session: str, *, pre: list[str], workload: str,
                      restore: list[str], health: list[str],
                      timeout: int = 300, env: dict | None = None) -> int:
        """Run an exclusive window in ONE detached process: pre-execution,
        workload, then restore+health. Restoration is unconditional, so the
        external state is restored even if the controller dies after the
        service was stopped. The result file is the reconciler's evidence.
        `env` (#248) adds the authenticated handoff inputs for the whole
        window - inputs only; restore never depends on them being valid."""
        self.clear(session)
        plan_path = self.results / f"{session}.plan.json"
        plan_path.write_text(json.dumps({"pre": list(pre or []),
                                         "workload": workload or "",
                                         "restore": list(restore or []),
                                         "health": list(health or []),
                                         "env": dict(env or {})}))
        argv = [sys.executable, "-c", _WINDOW_CHILD, str(self._rp(session)),
                str(plan_path), session, str(timeout)]
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        self._pp(session).write_text(f"{proc.pid}\n")
        return proc.pid

    def launch(self, session: str, hooks: list[str], timeout: int = 120,
               env: dict | None = None) -> int:
        """Start a detached supervisor for a hook phase. No hooks -> nothing to
        run; the caller treats that as immediate success. `env` (#248) adds
        the authenticated handoff inputs to the hook process environment;
        it is layered over the inherited env, never replaces it."""
        self.clear(session)
        argv = [sys.executable, "-c", _CHILD, str(self._rp(session)), str(timeout),
                json.dumps(dict(env or {})), *hooks]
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
