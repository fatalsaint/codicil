#!/usr/bin/env python3
"""Execution-scoped windows must pass the same drain gate as supervisors
(issue #285).

Follow-up to #284: the drain-gate exclusions covered claim-time and
acceptance window supervisors, whose holders carry a kind="window"
intent. An execution-scoped worker window holds the lane under its
worker session (kind="worker"), so Runner._resources fell through to
the ordinary pre-exec branch, which acquired and launched hooks with
no drains_clear check at all. One implementer's window could stop the
shared LLM service under unrelated, non-queued holders still actively
working on it.

Now the ordinary acquire branch applies the identical gate whenever
the lane has an open execution window: declared drains (minus the
lane closure) must be clear of holders, excluding the opener ticket(s)
and tickets queued for the lane (#284 semantics). Non-queued holders
gate the launch (visible drain-block decision) until they finish,
release, or queue themselves. Lanes with no open window keep the
ordinary path unchanged.

Run: python3 tests/test_execution_window_drain_gate_285.py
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
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
FAILURES: list[str] = []


class FakeBackend:
    name = "herdr"

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return False

    def terminate(self, name):
        pass

    def launch(self, session, cmd, cwd, env):
        pass


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-285-"))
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


def rig(tmp: Path, window_scoped=True):
    log = tmp / "hooks.log"
    pre = tmp / "pre.py"
    pre.write_text(f"open(r'{log}','a').write('pre\\n')\n")
    restore = tmp / "restore.py"
    restore.write_text(f"open(r'{log}','a').write('restore\\n')\n")
    cap = f"""
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.free]
family = "f"
provider = "p"
cost = "free"
agent_model = "local/pinned"
depends_on = ["llm"]
[roles.implementer]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30

[harness]
device_resource = "gpu0"
lease_ttl_secs = 3600

[resources.llm]
capacity = 4

[resources.gpu0]
exclusive = true
window_scoped = {str(window_scoped).lower()}
drains = ["llm"]
recovery_deadline_secs = 30

[resources.gpu0.hooks]
pre_exec = ["{sys.executable} {pre}"]
restore = ["{sys.executable} {restore}"]
"""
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
    r = Runner(c, FakeBackend(), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, log


def claim(c, tid, requires_device=True):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="true", files=[f"{tid}.py"],
                 deps=[], requires_device=requires_device, actor=MAINT)
    out = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", session=f"w-{tid}",
                  actor=IMPL)
    return out.result["lease_epoch"]


def lines(log: Path):
    return log.read_text().split() if log.exists() else []


def poll_pre(c, r, log, seconds=15.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        r._resources()
        reconcile(c, FakeBackend(), supervisor=r.sup)
        if "pre" in lines(log):
            return True
        time.sleep(0.05)
    return "pre" in lines(log)


def t_execution_window_gated_by_nonqueued_holders(tmp):
    f, c, r, log = rig(tmp)
    ep_a = claim(c, "A")
    ep_b = claim(c, "B")
    ep_c = claim(c, "C")
    holders = c.state().resource_ledger["llm"].get("holders", {})
    assert set(holders.values()) == {"A", "B", "C"}, holders
    c.window_enqueue("enq-A", "A", resource="gpu0", worker="w-A",
                     lease_epoch=ep_a, actor=IMPL)
    c.window_open("wo-A", "A", resource="gpu0", worker="w-A",
                  lease_epoch=ep_a, actor=IMPL)
    assert c.state().resource_ledger["llm"].get("drained")
    # execution-scoped: NO kind="window" intent is recorded for A.
    for _ in range(10):
        r._resources()
        time.sleep(0.05)
    assert "pre" not in lines(log), \
        f"pre-exec must not launch while non-queued holders are active: {lines(log)}"
    assert c.state().resource_ledger["gpu0"]["phase"] == "free", \
        "lane must not acquire while the drain gate holds"
    # B queues for gpu0: excluded from the gate, but C still gates.
    c.window_enqueue("enq-B", "B", resource="gpu0", worker="w-B",
                     lease_epoch=ep_b, actor=IMPL)
    for _ in range(10):
        r._resources()
        time.sleep(0.05)
    assert "pre" not in lines(log), \
        "non-queued holder C must still gate after B queues"
    # C releases its assignment: gate clears, pre-exec launches.
    c.attempt_fail("af-C", "C", worker="w-C", lease_epoch=ep_c,
                   reason="done for now", actor=IMPL)
    assert poll_pre(c, r, log) is True, "gate must clear once C releases"
    # B kept its llm holding throughout (exclusion is accounting-only)
    assert c.state().resource_ledger["llm"].get("holders", {}).get("w-B") == "B"


def t_execution_window_opener_only_launches(tmp):
    f, c, r, log = rig(tmp)
    ep_a = claim(c, "A")
    c.window_enqueue("enq-A", "A", resource="gpu0", worker="w-A",
                     lease_epoch=ep_a, actor=IMPL)
    c.window_open("wo-A", "A", resource="gpu0", worker="w-A",
                  lease_epoch=ep_a, actor=IMPL)
    assert poll_pre(c, r, log) is True, \
        "the opener's own holding must not deadlock its own window"


def t_no_window_no_gate(tmp):
    # assignment-scoped lane claim, no window open anywhere: ordinary
    # acquire proceeds despite another llm holder (unchanged path).
    f, c, r, log = rig(tmp, window_scoped=False)
    claim(c, "B")                       # assignment holder on gpu0
    claim(c, "C", requires_device=False)  # llm holder only
    assert poll_pre(c, r, log) is True, \
        "without an open window the ordinary acquire path is ungated"


if __name__ == "__main__":
    for fn in [
        t_execution_window_gated_by_nonqueued_holders,
        t_execution_window_opener_only_launches,
        t_no_window_no_gate,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
