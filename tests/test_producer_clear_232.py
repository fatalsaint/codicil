#!/usr/bin/env python3
"""#232: a proposed ticket carrying a stale producer commit (recorded by a
lost attempt) wedges dispatch forever: the #175 divergence gate sees the
producer diff touching a path the amended contract no longer declares and
refuses every claim - while requeue refuses ("proposed; nothing to
requeue"), attempt-fail needs a lease, and amend only unions files. The
only escape was declaring the trap file in the scope: ugly, and it baked
harness config into the ticket.

Fix: `codic ticket amend <id> --clear-producer` journals
ticket.producer_clear: clears t.commit and drops the rejected_commit
finding pointer (textual findings survive); the blocked note now names
the op.

Run: python3 tests/test_producer_clear_232.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
IMPLW = {"role": "implementer", "id": "w-1"}
REVW = {"role": "reviewer", "id": "r-1"}
BIN = str(REPO / "bin" / "codic")

CAP = """
[pool]
global = 8
[providers.p]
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
provider = "p"
cost = "free"
agent_model = "u"
agent = "omp"
[roles.implementer]
models = ["m"]
[roles.reviewer]
models = ["u"]
[policy]
strict_family_separation = false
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-232-"))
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
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=True).stdout


def setup(tmp: Path):
    repo = tmp / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("seed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "seed")
    # a commit touching b.py - OUT of the ticket scope ["a.py"]
    (repo / "b.py").write_text("trap\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "trap touch")
    sha = git(repo, "rev-parse", "HEAD").strip()
    f = Codic(repo / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    return f, Controller(f), sha


def wedge(c, sha):
    """The T23 shape: lost attempt rejected, proposed ticket carries the
    producer commit + rejected_commit pointer."""
    c.add_ticket("add-1", "1", title="t1", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 priority=0, actor=MAINT)
    c.claim("c-1", "1", worker="w-1", actor=IMPL, session="impl-1-a1")
    c.submit("sub-1", "1", worker="w-1", lease_epoch=1, commit=sha,
             evidence="e1", actor=IMPLW)
    c.verdict("ver-1", "1", reviewer="r-1", decision="reject",
              findings=["bad diff"], review_of=sha, model_id="u", actor=REVW)
    t = c.state().get("1")
    assert t.status == "proposed" and t.commit == sha, \
        f"wedge setup failed: {t.status} {t.commit}"


def runner(f, tmp):
    p = tmp / "control.json"
    p.write_text(json.dumps({"worker": {"*": "submit"},
                             "review": {"*": "accept"},
                             "approver": {"*": "accept"}}))
    return Runner(Controller(f), MockBackend(f.sessions_dir),
                  control=str(p), cwd=str(f.root.parent), bin_path=BIN)


def cli(f, *args, op=None):
    argv = [sys.executable, BIN, "--codic", str(f.root), "ticket", *args]
    if op:
        argv += ["--op-id", op]
    return subprocess.run(argv, capture_output=True, text=True)


# -- (a) the wedge clears and dispatch proceeds -----------------------------

def t_wedge_clears_then_dispatches(tmp):
    f, c, sha = setup(tmp)
    wedge(c, sha)
    r = runner(f, tmp)
    t = c.state().get("1")
    div = r._producer_divergence(t)
    assert div and div[0] == sha and "b.py" in div[1], \
        f"expected the #175 wedge first, got {div}"
    r.tick()
    assert c.state().get("1").status == "proposed", \
        "wedge must block dispatch before the clear"
    res = cli(f, "amend", "1", "--clear-producer", op="pc-1")
    assert res.returncode == 0, res.stderr[:300]
    t = c.state().get("1")
    assert not t.commit, f"stale commit survives: {t.commit}"
    assert not any(isinstance(x, dict) and "rejected_commit" in x
                   for x in t.findings), "producer pointer survives"
    assert "bad diff" in [str(x) for x in t.findings], \
        "textual findings must survive - repair guidance is not the pointer"
    assert r._producer_divergence(t) is None
    res2 = cli(f, "amend", "1", "--clear-producer", op="pc-1-again")
    assert res2.returncode == 1 and "no producer lineage" in res2.stderr, \
        "cleared ticket must refuse a second clear (nothing left)"
    r.tick()
    assert c.state().get("1").status == "implementing", \
        f"cleared ticket must dispatch, got {c.state().get('1').status}"


# -- (b) nothing to clear is refused ----------------------------------------

def t_no_lineage_refused(tmp):
    f, c, sha = setup(tmp)
    c.add_ticket("add-2", "2", title="t2", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 priority=0, actor=MAINT)
    res = cli(f, "amend", "2", "--clear-producer", op="pc-2")
    assert res.returncode == 1 and "no producer lineage" in res.stderr, \
        f"expected lineage refusal, got rc={res.returncode} {res.stderr[:200]}"


# -- (c) only proposed; not combinable --------------------------------------

def t_status_and_combination_guards(tmp):
    f, c, sha = setup(tmp)
    c.add_ticket("add-3", "3", title="t3", role="implementer",
                 question="Q?", acceptance="true", files=["a.py"], deps=[],
                 priority=0, actor=MAINT)
    c.claim("c-3", "3", worker="w-3", actor=IMPL, session="impl-3-a1")
    res = cli(f, "amend", "3", "--clear-producer", op="pc-3")
    assert res.returncode == 1 and "only for proposed" in res.stderr, \
        res.stderr[:200]
    res2 = cli(f, "amend", "3", "--question", "new?", "--clear-producer",
               op="pc-3b")
    assert res2.returncode == 2 and "cannot be combined" in res2.stderr, \
        res2.stderr[:200]
    res3 = cli(f, "amend", "3", "--replace-files", "--clear-producer",
               op="pc-3c")
    assert res3.returncode == 2 and "cannot be combined" in res3.stderr, \
        "--replace-files must not silently ride along (#240 review): " \
        + res3.stderr[:200]


# -- (d) the blocked note names the escape op -------------------------------

def t_blocked_note_names_escape(tmp):
    f, c, sha = setup(tmp)
    wedge(c, sha)
    r = runner(f, tmp)
    r.tick()
    report = json.dumps(r.tick(), default=str)
    assert "--clear-producer" in report, \
        "the divergence blocked note must name the escape op"


def main():
    tests = [
        ("wedge blocks, --clear-producer clears, dispatch proceeds",
         t_wedge_clears_then_dispatches),
        ("no producer lineage is refused", t_no_lineage_refused),
        ("only proposed tickets; not combinable with contract edits",
         t_status_and_combination_guards),
        ("the #175 blocked note names the escape op",
         t_blocked_note_names_escape),
    ]
    print("[producer-clear-232]")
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
