#!/usr/bin/env python3
"""#225: the qualification->claim handoff must not fence the live worker,
and a fence that aborts an opened-but-unrun device window must complete the
restore path instead of leaving the device-side window marker raised.

ninox fleet: ticket.qualified (arch-t49) -> ticket.claim (impl-t49-a1) ->
resource.acquire (gpu0) -> ticket.quarantine "stale worker session arch-t49;
lease superseded" while the fresh implementer lease was clean, and the gpu0
window sat `ready` with the window.open marker raised until ops ran
gpu-restore.sh by hand.

Run: python3 tests/test_fence_window_225.py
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

from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic_fleet.intents import Intents  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
BIN = str(REPO / "bin" / "codic")

# Device model: `pre` opens the window (stops serving, RAISES the marker);
# `restore` completes restoration and LOWERS the marker; `health` only passes
# on a fully restored system. Mirrors gpu-pre-exec.sh / gpu-restore.sh.
SERVICE = r"""#!/bin/bash
dir="$(dirname "$0")"
state="$dir/state"
marker="$dir/window.open"
case "$1" in
  pre) printf 'down\n' > "$state"; : > "$marker";;
  restore) printf 'up\n' > "$state"; rm -f "$marker";;
  health) [ "$(cat "$state" 2>/dev/null)" = "up" ] && [ ! -e "$marker" ];;
  *) exit 2;;
esac
"""

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[providers.local]
available = true
quota = "available"
[models.m]
family = "f"
provider = "p"
cost = "free"
agent_model = "m"
agent = "omp"
[models.u]
family = "u"
provider = "local"
cost = "free"
agent_model = "u"
agent = "omp"
[roles.implementer]
models = ["m"]
[roles.reviewer]
models = ["u"]
[roles.approver]
models = ["u"]
[policy]
strict_family_separation = false
[resources.gpu]
exclusive = true
recovery_deadline_secs = 30
[resources.gpu.hooks]
pre_exec = ["bash {svc} pre"]
restore = ["bash {svc} restore"]
health = ["bash {svc} health"]
[integration]
branch = "main"
[harness]
backend = "mock"
[coding_agent]
default = "omp"
[coding_agents.omp]
launch = "omp"
model_flag = "--model"
herdr_kind = "omp"
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-225-"))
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


def git(repo: Path, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


def setup(tmp: Path, config: str = CAP):
    repo = tmp / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("seed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "seed")
    svc = tmp / "service.sh"
    svc.write_text(SERVICE)
    svc.chmod(0o755)
    f = Codic(repo / ".codic")
    f.ensure()
    f.capacity_path.write_text(config.replace("{svc}", str(svc)))
    return f, fleet_install(Controller(f)), svc


def add(c, tid, *, resources=None, files=None):
    return c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                        question=f"Q{tid}?", acceptance="true",
                        files=[] if files is None else files, deps=[],
                        priority=0, actor=MAINT, resources=resources or [])


def claim(c, tid, session):
    return c.claim(f"c-{tid}", tid, worker=f"w-{tid}", actor=IMPL,
                   session=session)


def control(tmp: Path) -> str:
    p = tmp / "control.json"
    p.write_text(json.dumps({"worker": {"*": "submit"},
                             "review": {"*": "accept"},
                             "approver": {"*": "accept"}}))
    return str(p)


# -- (a) the qualification->claim handoff must not fence (events 5124-5127) --

def t_scope_handoff_does_not_fence(tmp):
    f, c, svc = setup(tmp)
    add(c, "1", files=["a.py"])
    claim(c, "1", "impl-1-a1")           # lease transferred cleanly (epoch 1)
    # The architect pane lingers AFTER its own qualification submit: exactly
    # the live shape, intent recorded at the ticket's pre-claim epoch.
    b = MockBackend(f.sessions_dir)
    b.launch("arch-1", ["sleep", "30"], str(f.repo))
    Intents(f.intents_dir).record(
        "scope-1", kind="scope", ticket="1", session="arch-1", cmd=[],
        cwd=str(f.repo), env={"model": "m", "commit": ""}, lease_epoch=0)
    rep = reconcile(c, b, supervisor=None)
    t = c.state().get("1")
    assert not t.quarantined, \
        f"qualification pane fenced the fresh claim: {t.findings[-1]}"
    assert "arch-1" in rep["stale_terminated"], rep
    assert not b.live("arch-1"), "superseded scope pane must be terminated"


# -- (b) a fence aborting an opened-but-unrun window restores the device ----

def t_fence_aborts_deferred_window(tmp):
    f, c, svc = setup(tmp)
    add(c, "1", resources=["gpu"], files=["a.py"])
    claim(c, "1", "impl-1-a1")
    Intents(f.intents_dir).record(
        "launch-1-1", kind="worker", ticket="1", session="impl-1-a1",
        cmd=[sys.executable, BIN, "worker"], cwd=str(f.root),
        env={"worker": "w-1", "model": "m", "commit": "",
             "pending_resource": "1"}, lease_epoch=1)
    b = MockBackend(f.sessions_dir)
    r = Runner(c, b, control=control(tmp), cwd=str(f.root), bin_path=BIN)
    marker = tmp / "window.open"
    # open the window: pre-exec hook runs (marker raised), then verified ready
    r._resources()
    led = c.state().resource_ledger["gpu"]
    for _ in range(150):
        if led["phase"] == "ready":
            break
        reconcile(c, b, supervisor=r.sup)
        led = c.state().resource_ledger["gpu"]
        time.sleep(0.02)
    assert led["phase"] == "ready", led
    assert marker.exists(), "pre-exec must have raised the window marker"
    # the fence lands while the window is open and the workload NEVER ran
    c.quarantine("q-1", "1", reason="test fence", actor=MAINT)
    freed = False
    for _ in range(150):
        r.tick()
        led = c.state().resource_ledger["gpu"]
        if led["phase"] == "free":
            freed = True
            break
        time.sleep(0.02)
    assert freed, f"fence left the window stuck open: {led}"
    assert not led["holders"], led
    assert not marker.exists(), \
        "fence abort must run restore+health and LOWER the device marker"
    assert not b.live("impl-1-a1"), "a fenced lease must never start its pane"


# -- (c) regression guard: genuine contested ownership still fences ---------

def t_contested_worker_still_fences(tmp):
    f, c, svc = setup(tmp)
    add(c, "1", files=["a.py"])
    claim(c, "1", "impl-1-a1")
    b = MockBackend(f.sessions_dir)
    # a stale WORKER pane of the same ticket is still a second live
    # lease-holder: two workers on one lease is contested ownership (#173).
    b.launch("impl-old", ["sleep", "30"], str(f.repo))
    Intents(f.intents_dir).record(
        "launch-old", kind="worker", ticket="1", session="impl-old", cmd=[],
        cwd=str(f.repo), env={}, lease_epoch=0)
    rep = reconcile(c, b, supervisor=None)
    assert c.state().get("1").quarantined, rep
    assert "impl-old" in rep["stale_quarantined"], rep


def main():
    tests = [
        ("scope->claim handoff never fences the fresh lease",
         t_scope_handoff_does_not_fence),
        ("fence aborts an unrun window via restore+marker-lower",
         t_fence_aborts_deferred_window),
        ("contested worker still fences (contract intact)",
         t_contested_worker_still_fences),
    ]
    print("[fence-window-225]")
    for name, fn in tests:
        check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        for fmsg in FAILURES:
            print(f"  - {fmsg}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
