#!/usr/bin/env python3
"""Prepared preconditions gate window claims (issue #186).

Live failure: after a device ticket's prepared run pointer was consumed,
`codic resume` led the runner to claim -> resource.acquire -> pre-exec
fail ("expected exactly one active window pointer, found 0") -> restore
-> requeue, every few seconds (T45 attempts 357-366 in ~90 s; earlier
T34 to 190, T45 to 346). Each blind cycle drained the GPU, stopped and
restored the serving container, and burned the attempt counter until it
stopped meaning anything.

Fix: a resource may declare a cheap `pre_claim` hook. The runner runs it
BEFORE claiming a window ticket that requires the resource; when it
fails, the ticket stays proposed with a blocked note naming the cause -
no claim, no drain, no attempt spent. The #178 backoff+cap remains the
second line of defense for resources without the hook.

Run: python3 tests/test_preclaim_186.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}

FAILURES: list[str] = []

CAP_TMPL = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
[roles.implementer]
models = ["cheap"]
limit = 2
[resources.svc]
[resources.gpu0]
exclusive = true
recovery_deadline_secs = 30
drains = ["svc"]
[resources.gpu0.hooks]
pre_claim = ["test -e {ptr}"]
pre_exec = ["true"]
restore = ["true"]
health = ["true"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-186-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  ERR  {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class FakeBackend:
    name = "herdr"

    def __init__(self):
        self._live: set[str] = set()

    def available(self):
        return True

    def list_sessions(self):
        return sorted(self._live)

    def live(self, name):
        return name in self._live

    def terminate(self, name):
        self._live.discard(name)

    def launch(self, session, cmd, cwd, env):
        self._live.add(session)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(
        CAP_TMPL.format(ptr=str(tmp / "pointer")))
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    r = Runner(c, FakeBackend(), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r


def add_window(c, tid="D"):
    c.add_ticket(f"add-{tid}", tid, title="device validation",
                 role="implementer", question="does it serve?",
                 acceptance="true", files=[], deps=[], actor=MAINT,
                 kind="validation", resources=["gpu0"], workload="true")


def t_unprepared_device_is_not_claimed(tmp):
    f, c, r = rig(tmp)
    add_window(c)
    rep = r.tick()
    t = c.state().get("D")
    assert t.status == "proposed" and t.attempts == 0, \
        f"no pointer: no claim, no attempt spent ({t.status}/{t.attempts})"
    assert not (c.state().resource_ledger.get("svc") or {}).get("drained"), \
        "the device must not even be drained"
    b = rep["blocked"].get("implement", "")
    assert "precondition unmet" in b and "gpu0" in b and "(#186)" in b, b
    rep2 = r.tick()
    assert "precondition unmet" in rep2["blocked"].get("implement", ""), \
        "the note repeats every tick until prepared"


def t_preparing_the_pointer_dispatches(tmp):
    f, c, r = rig(tmp)
    add_window(c)
    r.tick()
    assert c.state().get("D").attempts == 0
    (tmp / "pointer").write_text("run-1\n")   # the prepare step
    r.tick()
    t = c.state().get("D")
    assert t.attempts >= 1, "a prepared device dispatches on the next tick"
    rep = r.tick()
    assert "precondition unmet" not in rep["blocked"].get("implement", "")


def t_plain_tickets_unaffected(tmp):
    f, c, r = rig(tmp)
    add_window(c)                        # blocked: no pointer
    c.add_ticket("add-N", "N", title="plain", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 actor=MAINT)
    rep = r.tick()
    assert c.state().get("N").attempts == 1, \
        "tickets without the gated resource dispatch normally"
    assert c.state().get("D").attempts == 0


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
