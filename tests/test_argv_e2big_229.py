#!/usr/bin/env python3
"""#229: Linux refuses an exec whose single argv string exceeds 128 KiB
(MAX_ARG_STRLEN): a long-context session's run log embedded in
`submit --evidence <ev>` killed T26-e11 at finalize with
`[Errno 7] Argument list too long: /usr/bin/python3`. Same class one
call earlier: `_run_agent` appended the whole prompt (review/approve
embed the full `git show` diff, planner the full SPEC) as ONE argv entry.

Fix: `submit`/`resolve submit` accept `--evidence-file` (exactly one form
on submit), `verdict`/`approve` accept `--finding-file`, finalize rides a
temp file, `_run_agent` offloads prompts over 96 KiB to a file the agent
reads. Nothing is truncated: the journal stores the full payload.

Run: python3 tests/test_argv_e2big_229.py
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet import agent_worker  # noqa: E402
from codic.capacity import Capacity  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
BIN = str(REPO / "bin" / "codic")

BASE_CAP = """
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
[models.pm]
family = "f"
provider = "p"
cost = "free"
agent_model = "pm"
agent = "probe"
[roles.implementer]
models = ["m"]
[roles.reviewer]
models = ["u"]
[roles.approver]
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
[coding_agents.probe]
launch = "{probe}"
"""

# Stub launcher: reports whether it got the prompt inline on argv or as a
# file reference, and proves it could read the whole thing.
PROBE = """#!/bin/bash
last="${@: -1}"
p=$(printf '%s' "$last" | grep -oE '[^ ]*codic-prompt-[^ ]*\\.md' | head -1)
if [ -n "$p" ]; then
  echo "REF=$p"
  echo "LEN=$(wc -c < "$p")"
  grep -c PMHEAD "$p" | sed 's/^/HEADS=/'
else
  echo "INLINE_LEN=$(printf '%s' "$last" | wc -c)"
fi
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-229-"))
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


def setup(tmp: Path):
    repo = tmp / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("seed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "seed")
    f = Codic(repo / ".codic")
    f.ensure()
    probe = tmp / "probe.sh"
    probe.write_text(PROBE)
    probe.chmod(0o755)
    f.capacity_path.write_text(BASE_CAP.replace("{probe}", str(probe)))
    return f, Controller(f)


def add(c, tid, *, files=None):
    return c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                        question=f"Q{tid}?", acceptance="true",
                        files=[] if files is None else files, deps=[],
                        priority=0, actor=MAINT)


def claim(c, tid, session):
    return c.claim(f"c-{tid}", tid, worker=f"w-{tid}", actor=IMPL,
                   session=session)


def cli(f, *args, op=None):
    argv = [sys.executable, BIN, "--codic", str(f.root), *args]
    if op:
        argv += ["--op-id", op]
    return subprocess.run(argv, capture_output=True, text=True)


# -- (a) the kill site: finalize with a run log over the argv cap -----------

def t_finalize_big_runlog(tmp):
    f, c = setup(tmp)
    add(c, "1", files=["a.py"])
    claim(c, "1", "impl-1-a1")
    clone = tmp / "clone"
    subprocess.run(["git", "clone", "-q", str(f.repo), str(clone)], check=True)
    (clone / "a.py").write_text("work\n")
    big = "EVHEAD-MARKER\n" + ("run line\n" * 40000) + "\nEVTAIL-MARKER"
    assert len(big.encode()) > 128 * 1024, "payload must exceed MAX_ARG_STRLEN"
    (clone / ".codic-evidence.md").write_text(big)
    rc, errtxt = agent_worker.finalize_implement(
        str(f.root), str(f.repo), BIN, "1", 1, "w-1", "m", str(clone))
    assert rc == 0, f"finalize rc={rc}: {errtxt}"
    t = c.state().get("1")
    assert t.status == "review_ready", t.status
    blob = "".join(p.read_text(errors="replace")
                   for p in (f.evidence_dir).glob("*"))
    assert "EVHEAD-MARKER" in blob and "EVTAIL-MARKER" in blob, \
        "evidence boundaries lost"
    assert blob.count("run line") == 40000, \
        "run log was silently truncated in the journal"


