#!/usr/bin/env python3
"""M3c: shared inference service + exclusive validation windows.

Run: python3 tests/test_m3c_windows.py

A disposable local service (a shell script with a state file) stands in for a
managed inference service. Nothing here knows about GPUs, engines or
containers: resources and hooks are ordinary capacity.toml entries.

Asserts:
  * a shared service admits several model-dependent workers concurrently;
  * per-ticket resources add to role defaults;
  * a provider dependency holds the service for a worker's lifetime;
  * an exclusive window drains the service, waits for holders (never kills
    them), stops it, runs the contract workload, restores, verifies health,
    resumes admission, and frees the device;
  * unrelated work continues during the drain/window;
  * restoration completes even when the controller process is SIGKILLed after
    the service was stopped;
  * a quarantined resource cannot be blindly resumed; verified restoration is
    required.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.fs import now_utc  # noqa: E402
from codic_fleet.intents import Intents  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
from codic_fleet.supervisor import Supervisor  # noqa: E402
from codic.controller import _fmt, _parse  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402
from datetime import timedelta  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
BIN = str(REPO / "bin" / "codic")

SERVICE = r"""#!/bin/bash
dir="$(dirname "$0")"
state="$dir/state"
case "$1" in
  start) printf 'up\n' > "$state"; printf 'start\n' >> "$dir/starts";;
  stop) printf 'down\n' > "$state";;
  health) [ "$(cat "$state" 2>/dev/null)" = "up" ];;
  check-down) [ "$(cat "$state" 2>/dev/null)" = "down" ] && echo "service is down";;
  *) exit 2;;
