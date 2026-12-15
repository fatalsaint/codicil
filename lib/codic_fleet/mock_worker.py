"""codic.mock_worker — deterministic workers for the M1 proof.

These are the "deterministic mock workers" the SPEC's first vertical
demonstration calls for: real subprocesses launched by the runner that drive
the SAME CLI a real agent would use (heartbeat / checkpoint / submit /
attempt-fail / verdict), with no LLM. Their behaviour is chosen by a control
file so a test can script success, failure, rejection, hangs, and
checkpoint-then-rotate against genuine external processes.

Control file (JSON), read from $CODIC_CONTROL:
  worker:  { "<ticket>": { "<epoch>": "submit|fail|hang|checkpoint" },
             "*": "submit" }
  review:  { "<ticket>": { "<commit-prefix>": "accept|reject" },
             "*": "accept" }
A missing control file means: always submit, always accept.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _env(name, default=None):
    v = os.environ.get(name, default)
    if v is None:
        raise SystemExit(f"mock worker: missing ${name}")
    return v


def _cli(root, *args, op=None):
    bin_path = os.environ.get("CODIC_BIN")
    argv = [sys.executable, bin_path, "--codic", root, *args]
    if op is not None:
        argv += ["--op-id", op]
    return subprocess.run(argv, capture_output=True, text=True)


def _load(path):
    if not path or not os.path.exists(path):
        return {}
    with open(path) as fh:
        return json.load(fh)


def _pick(ctrl, tid, key, default):
    t = ctrl.get(str(tid))
    if isinstance(t, dict):
        if str(key) in t:
            return t[str(key)]
        if "*" in t:
            return t["*"]
    elif isinstance(t, str):
        return t
    if isinstance(ctrl.get("*"), dict):
        return ctrl["*"].get(str(key), default)
    return ctrl.get("*", default)


def run_acceptance() -> int:
    root = _env("CODIC_ROOT")
    tid = _env("CODIC_TICKET")
    epoch = _env("CODIC_EPOCH")
    worker = _env("CODIC_WORKER")
    raw = _load(os.environ.get("CODIC_CONTROL", "")).get("acceptance", {})
    if isinstance(raw, dict):
        spec = raw.get(str(tid))
    else:
        spec = raw
    if spec is None and isinstance(raw, dict):
        spec = raw.get("*")
    decision, reason, corrective = "accept", "", None
    if isinstance(spec, dict):
        decision = str(spec.get("decision", spec.get(str(epoch), "accept"))).lower()
        reason = str(spec.get("reason", ""))
        corrective = spec.get("corrective")
    elif isinstance(spec, str):
        decision = spec.lower()
    if os.environ.get("CODIC_ACCEPTANCE_OK", "1") != "1":
        decision = "reject"
        reason = reason or "deterministic acceptance commands failed"
    ev_path = os.environ.get("CODIC_ACCEPTANCE_EVIDENCE", "")
    try:
        evidence = Path(ev_path).read_text(errors="replace")
    except OSError:
        evidence = ""
    if decision == "reject" and not evidence:
        evidence = reason or "mock rejection"
    args = ["accept", tid, "--worker", worker, "--epoch", epoch,
            "--decision", decision if decision in ("accept", "reject") else "reject",
            "--commit", os.environ.get("CODIC_COMMIT", "mock"),
            "--reason", reason, "--role", "integrator"]
    if ev_path:
        args += ["--evidence-file", ev_path]
    if decision == "reject" and corrective:
        cpath = Path(ev_path + ".corrective.json") if ev_path else Path(root) / "corrective.json"
        cpath.write_text(json.dumps(corrective))
        args += ["--corrective-file", str(cpath)]
    return _cli(root, *args, op=f"accept-{tid}-{epoch}").returncode


def run_worker() -> int:
    if os.environ.get("CODIC_ACCEPTANCE") == "1":
        return run_acceptance()
    root = _env("CODIC_ROOT")
    tid = _env("CODIC_TICKET")
    epoch = _env("CODIC_EPOCH")
    worker = _env("CODIC_WORKER")
    mode = _pick(_load(os.environ.get("CODIC_CONTROL", "")).get("worker", {}),
                 tid, epoch, "submit")

    _cli(root, "heartbeat", tid, "--worker", worker, "--epoch", epoch,
         op=f"hb-{tid}-{epoch}")
    if mode == "hang":
        time.sleep(3600)
        return 0
    if mode == "checkpoint":
        _cli(root, "checkpoint", tid, "--worker", worker, "--epoch", epoch,
             "--note", f"progress on {tid} attempt {epoch}", op=f"cp-{tid}-{epoch}")
    if mode == "fail":
        r = _cli(root, "attempt-fail", tid, "--worker", worker, "--epoch", epoch,
                 "--reason", f"simulated failure on {tid} attempt {epoch}",
                 op=f"af-{tid}-{epoch}")
        return r.returncode
    commit = f"c-{tid}-e{epoch}"
    r = _cli(root, "submit", tid, "--worker", worker, "--epoch", epoch,
             "--commit", commit, "--evidence", f"ev-{tid}-e{epoch}",
             op=f"submit-{tid}-{epoch}")
    return r.returncode


def run_reviewer() -> int:
    root = _env("CODIC_ROOT")
    tid = _env("CODIC_TICKET")
    commit = _env("CODIC_COMMIT")
    reviewer = _env("CODIC_REVIEWER")
    model = os.environ.get("CODIC_MODEL", "")
    decision = _pick(_load(os.environ.get("CODIC_CONTROL", "")).get("review", {}),
                     tid, commit[:8], "accept")
    args = ["verdict", tid, decision, "--reviewer", reviewer, "--commit", commit]
    if model:
        args += ["--model", model]
    if decision == "reject":
        args += ["--finding", f"simulated rejection of {tid}@{commit[:8]}"]
    r = _cli(root, *args, op=f"verdict-{tid}-{commit[:8]}")
    return r.returncode


def run_approver() -> int:
    root = _env("CODIC_ROOT")
    tid = _env("CODIC_TICKET")
    commit = _env("CODIC_COMMIT")
    approver = _env("CODIC_APPROVER")
    model = os.environ.get("CODIC_MODEL", "")
    decision = _pick(_load(os.environ.get("CODIC_CONTROL", "")).get("approver", {}),
                     tid, commit[:8], "accept")
    args = ["approve", tid, decision, "--approver", approver, "--commit", commit]
    if model:
        args += ["--model", model]
    if decision == "reject":
        args += ["--finding", f"simulated approval rejection of {tid}@{commit[:8]}"]
    r = _cli(root, *args, op=f"approve-{tid}-{commit[:8]}")
    return r.returncode


if __name__ == "__main__":
    role = sys.argv[1] if len(sys.argv) > 1 else "worker"
    if role == "reviewer":
        sys.exit(run_reviewer())
    if role == "approver":
        sys.exit(run_approver())
    sys.exit(run_worker())