# -- (b) the neighbor class: oversized prompt off argv at agent launch ------

def t_prompt_offload(tmp):
    probe = tmp / "probe.sh"  # setup() writes it; rebuild path for cap
    probe.write_text(PROBE)
    probe.chmod(0o755)
    cap_path = tmp / "cap.toml"
    cap_path.write_text(BASE_CAP.replace("{probe}", str(probe)))
    cap = Capacity.load(cap_path)
    prompt = "PMHEAD\n" + ("q" * 400_000)
    rc, out, err = agent_worker._run_agent(cap, "pm", prompt, tmp)
    assert rc == 0, f"probe rc={rc}: {err[:300]}"
    assert "PMHEAD" not in out.splitlines()[0], "prompt rode argv"
    m = re.search(r"REF=(\S+)", out)
    assert m, f"no prompt file reference reached the launcher: {out[:200]}"
    ln = int(re.search(r"LEN=(\d+)", out).group(1))
    assert ln >= 400_000, f"prompt file truncated: {ln} bytes"
    assert "HEADS=1" in out, "prompt content unreadable by the agent"
    assert not Path(m.group(1)).exists(), \
        "prompt file must not outlive the run"


# -- (c) CLI file forms: submit --evidence-file roundtrip + arg guard -------

def t_cli_evidence_file(tmp):
    f, c = setup(tmp)
    add(c, "1", files=["a.py"])
    claim(c, "1", "impl-1-a1")
    evfile = tmp / "ev.md"
    evfile.write_text("CLIHEAD\n" + ("z" * 200_000) + "\nCLITAIL")
    r = cli(f, "submit", "1", "--worker", "w-1", "--epoch", "1",
            "--commit", "c1", "--evidence-file", str(evfile),
            op="sub-file-1")
    assert r.returncode == 0, r.stderr[:300]
    assert c.state().get("1").status == "review_ready"
    blob = "".join(p.read_text(errors="replace")
                   for p in f.evidence_dir.glob("*"))
    assert "CLIHEAD" in blob and "CLITAIL" in blob
    assert blob.count("z" * 10) == 20000, "file evidence truncated"
    # neither form: a hard usage error naming the file option
    r2 = cli(f, "submit", "1", "--worker", "w-1", "--epoch", "1",
             "--commit", "c9", op="sub-none-1")
    assert r2.returncode == 2 and "--evidence-file" in r2.stderr, \
        r2.stderr[:300]


# -- (d) verdict --finding-file: agent-sized findings survive ---------------

def t_verdict_finding_file(tmp):
    f, c = setup(tmp)
    add(c, "1", files=["a.py"])
    claim(c, "1", "impl-1-a1")
    c.submit("sub-1", "1", worker="w-1", lease_epoch=1, commit="c1",
             evidence="e1", actor=IMPL)
    assert c.state().get("1").status == "review_ready"
    fnd = tmp / "fnd.md"
    fnd.write_text("FNDHEAD\n" + ("w" * 150_000) + "\nFNDTAIL")
    r = cli(f, "verdict", "1", "accept", "--reviewer", "r-1",
            "--commit", "c1", "--model", "u",
            "--finding-file", str(fnd), op="ver-1")
    assert r.returncode == 0, r.stderr[:300]
    assert c.state().get("1").status == "approval_ready"
    blob = "".join(p.read_text(errors="replace")
                   for p in f.events_dir.glob("*"))
    assert "FNDHEAD" in blob and "FNDTAIL" in blob, \
        "full finding must reach the journal"


def main():
    tests = [
        ("finalize survives a 360 KiB run log (no E2BIG, no truncation)",
         t_finalize_big_runlog),
        ("oversized agent prompt rides a file, not argv",
         t_prompt_offload),
        ("submit --evidence-file roundtrip; neither form is a usage error",
         t_cli_evidence_file),
        ("verdict --finding-file journals the full finding",
         t_verdict_finding_file),
    ]
    print("[argv-e2big-229]")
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
