#!/usr/bin/env python3
"""Review/approve launches must survive diffs that starve mandatory context
(issue #264).

The review prompt embeds the commit diff and the mandatory knowledge bundle
shares the one ticket allowance with it. A large submission used to leave no
room for mandatory context: every reviewer launch died on ContextIncomplete
until the stage guard capped, with no remedy naming the diff. The launcher
now elides the diff to a stat-only projection (the worktree has the full
commit) and, if even that cannot fit, holds with the diff size named.

Run: python3 tests/test_review_context_264.py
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
from codic_fleet.runner import ContextIncomplete, Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
BIN = str(REPO / "bin" / "codic")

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
[roles.reviewer]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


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
    tmp = Path(tempfile.mkdtemp(prefix="codic-ctx264-"))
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


def rig(tmp: Path, extra_policy: str = ""):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    if extra_policy:
        base = f.policy_path.read_text() if f.policy_path.exists() else ""
        f.policy_path.write_text(base + extra_policy)
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    r = Runner(c, FakeBackend(), cwd=str(f.repo), bin_path=BIN)
    return f, c, r


def review_ready(f, c, lines: int):
    c.add_ticket("add-T1", "T1", title="t", role="implementer",
                 question="Q?", acceptance="true", files=["big.py"],
                 deps=[], actor=MAINT)
    cl = c.claim("cl-1", "T1", worker="w-1", actor=IMPL)
    ep = cl.result["lease_epoch"]
    (f.repo / "big.py").write_text(
        "".join(f"line{i} = {i}\n" for i in range(lines)))
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "work")
    commit = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    c.submit("su-1", "T1", worker="w-1", lease_epoch=ep, commit=commit,
             evidence="ev", actor=IMPL)
    c.knowledge_add("k1", {"id": "k1", "kind": "constraint",
                           "title": "standing rule",
                           "body": "never do the forbidden thing " * 40,
                           "scope": "ticket:T1"}, actor=MAINT)
    return c.state().tickets["T1"]


def build(d: str) -> str:
    return "review prompt\n# Diff\n" + d[:20000] + "\n# Evidence\nthe evidence"


def t_elides_large_diff(tmp):
    # budget must exceed the 1500-token prompt reserve so the elided
    # launch has room for the mandatory bundle, while the full diff
    # (~13k tokens) cannot fit.
    f, c, r = rig(tmp, "[context]\nticket = 2500\n")
    t = review_ready(f, c, lines=3000)
    diff = git(f.repo, "show", t.commit).stdout
    assert len(diff) > 20000, "fixture must produce a diff that overflows"
    out = r._diff_fitted_prompt(t, build, diff)
    assert "Full diff elided" in out, "large diff must be elided to stat-only"
    assert "git show HEAD" in out, "elision must tell the agent how to read it"
    assert "big.py" in out, "stat projection must still name the files"
    assert "never do the forbidden thing" in out, \
        "mandatory knowledge must survive the elision"


def t_small_diff_not_elided(tmp):
    f, c, r = rig(tmp)
    t = review_ready(f, c, lines=5)
    diff = git(f.repo, "show", t.commit).stdout
    out = r._diff_fitted_prompt(t, build, diff)
    assert "Full diff elided" not in out, "small diffs must ride intact"
    assert "line0 = 0" in out, "the real diff content must be in the prompt"


def t_no_diff_reraises(tmp):
    # Validation-kind launches carry no diff: the original hold-gate
    # remedy (raise the budget) must surface unchanged.
    f, c, r = rig(tmp, "[context]\nticket = 10\n")
    t = review_ready(f, c, lines=5)
    try:
        r._diff_fitted_prompt(t, build, "")
        raise AssertionError("empty diff must still raise when mandatory fits not")
    except ContextIncomplete as e:
        assert "does not fit even elided" not in str(e), \
            f"no-diff case must not claim elision: {e}"


def t_still_incomplete_names_diff(tmp):
    f, c, r = rig(tmp, "[context]\nticket = 10\n")
    t = review_ready(f, c, lines=3000)
    diff = git(f.repo, "show", t.commit).stdout
    try:
        r._diff_fitted_prompt(t, build, diff)
        raise AssertionError("budget 10 must not fit even elided")
    except ContextIncomplete as e:
        assert "does not fit even elided" in str(e), e
        assert "tokens" in str(e), f"message must name the diff size: {e}"


if __name__ == "__main__":
    for fn in [t_elides_large_diff, t_small_diff_not_elided,
               t_no_diff_reraises, t_still_incomplete_names_diff]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
