#!/usr/bin/env python3
"""Stale merge artifacts must not wedge integration forever (issue #261).

After a runner death mid-merge, the durable child result (state/merges/)
and the supervisor record (state/supervisors/) can outlive their run. A
result recording an operational failure whose supervisor is dead is a
transport artifact, not a verdict: the next tick must re-run integration
(the infra-streak blocker bounds repeated failures and the operator is
told "the next tick retries" - it must be true). Conflicts and gate
failures are verdicts and are never discarded; a durable success is
replayed, not re-run.

Run: python3 tests/test_merge_stale_261.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.merge import GitMergeBackend  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
REV = {"role": "reviewer", "id": "test"}
APP = {"role": "approver", "id": "test"}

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


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-stale-"))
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


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


class NativeBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return False

    def terminate(self, name):
        pass


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    return f, Controller(f)


def approved_merging(f, c, tid):
    """An approved ticket on its own branch, moved into merging."""
    git(f.repo, "checkout", "-q", "-B", f"impl-{tid}")
    (f.repo / f"{tid}.txt").write_text("work\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", tid)
    commit = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    git(f.repo, "checkout", "-q", "main")
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=[f"{tid}.txt"],
                 deps=[], actor=MAINT)
    cl = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", actor=IMPL)
    ep = cl.result["lease_epoch"]
    c.submit(f"su-{tid}", tid, worker=f"w-{tid}", lease_epoch=ep,
             commit=commit, evidence=f"ev-{tid}", actor=IMPL)
    c.verdict(f"vd-{tid}", tid, reviewer="r1", decision="accept", findings=[],
              review_of=commit, actor=REV)
    c.approve(f"ap-{tid}", tid, approver="a1", decision="accept", findings=[],
              review_of=commit, actor=APP)
    c.merge_start(f"ms-{tid}", tid, actor=MAINT)
    return commit


def make_runner(f, c):
    return Runner(c, NativeBackend(None), cwd=str(f.repo),
                  bin_path=str(REPO / "bin" / "codic"),
                  merge_backend=GitMergeBackend(f.repo))


def drive(r, t, seconds=60.0):
    """Poll _run_merge_job until it reports or the budget runs out."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        data = r._run_merge_job(t, t.commit[:8])
        if data is not None:
            return data
        time.sleep(0.1)
    raise AssertionError("merge job never reported")


def write_result(r, t, **fields):
    data = {"ok": False, "merge_commit": None, "reason": "", "base": "",
            "head_changed": False, "evidence": "", "gates": []}
    data.update(fields)
    path = r._merge_result_path(t, t.commit[:8])
    path.write_text(json.dumps(data))
    return path


def t_stale_operational_result_reruns(tmp):
    # The #261 core: runner died after the child wrote an operational
    # failure (dirty target worktree). The cause is repaired; the next
    # pass must actually re-run integration, not replay the artifact.
    f, c = rig(tmp)
    commit = approved_merging(f, c, "T61")
    r = make_runner(f, c)
    t = c.state().get("T61")
    write_result(r, t, reason="checked_out_and_dirty: target worktree dirty")
    data = drive(r, t)
    assert data.get("ok"), f"stale operational failure must re-run: {data}"
    assert r.merge.contains(commit, "main"), "integration actually completed"


def t_stale_supervisor_record_reruns(tmp):
    # Second artifact from the issue: with the result file deleted, the
    # dead supervisor record used to block every retry forever. The first
    # pass reports the dead supervisor once (counted as infra), then the
    # record is cleared and the next pass re-runs.
    f, c = rig(tmp)
    commit = approved_merging(f, c, "T62")
    r = make_runner(f, c)
    t = c.state().get("T62")
    session = f"merge-{t.id}-{t.commit[:8]}"
    rp = r.sup._rp(session)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps({"ok": False, "hooks": []}))
    first = r._run_merge_job(t, t.commit[:8])
    assert first is not None and "supervisor exited without a result" \
        in str(first.get("reason", "")), f"first pass reports the dead sup: {first}"
    data = drive(r, t)
    assert data.get("ok"), f"supervisor record must not block retry: {data}"
    assert r.merge.contains(commit, "main"), "integration actually completed"


def t_conflict_verdict_not_discarded(tmp):
    f, c = rig(tmp)
    approved_merging(f, c, "T63")
    r = make_runner(f, c)
    t = c.state().get("T63")
    path = write_result(r, t, reason="merge conflict: same.txt",
                        evidence="conflicting content")
    data = r._run_merge_job(t, t.commit[:8])
    assert data and data.get("reason") == "merge conflict: same.txt", \
        f"conflict verdict must be returned, not re-run: {data}"
    assert path.exists(), "a verdict result stays durable"


def t_gate_failure_not_discarded(tmp):
    f, c = rig(tmp)
    approved_merging(f, c, "T64")
    r = make_runner(f, c)
    t = c.state().get("T64")
    write_result(r, t, reason="integration gate failed: pytest")
    data = r._run_merge_job(t, t.commit[:8])
    assert data and str(data.get("reason", "")).startswith("integration gate failed"), \
        f"gate verdict must be returned, not re-run: {data}"


def t_success_result_replayed(tmp):
    # Idempotent replay: a durable success is returned as-is, never re-run.
    f, c = rig(tmp)
    approved_merging(f, c, "T65")
    r = make_runner(f, c)
    t = c.state().get("T65")
    head = git(f.repo, "rev-parse", "main").stdout.strip()
    path = write_result(r, t, ok=True, merge_commit=head,
                        reason="", evidence="prior merge")
    data = r._run_merge_job(t, t.commit[:8])
    assert data and data.get("ok") and data.get("evidence") == "prior merge", \
        f"durable success must be replayed: {data}"
    assert path.exists(), "replayed success stays durable"


if __name__ == "__main__":
    for fn in [t_stale_operational_result_reruns,
               t_stale_supervisor_record_reruns,
               t_conflict_verdict_not_discarded,
               t_gate_failure_not_discarded,
               t_success_result_replayed]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
