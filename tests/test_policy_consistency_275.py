#!/usr/bin/env python3
"""Policy-consistency audit (#275): a configurable enforcement rule must
mean the same thing at every execution path.

#275 demonstrated the split on scope arbitration: Controller.claim exempts
declared mode (`and not declared`) but the runner's pre-dispatch
_scope_hold parked declared-overlapping tickets anyway, silently
re-enforcing the fence the policy removed. The audit found the same split
on qualification admission (claim exempts declared mode; _qual_block did
not) and on the prompt paths (guidance stated the fence unconditionally,
mechanically enforcing retired methodology through the prompt).

Run: python3 tests/test_policy_consistency_275.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import agent_worker  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "t"}
FAILURES: list[str] = []

CAP = """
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
[roles.implementer]
models = ["free"]
[roles.architect]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
[qualification]
required = {qual}
"""

POLICY_V2 = '[amendment]\nauto = "all"\n'
POLICY_DECLARED = '[preconditions]\nmode = "declared"\n'


class FakeBackend:
    name = "mock"

    def __init__(self, sessions_dir: Path):
        self.sessions_dir = sessions_dir

    def list_sessions(self):
        return []

    def live(self, name):
        return False

    def terminate(self, name):
        pass

    def launch(self, session, cmd, cwd, env):
        pass


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-pol275-"))
    old_root = os.environ.pop("CODIC_ROOT", None)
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
        if old_root is not None:
            os.environ["CODIC_ROOT"] = old_root
        else:
            os.environ.pop("CODIC_ROOT", None)
        shutil.rmtree(tmp, ignore_errors=True)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp: Path, policy: str, qual: str = "false"):
    f = Codic(tmp / ".codic")
    f.ensure()
    (f.repo / "product.py").write_text("print('ok')\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "seed")
    f.capacity_path.write_text(CAP.format(qual=qual))
    f.policy_path.write_text(policy)
    return f


def add(c, tid, files):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=list(files),
                 deps=[], priority=0, actor=MAINT)


# -- scope arbitration: runner must mirror the controller's exemption ------
def t_scope_hold_declared_does_not_park(tmp):
    f = rig(tmp, POLICY_DECLARED)
    c = Controller(f)
    r = Runner(c, FakeBackend(tmp / "sessions"), cwd=str(f.root),
               bin_path=str(REPO / "bin" / "codic"))
    add(c, "T1", ["product.py"])
    add(c, "T2", ["product.py"])
    c.claim("c-T1", "T1", worker="w1", actor=IMPL, session="w-T1")
    state = c.state()
    assert state.tickets["T1"].status == "implementing"
    assert r._scope_hold(state.tickets["T2"], state) == "", \
        "declared mode: declared-file overlap is coordination metadata; " \
        "the runner must not park what Controller.claim admits"


def t_scope_hold_v2compat_still_parks(tmp):
    f = rig(tmp, POLICY_V2)
    c = Controller(f)
    r = Runner(c, FakeBackend(tmp / "sessions"), cwd=str(f.root),
               bin_path=str(REPO / "bin" / "codic"))
    add(c, "T1", ["product.py"])
    add(c, "T2", ["product.py"])
    c.claim("c-T1", "T1", worker="w1", actor=IMPL, session="w-T1")
    state = c.state()
    assert r._scope_hold(state.tickets["T2"], state), \
        "v2-compat mode keeps active-reservation arbitration (#259)"


# -- qualification admission: same split, same fix --------------------------
def t_qual_block_declared_exempt(tmp):
    f = rig(tmp, POLICY_DECLARED, qual="true")
    assert Controller(f).capacity.qualification_enforced, \
        "fixture must enforce qualification in capacity"
    c = Controller(f)
    r = Runner(c, FakeBackend(tmp / "sessions"), cwd=str(f.root),
               bin_path=str(REPO / "bin" / "codic"))
    add(c, "T1", ["product.py"])
    state = c.state()
    assert r._qual_block(state.tickets["T1"], state) == "", \
        "declared mode retires the qualification requirement at claim; " \
        "dispatch must not re-enforce it"


def t_qual_block_v2compat_still_blocks(tmp):
    f = rig(tmp, POLICY_V2, qual="true")
    c = Controller(f)
    r = Runner(c, FakeBackend(tmp / "sessions"), cwd=str(f.root),
               bin_path=str(REPO / "bin" / "codic"))
    add(c, "T1", ["product.py"])
    state = c.state()
    assert r._qual_block(state.tickets["T1"], state), \
        "v2-compat mode still requires qualification before dispatch (#179)"


# -- prompt paths: guidance states the fence the policy enforces ------------
def t_impl_prompt_fence_follows_policy(tmp):
    t = {"files": ["product.py"], "title": "x", "question": "q",
         "acceptance": "a"}
    f = rig(tmp, POLICY_V2)
    os.environ["CODIC_ROOT"] = str(f.root)
    p = agent_worker.implement_prompt("T1", t, "laws")
    assert "modify ONLY these paths" in p, \
        "enforced mode keeps the write-fence wording"
    f.policy_path.write_text(POLICY_DECLARED)
    p = agent_worker.implement_prompt("T1", t, "laws")
    assert "modify ONLY" not in p, \
        "declared mode must not instruct the agent to obey a fence " \
        "the policy removed"
    assert "coordination metadata" in p


def t_impl_prompt_reservation_guidance_follows_policy(tmp):
    # Maintainer decision (scope-discovery path): reservation guidance
    # is present in BOTH modes. In enforced mode it is gate compliance;
    # in declared mode it records the expansion in effective scope.
    # The fence wording itself stays mode-aware (previous test).
    t = {"files": ["product.py"], "title": "x", "question": "q",
         "acceptance": "a"}
    f = rig(tmp, POLICY_V2)
    os.environ["CODIC_ROOT"] = str(f.root)
    p = agent_worker.implement_prompt("T1", t, "laws", scope_cmd="SCOPECMD")
    assert "SCOPECMD" in p, "enforced mode: reserve before writing outside"
    f.policy_path.write_text(POLICY_DECLARED)
    p = agent_worker.implement_prompt("T1", t, "laws", scope_cmd="SCOPECMD")
    assert "SCOPECMD" in p, \
        "declared mode: guidance must offer the reservation recording path"
    assert "modify them as needed" in p


def t_review_prompt_scope_rule(tmp):
    t = {"files": ["product.py"], "title": "x", "question": "q",
         "acceptance": "a"}
    f = rig(tmp, POLICY_DECLARED)
    os.environ["CODIC_ROOT"] = str(f.root)
    p = agent_worker.review_prompt("T1", t, "abc1234", "diff", "laws")
    assert "Do not reject solely because changed files fall outside" in p, p[-800:]
    assert "same scrutiny as any other change" in p
    assert "unnecessary, incorrect, or unrelated" in p
    assert "incomplete against acceptance" in p
    f.policy_path.write_text(POLICY_V2)
    p = agent_worker.review_prompt("T1", t, "abc1234", "diff", "laws")
    assert "Do not reject solely because changed files fall outside" in p, \
        "the scope rule is uniform: mechanics judge scope, the reviewer judges work"


def t_architect_prompt_cost_follows_policy(tmp):
    t = {"files": ["product.py"], "title": "x", "question": "q",
         "acceptance": "a", "deps": []}
    f = rig(tmp, POLICY_V2)
    os.environ["CODIC_ROOT"] = str(f.root)
    p = agent_worker.architect_scope_prompt("T1", t, "laws", "QUALCMD")
    assert "write-scope failures" in p
    f.policy_path.write_text(POLICY_DECLARED)
    p = agent_worker.architect_scope_prompt("T1", t, "laws", "QUALCMD")
    assert "write-scope failures" not in p, \
        "the architect must not claim write-scope failures that cannot " \
        "happen under this policy"


if __name__ == "__main__":
    for fn in [t_scope_hold_declared_does_not_park,
               t_scope_hold_v2compat_still_parks,
               t_qual_block_declared_exempt,
               t_qual_block_v2compat_still_blocks,
               t_impl_prompt_fence_follows_policy,
               t_impl_prompt_reservation_guidance_follows_policy,
               t_review_prompt_scope_rule,
               t_architect_prompt_cost_follows_policy]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
