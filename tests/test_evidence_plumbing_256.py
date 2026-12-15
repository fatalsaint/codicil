#!/usr/bin/env python3
"""Evidence plumbing: residue exemption and bound attachments (#256).

Fleet ninox T52 hit both gaps in an hour on one ticket:

1. Scope collision. Attempt a7 completed real work but collect refused
   it: `write-scope violation: ['.codic-evidence-draft.md']` - the
   runner's own in-tree draft artifact was not exempt from the #175
   check, so a full session died to drop a scratch file.
2. Host-suite results never reached the submission bundle: whatever the
   worker ran during its turns (long-running host suite, remote fixture
   host) had no supported path into the evidence, and the reviewer
   rejected the submission for containing no bounded host-suite result.

Fixes: session residue (`.codic-evidence*.md`, `opencode.json`) is
exempt from write-scope verification and collected (not committed);
`codic evidence attach` records a gate run with its exit code, output,
and the tree bytes it ran against, and finalize inlines the records
into the submission evidence marked BOUND or NOT-BOUND against the
submitted commit's tree.

Run: python3 tests/test_evidence_plumbing_256.py
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet import agent_worker, worktree  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w-a"}
BIN = str(REPO / "bin" / "codic")

CAP = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.i]
family = "i"
provider = "p"
cost = "free"
[roles.implementer]
models = ["i"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""

FAILURES: list[str] = []


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-256-"))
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


# -- (1) write-scope exemption --------------------------------------------------

def t_is_session_residue_root_only(tmp):
    assert worktree.is_session_residue(".codic-evidence.md")
    assert worktree.is_session_residue(".codic-evidence-draft.md")
    assert worktree.is_session_residue("opencode.json")
    assert not worktree.is_session_residue("src/.codic-evidence.md")
    assert not worktree.is_session_residue("app.py")


def t_verify_scope_exempts_residue(tmp):
    repo = tmp / "r"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit",
        "--allow-empty", "-qm", "base")
    (repo / "app.py").write_text("v1\n")
    (repo / ".codic-evidence-draft.md").write_text("draft notes\n")
    (repo / "outside.rs").write_text("sneak\n")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit",
        "-qm", "w")
    sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    viol = worktree.verify_scope(repo, sha, ["app.py"])
    assert viol == ["outside.rs"], viol    # draft exempt, real violation kept


def t_draft_survives_collect(tmp):
    """The T52 shape: real work plus a runner draft artifact plus a run
    log. The attempt must SUBMIT, the draft content must ride in the
    evidence, and neither file may reach the committed tree."""
    f, c, _, base = rig(tmp)
    epoch = fresh_claim(f, c, "c1")
    wt = worktree.ensure(f.repo, "256", epoch, base)
    (wt / "product.py").write_text("def f(): return 42\n")
    (wt / ".codic-evidence-draft.md").write_text("draft: ran the suite, green\n")
    (wt / ".codic-evidence.md").write_text("python3 -m pytest -> exit 0\n")
    rc, err = finalize(f, epoch, wt, base)
    assert rc == 0, (rc, err)
    t = c.state().get("256")
    assert t.status == "review_ready", (t.status, err)
    assert not [p for _, ty, p in events(f) if ty == "attempt.fail"], \
        "draft artifact killed the attempt"
    ev = (f.evidence_dir / t.evidence).read_text()
    assert "draft: ran the suite" in ev          # folded into the bundle
    assert "pytest -> exit 0" in ev
    files = git(f.repo, "show", "--name-only", "--format=",
                t.commit).stdout.splitlines()
    assert "product.py" in files
    assert not any(p.startswith(".codic-evidence") for p in files), files


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q", "-b", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit",
        "-qm", "base")
    c = Controller(f)
    c.add_ticket("add-256", "256", title="wire the suite",
                 role="implementer", question="does f() return 42?",
                 acceptance="pytest green", files=["product.py"], deps=[],
                 actor=MAINT)
    base = git(f.repo, "rev-parse", "main").stdout.strip()
    return f, c, None, base


def events(f):
    out = []
    for p in glob.glob(str(f.state / "events" / "*.json")):
        e = json.load(open(p))
        out.append((int(e["seq"]), e["type"], e.get("payload") or {}))
    return sorted(out)


def finalize(f, epoch, wt, base):
    return agent_worker.finalize_implement(
        f.root, f.repo, BIN, "256", epoch, "w-a", "m", str(wt),
        base=base, allow_zero_diff=False)


def attach(f, wt, tid, epoch, cmd):
    """`codic evidence attach` from inside the checkout, as the worker
    runs it."""
    return subprocess.run(
        [sys.executable, BIN, "--codic", str(f.root), "evidence", "attach",
         tid, "--epoch", str(epoch), "--cmd", cmd],
        cwd=str(wt), capture_output=True, text=True)


def fresh_claim(f, c, op="c-256"):
    return int(c.claim(op, "256", worker="w-a", actor=IMPL,
                       session="w-a").result["lease_epoch"])


# -- (2) attached gate output bound to the revision ------------------------------

def t_attach_bound_to_submission(tmp):
    f, c, _, base = rig(tmp)
    epoch = fresh_claim(f, c, "ca")
    wt = worktree.ensure(f.repo, "256", epoch, base)
    (wt / "product.py").write_text("def f(): return 42\n")
    r = attach(f, wt, "256", epoch,
               "grep -q 'return 42' product.py && "
               "echo \"host suite: 1 passed\"")
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert json.loads(r.stdout)["exit"] == 0
    rc, err = finalize(f, epoch, wt, base)
    assert rc == 0, (rc, err)
    t = c.state().get("256")
    assert t.status == "review_ready", (t.status, err)
    ev = (f.evidence_dir / t.evidence).read_text()
    assert "# attached gate output" in ev
    assert "[1/1 bound to " + t.commit[:12] + "]" in ev
    assert "host suite: 1 passed" in ev
    assert "exit=0" in ev and "[BOUND]" in ev
    # ingested: the epoch's records are consumed, not left to rot
    assert not list(Path(f.attachments_dir).glob("*"))


def t_attach_after_edits_is_not_bound(tmp):
    f, c, _, base = rig(tmp)
    epoch = fresh_claim(f, c, "cb")
    wt = worktree.ensure(f.repo, "256", epoch, base)
    (wt / "product.py").write_text("def f(): return 41\n")
    r = attach(f, wt, "256", epoch, "python3 -c 'print(\"ran on the old bytes\")'")
    assert r.returncode == 0, r.stderr
    (wt / "product.py").write_text("def f(): return 42\n")   # tree moved
    rc, err = finalize(f, epoch, wt, base)
    assert rc == 0, (rc, err)
    t = c.state().get("256")
    ev = (f.evidence_dir / t.evidence).read_text()
    assert "[NOT-BOUND]" in ev and "[0/1 bound to" in ev
    assert "ran on the old bytes" in ev   # facts still land


def t_attach_failure_still_recorded(tmp):
    f, c, _, base = rig(tmp)
    epoch = fresh_claim(f, c, "cc")
    wt = worktree.ensure(f.repo, "256", epoch, base)
    (wt / "product.py").write_text("def f(): return 42\n")
    r = attach(f, wt, "256", epoch, "python3 -c 'raise SystemExit(3)'")
    assert r.returncode == 1                       # mirrors the gate result
    assert json.loads(r.stdout)["exit"] == 3
    rc, err = finalize(f, epoch, wt, base)
    assert rc == 0, (rc, err)                      # attachment is evidence
    ev = (f.evidence_dir / c.state().get("256").evidence).read_text()
    assert "exit=3" in ev


def t_burned_epoch_attachments_swept(tmp):
    f, c, _, base = rig(tmp)
    e1 = fresh_claim(f, c, "cd")
    wt1 = worktree.ensure(f.repo, "256", e1, base)
    r = attach(f, wt1, "256", e1, "echo first attempt")
    assert r.returncode == 0, r.stderr
    c.attempt_fail(f"af-{e1}", "256", worker="w-a", lease_epoch=e1,
                   reason="burned", actor=IMPL)
    worktree.remove(f.repo, "256", e1)
    e2 = fresh_claim(f, c, "ce")
    wt = worktree.ensure(f.repo, "256", e2, base)
    assert (Path(f.attachments_dir) / f"256-e{e1}").is_dir()
    (wt / "product.py").write_text("def f(): return 42\n")
    rc, err = finalize(f, e2, wt, base)
    assert rc == 0, (rc, err)
    assert not (Path(f.attachments_dir) / f"256-e{e1}").exists(), \
        "older-epoch attachments survived the next attempt"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_") and callable(fn):
            check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for x in FAILURES:
            print(f"  {x}")
        sys.exit(1)
    print("all passed")