esac
"""

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
depends_on = ["svc"]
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
[roles.unrelated]
models = ["u"]
[roles.validation]
models = []
[roles.reviewer]
models = ["u"]
[roles.approver]
models = ["u"]
[roles.stacker]
models = ["u"]
resources = ["svc"]
[policy]
strict_family_separation = false
[resources.svc]
capacity = 3
[resources.aux]
capacity = 1
[resources.gpu]
exclusive = true
drains = ["svc"]
recovery_deadline_secs = 30
[resources.gpu.hooks]
pre_exec = ["bash {svc} stop"]
restore = ["bash {svc} start"]
health = ["bash {svc} health"]
[resources.badwin]
exclusive = true
recovery_deadline_secs = 30
[resources.badwin.hooks]
pre_exec = ["true"]
restore = ["false"]
health = ["true"]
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-m3c-"))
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


def head(repo: Path) -> str:
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()


def setup(tmp: Path, config: str = CAP):
    repo = tmp / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("seed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "seed")
    (repo / "NOTES.md").write_text("notes\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "notes")
    svc = tmp / "service.sh"
    svc.write_text(SERVICE)
    svc.chmod(0o755)
    (tmp / "state").write_text("up\n")
    f = Codic(repo / ".codic")
    f.ensure()
    f.capacity_path.write_text(config.replace("{svc}", str(svc)))
    return f, fleet_install(Controller(f)), svc


def add(c, tid, role="implementer", *, resources=None, kind="", workload="",
        files=None, deps=None):
    return c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role=role,
                        question=f"Q{tid}?", acceptance="true",
                        files=[] if files is None else files, deps=deps or [],
                        priority=0, actor=MAINT, resources=resources or [],
                        kind=kind, workload=workload, workload_timeout=10)


def control(tmp: Path) -> str:
    p = tmp / "control.json"
    p.write_text(json.dumps({"worker": {"*": "submit"},
                             "review": {"*": "accept"},
                             "approver": {"*": "accept"}}))
    return str(p)


def runner(f, tmp, max_workers=8):
    return Runner(Controller(f), MockBackend(f.sessions_dir),
                  control=control(tmp), cwd=str(f.root), max_workers=max_workers,
                  bin_path=BIN)


def claim(c, tid, session, *, resources=None):
    return c.claim(f"c-{tid}", tid, worker=f"w-{tid}", actor=IMPL,
                   session=session, resources=resources)


def window_intent(f, tid, session, workload, drains):
    Intents(f.intents_dir).record(
        f"window-{tid}-1", kind="window", ticket=tid, session=session, cmd=[],
        cwd=str(f.repo),
        env={"worker": f"w-{tid}", "commit": head(f.repo), "epoch": "1",
             "workload": workload, "workload_timeout": 10, "drains": drains},
        lease_epoch=1)


def drive(r, *, timeout=120.0):
    end = time.time() + timeout
    while time.time() < end:
        r.tick()
        st = r.c.state()
        if st.tickets and all(t.status in ("done", "cancelled")
                              for t in st.tickets.values()):
            return st
        time.sleep(0.02)
    return r.c.state()


def t_shared_capacity_and_window(tmp):
    f, c, svc = setup(tmp)
    for tid in ("1", "2", "3"):
        add(c, tid, files=[f"a{tid}.py"])  # #259: distinct scopes (claim arbitration)
    add(c, "4", role="unrelated", files=["u.py"])
    add(c, "5", role="validation", resources=["gpu"], kind="validation",
        workload=f"bash {svc} check-down", files=[])
    add(c, "7", files=["b.py"])

    # shared service: three model-dependent workers hold it at once
    claim(c, "1", "s1")
    claim(c, "2", "s2")
    claim(c, "3", "s3")
    st = c.state()
    assert len(st.resource_ledger["svc"]["holders"]) == 3, st.resource_ledger["svc"]
    try:
        claim(c, "7", "s7")
        raise AssertionError("service capacity 3 must refuse a fourth holder")
    except Rejection as e:
        assert "capacity 3" in str(e), str(e)

    # exclusive window: claim drains the service and waits for holders
    claim(c, "5", "win-5-a1")
    st = c.state()
    assert st.resource_ledger["svc"]["drained"] is True
    assert st.resource_ledger["svc"]["drain_by"] == "5"
    window_intent(f, "5", "win-5-a1", f"bash {svc} check-down", ["svc"])
    add(c, "8", files=["c.py"])
    try:
        claim(c, "8", "s8")
        raise AssertionError("new dependent work must wait while svc is drained")
    except Rejection as e:
        assert "svc" in str(e) or "no eligible model" in str(e), str(e)

    # holders still run; the window must not stop the service yet
    r = runner(f, tmp)
    for _ in range(100):
        r.tick()
        if c.state().tickets["4"].status == "done":
            break
        time.sleep(0.02)
    assert c.state().tickets["4"].status == "done", c.state().tickets["4"].status
    assert (tmp / "state").read_text().strip() == "up"
    assert c.state().resource_ledger["gpu"]["phase"] == "free"

    # holders finish (simulate workers submitting)
    for tid, session in (("1", "s1"), ("2", "s2"), ("3", "s3")):
        c.submit(f"sub-{tid}", tid, worker=f"w-{tid}", lease_epoch=1,
                 commit=head(f.repo), evidence=f"e{tid}", actor=IMPL)

    st = drive(r)
    assert st.tickets["5"].status == "done", st.tickets["5"].status
    assert st.tickets["4"].status == "done", st.tickets["4"].status
    assert st.tickets["8"].status == "done", st.tickets["8"].status
    led = c.state().resource_ledger
    assert led["gpu"]["phase"] == "free", led["gpu"]
    assert led["svc"]["drained"] is False, led["svc"]
    assert not led["svc"]["holders"], led["svc"]
    assert (tmp / "state").read_text().strip() == "up"
    assert (tmp / "starts").read_text().count("start") >= 1
    ev = f.evidence_dir / st.tickets["5"].evidence
    assert "service is down" in ev.read_text(), ev.read_text()[:300]


def t_per_ticket_plus_role(tmp):
    f, c, svc = setup(tmp)
    add(c, "1", role="stacker", resources=["aux"], files=["x.py"])
    claim(c, "1", "s1")
    st = c.state()
    assert set(st.tickets["1"].resources) == {"svc", "aux"}, st.tickets["1"].resources
    assert st.resource_ledger["svc"]["holders"]["s1"] == "1"
    assert st.resource_ledger["aux"]["holders"]["s1"] == "1"


def t_restore_after_controller_kill(tmp):
    f, c, svc = setup(tmp)
    add(c, "1", role="validation", resources=["gpu"], kind="validation",
        workload=f"bash {svc} check-down; sleep 2", files=[])
    # a small controller process drives the window; kill it after the service
    # is stopped. The detached window supervisor must still restore it.
    script = (
        "import sys, time\n"
        f"sys.path.insert(0, {str(REPO / 'lib')!r})\n"
        "from codic.paths import Codic\n"
        "from codic.controller import Controller\n"
        "from codic_fleet.backend import MockBackend\n"
        "from codic_fleet.runner import Runner\n"
        f"f = Codic({str(f.root)!r})\n"
        "c = Controller(f)\nfrom codic_fleet import install as _fi\n_fi(c)\n"
        f"r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.root), "
        f"bin_path={BIN!r}, max_workers=4)\n"
        "while True:\n"
        "    r.tick()\n"
        "    time.sleep(0.02)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", script],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            if (tmp / "state").read_text().strip() == "down":
                break
            time.sleep(0.02)
        else:
            raise AssertionError("service was never stopped")
        proc.kill()
        proc.wait(timeout=5)
        deadline = time.time() + 15
        while time.time() < deadline:
            if (tmp / "state").read_text().strip() == "up":
                break
            time.sleep(0.05)
        else:
            raise AssertionError("detached supervisor did not restore the service")
    finally:
        if proc.poll() is None:
            proc.kill()


def t_quarantine_needs_verified_resume(tmp):
    f, c, svc = setup(tmp)
    add(c, "1", role="validation", resources=["badwin"], kind="validation",
        workload="true", files=[])
    claim(c, "1", "win-1-a1")
    window_intent(f, "1", "win-1-a1", "true", [])
    r = runner(f, tmp)
    for _ in range(200):
        r.tick()
        st = c.state()
        if st.resource_ledger["badwin"]["phase"] == "quarantined":
            break
        time.sleep(0.02)
    assert c.state().resource_ledger["badwin"]["phase"] == "quarantined"
    assert c.state().tickets["1"].status == "review_ready", \
        "a failed window is judged, not re-run (#judged-once)"
    try:
        c.resource_resume("resume-blind", "badwin", actor=MAINT)
        raise AssertionError("quarantined resource must not resume blindly")
    except Rejection as e:
        assert "quarantined" in str(e), str(e)
    # repair the hook, then verify with an independent supervisor
    cap = f.capacity_path.read_text().replace('restore = ["false"]',
                                              'restore = ["true"]')
    f.capacity_path.write_text(cap)
    c2 = fleet_install(Controller(f))
    session = "sup-badwin-verify"
    c2.resource_verify("verify", "badwin", session=session,
                       deadline=_fmt(_parse(now_utc()) + timedelta(seconds=30)),
                       actor=MAINT)
    Supervisor(f.state / "supervisors").launch(session, ["true", "true"], timeout=10)
    for _ in range(200):
        reconcile(c2, MockBackend(f.sessions_dir),
                  supervisor=Supervisor(f.state / "supervisors"))
        if c2.state().resource_ledger["badwin"]["phase"] == "free":
            break
        time.sleep(0.02)
    led = c2.state().resource_ledger["badwin"]
    assert led["phase"] == "free", led
    assert led["drained"] is False


if __name__ == "__main__":
    for name, fn in [
        ("per-ticket plus role resources", t_per_ticket_plus_role),
        ("shared capacity, drain, window, resume", t_shared_capacity_and_window),
        ("restore after controller kill", t_restore_after_controller_kill),
        ("quarantine requires verified resume", t_quarantine_needs_verified_resume),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print("ALL PASSED")
