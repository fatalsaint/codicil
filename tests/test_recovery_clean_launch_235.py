#!/usr/bin/env python3
"""#235: integration recovery launched its interactive resolver into a
worktree left MID-MERGE by the harness. Interactive agents refuse to START
in a tree with an in-progress merge - verified live: agent-start timeout;
`git merge --abort` in the same dir fixes it in 4 seconds. The resolver
died before its first turn while the journal showed a live resolver lease.

Fix: reset the tree off the merge before launch (`merge --abort`, `reset
--hard` if still unmerged), write RECOVERY.md with both revisions and the
conflict list (git-excluded via `rev-parse --absolute-git-dir` - a
recovery worktree's `.git` is a FILE, so <tree>/.git/info is wrong), and
tell the prompt to run the merge itself as its first act. finalize still
refuses unresolved conflicts; validate still requires both parents.

Run: python3 tests/test_recovery_clean_launch_235.py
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-235-"))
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


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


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


def add_approved(c, tid, commit, files):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=files, deps=[],
                 actor=MAINT)
    cl = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", actor=IMPL)
    ep = cl.result["lease_epoch"]
    c.submit(f"su-{tid}", tid, worker=f"w-{tid}", lease_epoch=ep,
             commit=commit, evidence=f"ev-{tid}", actor=IMPL)
    c.verdict(f"vd-{tid}", tid, reviewer="r1", decision="accept", findings=[],
              review_of=commit, actor=REV)
    c.approve(f"ap-{tid}", tid, approver="a1", decision="accept", findings=[],
              review_of=commit, actor=APP)


def conflicting_pair(repo: Path, tid: str):
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "-B", f"impl-{tid}", base)
    (repo / "same.txt").write_text("IMPL\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "impl")
    impl = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "-B", "main", base)
    (repo / "same.txt").write_text("TARGET\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "target moved")
    git(repo, "checkout", "-q", "main")
    return impl


class Agents:
    """Stub native agents; records whether the tree was mid-merge at the
    moment START was called - that is the exact #235 failure surface."""

    def __init__(self):
        self.started: dict[str, str] = {}
        self.unmerged_at_start: dict[str, str] = {}
        self.merge_head_at_start: dict[str, bool] = {}
        self.prompts: dict[str, str] = {}
        self.labels: dict[str, str] = {}
        self.statuses: dict[str, str] = {}

    def start(self, name, kind, cwd, args=None, label=""):
        self.started[name] = cwd
        self.labels[name] = label
        self.statuses[name] = "idle"
        self.unmerged_at_start[name] = subprocess.run(
            ["git", "-C", cwd, "ls-files", "-u"],
            capture_output=True, text=True).stdout
        mh = subprocess.run(["git", "-C", cwd, "rev-parse", "--git-path",
                             "MERGE_HEAD"], capture_output=True,
                            text=True).stdout.strip()
        self.merge_head_at_start[name] = (Path(cwd) / mh).exists()

    def prompt(self, name, text):
        self.prompts[name] = text

    def status(self, name):
        return self.statuses.get(name, "idle" if name in self.started else "gone")

    def live(self, name):
        return name in self.started

    def stop(self, name):
        self.started.pop(name, None)

    def press_enter(self, name):
        pass


class NativeBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return list(self.agents.started)

    def live(self, name):
        return self.agents.live(name)

    def terminate(self, name):
        pass


def to_conflict(tmp):
    f, c = rig(tmp)
    impl = conflicting_pair(f.repo, "T24")
    add_approved(c, "T24", impl, ["same.txt"])
    c.merge_start("ms-1", "T24", actor=MAINT)
    head = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    c.integration_conflict("ic-1", "T24", classification="conflict",
                           reason="merge conflict: same.txt",
                           base=head, conflict_paths=["same.txt"],
                           actor=MAINT)
    return f, c, impl, head


# -- (a) the launch moment is a clean tree with a brief ----------------------

def t_resolver_starts_clean_with_brief(tmp):
    f, c, impl, head = to_conflict(tmp)
    agents = Agents()
    r = Runner(c, NativeBackend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.tick()
    name = "int-t24"
    assert name in agents.started, agents.started
    assert not agents.merge_head_at_start[name], \
        "#235: agent-start was called in a mid-merge tree (the live repro)"
    assert not agents.unmerged_at_start[name].strip(), \
        "unmerged index entries at agent-start: opencode never wakes"
    recdir = Path(agents.started[name])
    brief = (recdir / "RECOVERY.md").read_text()
    assert f"`git merge {impl}`" in brief, brief[:200]
    assert head in brief and impl in brief, "brief must name both revisions"
    assert "- `same.txt`" in brief, "brief must list the conflicts"
    p = agents.prompts.get(name, "")
    assert "RECOVERY.md" in p and "NO merge in progress" in p, p[-200:]


# -- (b) full round trip; RECOVERY.md never enters the resolution commit ----

def t_brief_stays_out_of_the_resolution(tmp):
    f, c, impl, head = to_conflict(tmp)
    agents = Agents()
    r = Runner(c, NativeBackend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.tick()
    recdir = Path(agents.started["int-t24"])
    # the resolver acts as briefed: merge first, keep both sides
    git(recdir, "merge", impl)               # conflicts on purpose
    (recdir / "same.txt").write_text("IMPL\nTARGET\n")
    git(recdir, "add", "-A")
    assert (recdir / "RECOVERY.md").exists()
    st = git(recdir, "status", "--porcelain").stdout
    assert "RECOVERY.md" not in st, \
        "brief must be git-excluded from the resolver's add -A"
    r.tick()                                 # marks the idle window
    r.tick()                                 # grace elapsed -> finalize
    t = c.state().get("T24")
    assert t.status == "review_ready", (t.status, t.integration)
    files = git(f.repo, "show", "--name-only", t.commit).stdout
    assert "same.txt" in files and "RECOVERY.md" not in files, \
        f"resolution commit contents wrong: {files}"


def main():
    tests = [
        ("resolver pane starts clean, brief names merge + both revisions",
         t_resolver_starts_clean_with_brief),
        ("brief excluded from the resolution commit (worktree .git is FILE)",
         t_brief_stays_out_of_the_resolution),
    ]
    print("[recovery-clean-launch-235]")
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
