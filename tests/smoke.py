#!/usr/bin/env python3
"""End-to-end smoke test for the codic CLI. No network, no herdr needed.

Creates a throwaway repo, clones the harness into .codic, inits with
backend=none, exercises the ticket/board/check/ledger/gate/scenario/dispatch
loop, then breaks invariants one by one and proves `codic check` goes red.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
FAILURES = []


def codic(repo: Path, *args: str, expect: int = 0, cwd: Path | None = None):
    r = subprocess.run([sys.executable, str(repo / ".codic" / "bin" / "codic"), *args],
                       cwd=str(cwd or repo), capture_output=True, text=True)
    tag = " ".join(args[:2])
    if r.returncode != expect:
        FAILURES.append(f"`codic {' '.join(args)}` exit {r.returncode} != {expect}\n"
                        f"stdout: {r.stdout[-800:]}\nstderr: {r.stderr[-800:]}")
        print(f"  ✗ {tag} (exit {r.returncode})")
    else:
        print(f"  ✓ {tag}")
    return r


def expect_contains(hay: str, needle: str, what: str):
    if needle in hay:
        print(f"  ✓ {what}")
    else:
        FAILURES.append(f"{what}: {needle!r} not in output:\n{hay[-800:]}")
        print(f"  ✗ {what}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="codic-smoke-"))
    try:
        repo = tmp / "myapp"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
        (repo / "AGENTS.md").write_text("# myapp\n\nBuild: make\n")
        (repo / "src").mkdir()
        (repo / "src" / "main.py").write_text("print('hi')\n")

        print("[1] install: clone to .codic + init")
        shutil.copytree(HERE, repo / ".codic")
        # #82: the install identity is the clone's HEAD; pin the copied
        # working tree so I22 has a clean baseline (production installs by
        # `git clone`, which is clean by construction). A clean copy needs
        # no commit: HEAD is already the identity.
        subprocess.run(["git", "-C", str(repo / ".codic"), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo / ".codic"), "-c", "user.name=smoke",
                        "-c", "user.email=smoke@local", "commit", "-qm", "smoke identity"],
                       capture_output=True)
        codic(repo, "init", "--backend", "none")
        expect_contains((repo / ".gitignore").read_text(), ".codic/", "outer .gitignore ignores .codic/")
        expect_contains((repo / "AGENTS.md").read_text(), "<!-- BEGIN codic -->", "AGENTS.md wired")
        st = repo / ".codic" / "state"
        for p in ("STATE.md", "NOTES.md", "queue/BOARD.md", "skills/implementer.md",
                  "gates/pins.toml", "scenarios/README.md", ".chain/NOTES.md.sha"):
            if (st / p).exists():
                print(f"  ✓ seeded {p}")
            else:
                FAILURES.append(f"missing seeded file: {p}")
                print(f"  ✗ missing {p}")
        r = subprocess.run(["git", "-C", str(st), "log", "--oneline"], capture_output=True, text=True)
        expect_contains(r.stdout, "codic genesis", "state/ has its own git history")
        r = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                           capture_output=True, text=True, check=True)
        if ".codic" not in r.stdout:
            print("  ✓ outer git status clean of .codic")
        else:
            FAILURES.append(f"outer git tracks .codic: {r.stdout}")

        print("[2] green path: ticket -> board -> check")
        codic(repo, "ticket", "new", "7", "--role", "implementer",
              "--title", "add retry to client",
              "--question", "Does the client retry 503s with backoff?",
              "--file", "src/client.py", "--accept", "pytest tests/test_retry.py")
        codic(repo, "ticket", "move", "7", "doing")
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "check green on fresh tree")
        expect_contains((st / "queue" / "BOARD.md").read_text(), "Does the client retry 503s", "board row rendered")
        expect_contains((st / "STATE.md").read_text(), "doing", "census rendered in STATE.md")

        print("[3] ledger + law")
        r = codic(repo, "ledger", "--title", "window policy v1", "--body", "marker-based admission.")
        expect_contains(r.stdout, "[L2]", "ledger entry L2")
        r = codic(repo, "law", "add", "--owner", "orchestrator", "--cite", "L2",
                  "--text", "Admission is marker presence, never a free-memory floor: "
                            "a floor once admitted a build that hard-killed the box.",
                  expect=0)
        r = codic(repo, "law", "add", "--owner", "orchestrator", "--cite", "L2",
                  "--text", "Always be nice to reviewers.", expect=1)
        expect_contains(r.stderr + r.stdout, "counterexample", "law add rejects a clause-less line")
        codic(repo, "check")

        print("[4] gates: pin, run, tamper")
        gate = repo / "scripts" / "smoke-gate.sh"
        gate.parent.mkdir(exist_ok=True)
        gate.write_text("#!/bin/sh\nexit 0\n")
        gate.chmod(0o755)
        codic(repo, "gate", "pin", str(gate))
        codic(repo, "gate", "run", "smoke-gate")
        gate.write_text("#!/bin/sh\nexit 0\n# quietly relaxed\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "does not match its pin", "I5 catches an edited frozen gate")
        gate.write_text("#!/bin/sh\nexit 0\n")
        codic(repo, "check")

        print("[5] scenarios + I8 leak detection")
        codic(repo, "scenario", "new", "S1", "--title", "retry honors backoff",
              "--predicate", "output_tokens == 128 AND backoff_seconds >= 1.0 AND attempts == 3")
        codic(repo, "check")
        leak = st / "queue" / "doing" / "7-add-retry-to-client.md"
        orig = leak.read_text()
        leak.write_text(orig + "\nNOTE: must satisfy output_tokens == 128 AND backoff_seconds >= 1.0 AND attempts == 3\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "predicate found in implementer-visible path", "I8 catches a ticket leak")
        leak.write_text(orig)
        codic(repo, "check")

        print("[6] dispatch: generated, capped, ticket-cited")
        r = codic(repo, "dispatch", "7", "--delta", "first dispatch", "--budget", "default model")
        expect_contains(r.stdout, "codic:dispatch v1 ticket=7", "dispatch marker")
        expect_contains(r.stdout, "Ticket: 7", "dispatch cites ticket")
        expect_contains(r.stdout, "codic report 7 done|blocked", "handoff names the report command")
        dsp = sorted((st / "dispatch").glob("*.md"))[-1]
        dsp.write_text(dsp.read_text() + "\nw1:p1 do the work\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "pane/tab id", "I6 catches pane-id addressing")
        dsp.unlink()
        codic(repo, "check")

        print("[6b] report: durable file, watchdog disarm, wake gap stated")
        (st / "watches" / "wdtest.watch").write_text(
            json.dumps({"target": "impl1", "wake": "orchestrator", "why": "dispatch ticket 7",
                        "after": 1800, "set_at": "2026-11-14T00:00:00Z"}) + "\n")
        r = codic(repo, "report", "7", "done", "all acceptance green; evidence state/evidence/7/run.md",
                  "--as", "impl1")
        expect_contains(r.stdout, "disarmed wdtest", "report disarms the armed watchdog")
        assert (st / "watches" / "wdtest.cancelled").exists(), "watch registration cancelled"
        reps = sorted((st / "reports").glob("*-7-done.md"))
        assert reps, "durable report file written"
        expect_contains(reps[-1].read_text(), "impl1  ticket 7  done", "report cites agent, ticket, status")
        expect_contains(r.stdout, "cannot wake orchestrator", "none backend states the wake gap")
        r = codic(repo, "report", "7", "done", "x", "--as", "not a name!", expect=1)
        assert r.returncode == 1, "report rejects an unnameable agent"
        codic(repo, "check")

        print("[7] invariant breakage: schema, chain, census drift")
        bad = st / "queue" / "ready" / "9-bad-ticket.md"
        bad.write_text("---\nid: 9\ntitle: x\nrole: implementer\nquestion: q\nbogus_key: 1\n---\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "unknown frontmatter key", "I4 catches off-schema keys")
        bad.unlink()
        st2 = st / "NOTES.md"
        backup = st2.read_text()
        st2.write_text(backup.replace("# NOTES", "# NOTES TAMPERED", 1))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "ledger chain", "I3 catches a rewritten ledger")
        st2.write_text(backup)
        (st / "queue" / "ready" / "8-sneaky.md").write_text(
            "---\nid: 8\ntitle: sneaky\nrole: reviewer\nquestion: q?\n---\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "census says", "I9 catches census/directory drift")
        (st / "queue" / "ready" / "8-sneaky.md").unlink()
        codic(repo, "board")
        codic(repo, "check")

        print("[8] addressing rules (R2/I6)")
        r = codic(repo, "prompt", "w1:p1", "hello", expect=1)
        expect_contains(r.stderr + r.stdout, "not a valid agent name", "pane-id target rejected")
        r = codic(repo, "run", "--wake", "nobody-here", "--", "true", expect=1)
        expect_contains(r.stderr + r.stdout, "backend 'none' cannot wake", "detached job refused without harness")
        r = codic(repo, "watch", "arm", "impl1", "--why", "ticket 7", expect=1)
        expect_contains(r.stderr + r.stdout, "watchdog must be able to wake", "watchdog refused without harness")
        r = codic(repo, "watch", "list")
        if r.returncode == 0:
            print("  ✓ watch list renders")

        print("[9] status + config")
        r = codic(repo, "status")
        expect_contains(r.stdout, "backend: none", "status renders")
        r = codic(repo, "config")
        expect_contains(r.stdout, '"launch_mode"', "config renders")

        print("[10] frontmatter: inline lists parse; empty lists round-trip (issue #2)")
        sys.path.insert(0, str(HERE / "lib"))
        from codic import ticket as T
        fm = T.parse_frontmatter("---\nid: 1\ntitle: t\nrole: implementer\n"
                                 "question: q\nblocked-by: [52, 53]\n---\n")
        if fm.get("blocked-by") != ["52", "53"]:
            FAILURES.append(f"inline list parsed as {fm.get('blocked-by')!r}")
        else:
            print("  ✓ inline list parses")
        fm = T.parse_frontmatter("---\nid: 1\ntitle: t\nrole: implementer\n"
                                 "question: q\nblocked-by: []\n---\n")
        if fm.get("blocked-by") != []:
            FAILURES.append(f"empty inline list parsed as {fm.get('blocked-by')!r}")
        else:
            print("  ✓ empty inline list parses to []")
        fm = {"id": "1", "title": "t", "role": "implementer", "question": "q",
              "files": [], "acceptance": ["pytest -q"], "blocked-by": ["52"]}
        rt = T.parse_frontmatter(T.render(fm))
        if not (rt["files"] == [] and rt["acceptance"] == ["pytest -q"]
                and rt["blocked-by"] == ["52"]):
            FAILURES.append(f"render->parse round trip broken: {rt}")
        else:
            print("  ✓ render -> parse round-trips empty and inline lists")
        mig = st / "queue" / "ready" / "12-migrated.md"
        mig.write_text("---\nid: 12\ntitle: migrated ticket\nrole: implementer\n"
                       "question: does an empty list survive I4?\nfiles: []\n"
                       "blocked-by: []\nacceptance:\n  - true\n---\n")
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "I4 accepts migrated empty-list tickets")
        mig.unlink()
        codic(repo, "board")

        print("[11] custom roles inherit defaults (issue #4)")
        cfg = repo / ".codic" / "codic.toml"
        cfg.write_text(cfg.read_text() + '\n[agents.scout]\ncount = 1\nprefix = "scout"\n')
        (st / "skills" / "scout.md").write_text("# scout skill\n\nRecon only; report in one line.\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "minimal custom role passes check with inherited defaults")
        codic(repo, "ticket", "new", "13", "--role", "scout", "--title", "recon deps",
              "--question", "Which deps are unmaintained?", "--accept", "true")
        r = codic(repo, "launch", "scout", expect=1)
        expect_contains(r.stdout + r.stderr, "cannot launch agents",
                        "custom role resolves through role_cfg")
        r = codic(repo, "launch", "nosuch", expect=1)
        expect_contains(r.stdout + r.stderr, "unknown agent role",
                        "unconfigured role gets a named diagnostic")
        (st / "queue" / "ready" / "13-recon-deps.md").unlink()
        codic(repo, "board")
        cfg.write_text(cfg.read_text() + "\n[agents.gossip]\nskill_budgt = 999\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "unknown key(s) skill_budgt",
                        "typo'd role key is named, not silently defaulted")

        print("[12] write scopes, pinned commits, cross-family review, merge queue")
        cfg.write_text(cfg.read_text().replace("\n[agents.gossip]\nskill_budgt = 999\n", "")
                       .replace("cross_family = false", "cross_family = true"))

        def git(*args):
            return subprocess.run(["git", "-c", "user.name=smoke", "-c", "user.email=smoke@local",
                                   "-C", str(repo), *args],
                                  capture_output=True, text=True, check=True)

        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "seed")
        sha = git("rev-parse", "HEAD").stdout.strip()

        # I13: two in-flight tickets sharing a write scope
        codic(repo, "ticket", "new", "14", "--role", "implementer", "--title", "touch core",
              "--question", "Q14?", "--file", "src/core.py", "--accept", "true")
        codic(repo, "ticket", "new", "15", "--role", "implementer", "--title", "also core",
              "--question", "Q15?", "--file", "src/core.py", "--accept", "true")
        codic(repo, "ticket", "move", "14", "doing")
        codic(repo, "ticket", "move", "15", "doing")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "[I13]", "overlapping write scopes fail")
        codic(repo, "ticket", "move", "15", "ready")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "disjoint write scopes pass")

        # I13 exam protection: a working ticket cannot scope onto the exam
        codic(repo, "ticket", "new", "37", "--role", "implementer", "--title", "gate fix",
              "--question", "Q37?", "--file", ".codic/state/gates/run.sh", "--accept", "true")
        codic(repo, "ticket", "move", "37", "doing")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "own exam", "a working ticket scoped onto gates fails")
        codic(repo, "ticket", "move", "37", "blocked")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "the same scope is inert once the ticket is not working")
        for p in (st / "queue" / "blocked").glob("37-*.md"):
            p.unlink()
        codic(repo, "board")

        # I14: done verdict must pin the exact commit reviewed
        codic(repo, "ticket", "move", "14", "done")
        ev14 = st / "evidence" / "14"
        ev14.mkdir(parents=True)
        (ev14 / "verdict.md").write_text("accept\n\nfindings: none.\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "[I14]", "verdict without a commit pin fails")
        (ev14 / "verdict.md").write_text("accept\n\ncommit: deadbeef1234567\n\nfindings: none.\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "[I14]", "verdict citing a nonexistent commit fails")

        # I15: cross-family review, opt-in
        t14 = next((st / "queue" / "done").glob("14-*.md"))
        t14.write_text(t14.read_text().replace("role: implementer",
                                               "role: implementer\nmodel: claude-opus-4-1"))
        (ev14 / "verdict.md").write_text(f"accept\n\ncommit: {sha}\nmodel: claude-sonnet-4-5\n\n"
                                         "findings: none.\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "[I15]", "same-family verdict fails when cross_family is on")
        (ev14 / "verdict.md").write_text(f"accept\n\ncommit: {sha}\nmodel: gpt-5.2\n\nfindings: none.\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "real commit + cross-family verdict passes")

        # merge queue: reviewed worktree lands under lock, ledger line written
        git("worktree", "add", "-q", "-b", "ticket-16", "work/wt/16")
        subprocess.run(["git", "-c", "user.name=smoke", "-c", "user.email=smoke@local",
                        "-C", str(repo / "work" / "wt" / "16"),
                        "commit", "-q", "--allow-empty", "-m", "ticket 16 work"], check=True)
        codic(repo, "ticket", "new", "16", "--role", "implementer", "--title", "land me",
              "--question", "Q16?", "--accept", "true")
        t16 = next((st / "queue" / "ready").glob("16-*.md"))
        t16.write_text(t16.read_text().replace("role: implementer",
                                               "role: implementer\nworktree: work/wt/16"))
        codic(repo, "ticket", "move", "16", "reviewed")
        r = codic(repo, "merge", "status")
        expect_contains(r.stdout, "queue: 16", "merge status lists the reviewed worktree")
        (st / "merge.lock").write_text(f"{os.getpid()} ticket 99 fake\n")
        r = codic(repo, "merge", "next", expect=1)
        expect_contains(r.stdout + r.stderr, "merge lock held", "a live lock blocks landing")
        (st / "merge.lock").unlink()
        r = codic(repo, "merge", "next")
        expect_contains(r.stdout, "merged ticket 16", "merge next lands the queue head")
        expect_contains((st / "NOTES.md").read_text(), "merge ticket 16 branch ticket-16",
                        "the merge writes its ledger line")
        expect_contains(" ".join(p.name for p in (st / "queue" / "reviewed").glob("16-*.md")),
                        "16-", "merging did not move the ticket (approver's job)")
        expect_contains(" ".join(p.name for p in (st / "queue" / "done").glob("16-*.md")) or "none",
                        "none", "the ticket did not reach done on its own")
        r = codic(repo, "merge", "next")
        expect_contains(r.stdout, "already merged", "a landed branch is not merged twice")
        # #48: an already-merged head awaiting close-out must not stall the queue
        git("worktree", "add", "-q", "-b", "ticket-35", "work/wt/35")
        subprocess.run(["git", "-c", "user.name=smoke", "-c", "user.email=smoke@local",
                        "-C", str(repo / "work" / "wt" / "35"),
                        "commit", "-q", "--allow-empty", "-m", "ticket 35 work"], check=True)
        codic(repo, "ticket", "new", "35", "--role", "implementer", "--title", "behind the parked one",
              "--question", "Q35?", "--accept", "true")
        t35 = next((st / "queue" / "ready").glob("35-*.md"))
        t35.write_text(t35.read_text().replace("role: implementer",
                                               "role: implementer\nworktree: work/wt/35"))
        codic(repo, "ticket", "move", "35", "reviewed")
        r = codic(repo, "merge", "next")
        expect_contains(r.stdout, "[skip 16:", "merge next skips a parked close-out ticket")
        expect_contains(r.stdout, "merged ticket 35", "merge next reaches the ticket behind it")
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "-f", "work/wt/35"],
                       capture_output=True)
        subprocess.run(["git", "-C", str(repo), "branch", "-q", "-D", "ticket-35"],
                       capture_output=True)
        for p in (st / "queue" / "reviewed").glob("35-*.md"):
            p.unlink()
        # #39: staged changes against the new HEAD after landing must be loud
        git("worktree", "add", "-q", "-b", "ticket-36", "work/wt/36")
        subprocess.run(["git", "-c", "user.name=smoke", "-c", "user.email=smoke@local",
                        "-C", str(repo / "work" / "wt" / "36"),
                        "commit", "-q", "--allow-empty", "-m", "ticket 36 work"], check=True)
        codic(repo, "ticket", "new", "36", "--role", "implementer", "--title", "desync land",
              "--question", "Q36?", "--accept", "true")
        t36 = next((st / "queue" / "ready").glob("36-*.md"))
        t36.write_text(t36.read_text().replace("role: implementer",
                                               "role: implementer\nworktree: work/wt/36"))
        codic(repo, "ticket", "move", "36", "reviewed")
        (repo / "staged-note.txt").write_text("staged before landing\n")
        subprocess.run(["git", "-C", str(repo), "add", "staged-note.txt"], check=True)
        r = codic(repo, "merge", "next", expect=1)
        expect_contains(r.stdout + r.stderr, "refusing to land on a dirty index",
                        "landing on a desynced index is refused, not misread as a conflict")
        subprocess.run(["git", "-C", str(repo), "reset", "-q"], capture_output=True)
        r = codic(repo, "merge", "next")
        expect_contains(r.stdout, "merged ticket 36", "landing proceeds once the index matches HEAD")
        (repo / "staged-note.txt").unlink()
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "-f", "work/wt/36"],
                       capture_output=True)
        subprocess.run(["git", "-C", str(repo), "branch", "-q", "-D", "ticket-36"],
                       capture_output=True)
        for p in (st / "queue" / "reviewed").glob("36-*.md"):
            p.unlink()
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the merge")

        print("[13] red fixture per invariant: I1, I2, I7, I10, I11, I12")
        # (I3, I4, I5, I6, I8, I9 fire in sections above; I13-I15 in [12].
        #  Rule: every invariant gets a state that must make check go red.)
        state_md = st / "STATE.md"
        orig_state = state_md.read_text()

        # I1: law over token budget
        state_md.write_text(orig_state.replace(
            "\n## Objectives", "\n" + "filler law padding. " * 1200 + "\n## Objectives"))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "[I1]", "law over budget fails")
        state_md.write_text(orig_state)

        # I2: law line citing a ledger id that does not exist
        state_md.write_text(orig_state.replace(
            "\n## Objectives",
            "\n- [L999] phantom ruling unless the repo is archived (maintainer, 2026-11-14)\n"
            "## Objectives"))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "[I2]", "law citing a dead ledger id fails")
        state_md.write_text(orig_state)

        # I7: done ticket without a reviewer verdict (I14 rides along)
        codic(repo, "ticket", "new", "17", "--role", "implementer", "--title", "no verdict",
              "--question", "Q17?", "--accept", "true")
        codic(repo, "ticket", "move", "17", "done")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "[I7]", "done without a verdict fails")
        expect_contains(r.stdout + r.stderr, "[I14]", "the missing verdict trips I14 too")
        ev17 = st / "evidence" / "17"
        ev17.mkdir(parents=True)
        (ev17 / "verdict.md").write_text(f"accept\n\ncommit: {sha}\nmodel: gpt-5.2\n\nnone.\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "verdict with pinned commit closes the ticket")

        # I11: hand-written dispatch, then dispatch citing a dead ticket
        (st / "dispatch" / "999-handwritten.md").write_text("do the thing\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "[I11]", "hand-written dispatch fails the marker rule")
        (st / "dispatch" / "999-handwritten.md").write_text(
            "<!-- codic:dispatch v1 ticket=999 -->\n\nTicket: 999\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "cites ticket 999 which does not exist",
                        "dispatch citing a dead ticket fails")
        (st / "dispatch" / "999-handwritten.md").unlink()

        # I12: role skill over its declared budget
        cfg.write_text(cfg.read_text() + "skill_budget = 5\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "[I12]", "skill over budget fails")
        cfg.write_text(cfg.read_text().replace("skill_budget = 5", "skill_budget = 1500"))

        # I10: running job waking a name that does not resolve (needs an
        # interactive backend; the none backend skips the roster check by design)
        if shutil.which("tmux"):
            cfg.write_text(cfg.read_text().replace('backend = "none"', 'backend = "tmux"'))
            (st / "runs").mkdir(exist_ok=True)
            (st / "runs" / "j1.wake").write_text('{"wake": "ghostslot"}')
            r = codic(repo, "check", expect=1)
            expect_contains(r.stdout + r.stderr, "[I10]",
                            "a job waking an unresolved name fails")
            (st / "runs" / "j1.wake").unlink()
            cfg.write_text(cfg.read_text().replace('backend = "tmux"', 'backend = "none"'))
        else:
            print("  - tmux absent; I10 red fixture skipped (roster check is backend-gated)")

        # I18: a stale managed block warns and never fails
        agents = repo / "AGENTS.md"
        keep = agents.read_text()
        agents.write_text(keep.replace("Boot rule:", "Boot rule (stale):"))
        r = codic(repo, "check")
        expect_contains(r.stdout, "[I18]", "a stale codic block in AGENTS.md warns")
        agents.write_text(keep)

        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "every fixture repaired; fleet green")

        print("[14] issue regressions: #8 #9 #10 #11")
        libdir = str(repo / ".codic" / "lib")

        # #8: verdict citing a commit real only in the codic install tree
        harness_sha = subprocess.run(["git", "-C", str(repo / ".codic"), "rev-parse", "HEAD"],
                                     capture_output=True, text=True).stdout.strip()
        codic(repo, "ticket", "new", "18", "--role", "implementer", "--title", "harness work",
              "--question", "Q18?", "--accept", "true")
        codic(repo, "ticket", "move", "18", "done")
        ev18 = st / "evidence" / "18"
        ev18.mkdir(parents=True)
        (ev18 / "verdict.md").write_text(f"accept\n\ncommit: {harness_sha}\nmodel: gpt-5.2\n\nnone.\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "install-tree commit resolves (issue #8)")
        (ev18 / "verdict.md").write_text("accept\n\ncommit: aabbccddeeff00\nmodel: gpt-5.2\n\nnone.\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "exists in neither", "fabricated sha still fails")
        (ev18 / "verdict.md").write_text(f"accept\n\ncommit: {harness_sha}\nmodel: gpt-5.2\n\nnone.\n")

        # #9: run_board(write=False) renders and measures without touching files
        before = (st / "STATE.md").read_text()
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import board as B\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "B.run_board(f, None, quiet=True, write=False)\n"
            "print('rendered')",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "rendered", "pure render mode runs (issue #9)")
        expect_contains((st / "STATE.md").read_text(), before, "pure render left STATE.md untouched")

        # #10: done collapses to a count line; only the active set can overflow
        verbose = ("---\nid: {i}\ntitle: old work {i} with a long descriptive title "
                   "that used to burn board tokens\nrole: implementer\nquestion: >\n"
                   "  Does this verbose historical work item with a long question about "
                   "parity and throughput actually close when verified end to end?\n---\n\nbody\n")
        for i in range(501, 601):
            (st / "queue" / "done" / f"{i}-old.md").write_text(verbose.format(i=i))
        r = codic(repo, "board")
        expect_contains(r.stdout, "BOARD.md", "board regenerates with 100 done tickets (issue #10)")
        board_text = (st / "queue" / "BOARD.md").read_text()
        expect_contains(board_text, "closed: done: 103", "done collapses to a count line")
        if "| 501 |" in board_text:
            FAILURES.append("done rows still rendered on the board (issue #10)")
            print("  ✗ done rows omitted")
        else:
            print("  ✓ done rows omitted")
        for i in range(701, 1101):
            (st / "queue" / "ready" / f"{i}-noise.md").write_text(verbose.format(i=i))
        r = codic(repo, "board", expect=1)
        expect_contains(r.stdout + r.stderr, "active set itself",
                        "overflow remedy names the active set, not done archiving")
        for i in range(701, 1101):
            (st / "queue" / "ready" / f"{i}-noise.md").unlink()
        for i in range(501, 601):
            (st / "queue" / "done" / f"{i}-old.md").unlink()
        codic(repo, "board")

        # #11: render keeps injected keys; the parser rejects off-schema loudly
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from codic import ticket as T\n"
            "out = T.render({'id':'1','title':'t','role':'implementer','question':'q',"
            "'branch':'ticket-1'})\n"
            "assert 'branch: ticket-1' in out, 'key dropped: ' + out\n"
            "try:\n"
            "    T.parse_frontmatter(out)\n"
            "except T.TicketError as e:\n"
            "    assert 'unknown frontmatter key' in str(e), e\n"
            "    print('loud')\n"
            "else:\n"
            "    raise SystemExit('silent acceptance of unknown key')",
            libdir], capture_output=True, text=True)
        expect_contains(r.stdout, "loud",
                        "render round-trips; parser rejects off-schema loudly (issue #11)")

        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after all issue regressions")

        print("[15] render_states honored and late-bound")
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import board as B, ticket as T\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "tickets, _ = T.all_tickets(f.queue)\n"
            "done_only = B.build_board(f, tickets, render_states=('done',))\n"
            "assert '## done (3)' in done_only, 'parameter ignored: ' + done_only\n"
            "assert 'closed: doing: 1, ready: 1, reviewed: 1' in done_only, done_only\n"
            "orig = B.RENDER_STATES\n"
            "B.RENDER_STATES = ('done',)\n"
            "swapped = B.build_board(f, tickets)\n"
            "B.RENDER_STATES = orig\n"
            "assert '## done (3)' in swapped, 'global swap ignored'\n"
            "print('honored')",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "honored",
                        "render_states honored per call and via global swap (issue #13)")

        print("[16] issue regressions: #15 #16 #17 #18 #19")

        # #15: plain dispatch arms nothing and no longer promises a watchdog
        r = codic(repo, "dispatch", "7", "--delta", "d2", "--budget", "b")
        expect_contains(r.stdout, "disarms any watchdog armed for you",
                        "dispatch footer promises only what report does (issue #15)")
        r = codic(repo, "watch", "list")
        armed = [ln for ln in r.stdout.splitlines() if " armed " in ln]
        if armed:
            FAILURES.append(f"plain dispatch armed a watch (issue #15): {armed}")
            print("  ✗ plain dispatch arms nothing")
        else:
            print("  ✓ plain dispatch arms nothing, and says so")

        # #16: two arms in the same second both survive
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "import codic.harness as H\n"
            "from codic import cli\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "class Stub:\n"
            "    name = 'stub'; interactive = True\n"
            "    def resolve(self, n): return True\n"
            "H.get = lambda f: Stub()\n"
            "a = cli._arm_watchdog(f, 'impl', 'why', 2, 'orchy')\n"
            "b = cli._arm_watchdog(f, 'appr', 'why', 2, 'orchy')\n"
            "assert a != b, f'both arms got {a}: one silently lost'\n"
            "files = {p.name for p in f.watches_dir.glob('*.watch')}\n"
            "assert a + '.watch' in files and b + '.watch' in files, files\n"
            "for p in f.watches_dir.glob('*.watch'): p.unlink()\n"
            "print('distinct')",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "distinct", "same-second arms both survive (issue #16)")

        # #17: archived ids are spent; a manual collision goes check red
        codic(repo, "ticket", "new", "19", "--role", "implementer", "--title", "retire me",
              "--question", "Q19?", "--accept", "true")
        codic(repo, "ticket", "move", "19", "done")
        (st / "archive").mkdir(exist_ok=True)
        p19 = next((st / "queue" / "done").glob("19-*.md"))
        p19.rename(st / "archive" / p19.name)
        r = codic(repo, "ticket", "new", "19", "--role", "implementer", "--title", "again",
                  "--question", "Q19 again?", expect=1)
        expect_contains(r.stdout + r.stderr, "already used", "archived id rejected (issue #17)")
        (st / "queue" / "ready" / "19-clone.md").write_text((st / "archive" / p19.name).read_text())
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "evidence/19/", "live+archive id collision fails I4")
        (st / "queue" / "ready" / "19-clone.md").unlink()

        # #19: deferred_files parses clean, contradicts loud, demands paperwork
        codic(repo, "ticket", "new", "21", "--role", "implementer", "--title", "defer work",
              "--question", "Q21?", "--accept", "true", "--file", "src/a.py",
              "--defer", "src/b.py (since 2026-11-16: ticket 16 owns it)")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "annotated deferral parses clean (issue #19)")
        t21 = next((st / "queue" / "ready").glob("21-*.md"))
        txt = t21.read_text().replace("  - src/a.py", "  - src/a.py\n  - src/b.py")
        t21.write_text(txt)
        r = codic(repo, "check")
        expect_contains(r.stdout, "both files and deferred_files",
                        "path in files and deferred_files warns")
        t21.write_text(txt.replace(" (since 2026-11-16: ticket 16 owns it)", ""))
        r = codic(repo, "check")
        expect_contains(r.stdout, "without '(since", "unannotated deferral warns")
        t21.unlink()
        codic(repo, "board")

        # #18: the public module surface is a contract; renames break here first
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from codic import board, ticket, state, config, check, harness\n"
            "surface = {\n"
            "    board: ('RENDER_STATES', 'STATE_ORDER', 'build_board', 'build_census', 'run_board'),\n"
            "    ticket: ('REQUIRED', 'OPTIONAL', 'LIST_KEYS', 'SCALAR_KEYS', 'render',\n"
            "             'parse_frontmatter', 'load', 'split', 'all_tickets'),\n"
            "    state: ('law_lines', 'set_census', 'roster_load', 'chain_verify', 'chain_checkpoint',\n"
            "            'atomic_write', 'dispatch_render', 'dispatch_check_size', 'now_utc', 'today'),\n"
            "    config: ('Codic', 'STATE_DIRS', 'BUDGET_LAW', 'BUDGET_CENSUS', 'BUDGET_BOARD',\n"
            "              'BUDGET_DISPATCH'),\n"
            "    harness: ('get', 'validate_name'),\n"
            "    check: ('run_check',),\n"
            "}\n"
            "for obj, names in surface.items():\n"
            "    missing = [n for n in names if not hasattr(obj, n)]\n"
            "    assert not missing, obj.__name__ + ' lost: ' + ', '.join(missing)\n"
            "print('public')",
            libdir], capture_output=True, text=True)
        expect_contains(r.stdout, "public", "public module surface intact (issue #18)")

        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after all regressions")

        print("[17] opencode model flag (issue #21)")
        r = subprocess.run([sys.executable, "-c",
            "import sys, tomllib\n"
            "from pathlib import Path\n"
            "cfg = tomllib.loads(Path(sys.argv[1], '.codic', 'codic.toml').read_text())\n"
            "oc = cfg['coding_agents']['opencode']\n"
            "assert oc['model_flag'] == '', 'opencode still carries: ' + oc['model_flag']\n"
            "print('noflag')",
            str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "noflag", "opencode template carries no model flag (issue #21)")
        cfg.write_text(cfg.read_text().replace(
            "[agents.supervisor]", '[agents.supervisor]\nagent = "opencode"\nmodel = "test/model"'))
        r = codic(repo, "launch", "supervisor", expect=1)
        expect_contains(r.stdout + r.stderr, "NOT passed to the agent",
                        "a role model with no flag to ride on warns loudly (issue #21)")
        cfg.write_text(cfg.read_text().replace(
            '[agents.supervisor]\nagent = "opencode"\nmodel = "test/model"', "[agents.supervisor]"))

        print("[18] enforcement takes: claims, landing, scopes, contract pins")

        # dispatch bytes are recorded as evidence
        dlog = st / "evidence" / "7" / "dispatches.log"
        if dlog.exists() and "sha256=" in dlog.read_text():
            print("  ✓ dispatch bytes recorded in evidence")
        else:
            FAILURES.append("dispatches.log missing or hashless")
            print("  ✗ dispatch bytes recorded")

        # claims rise per dispatch; foreign reports are refused; owner reports pass
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "e1 = cli._claim_ticket(f, '7', 'impl1')\n"
            "e2 = cli._claim_ticket(f, '7', 'impl1')\n"
            "assert (e1, e2) == (1, 2), f'epochs {e1},{e2}'\n"
            "print('epochs')",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "epochs", "claims rise per dispatch")
        r = codic(repo, "report", "7", "done", "late zombie report", "--as", "zombie1", expect=1)
        expect_contains(r.stdout + r.stderr, "claimed by 'impl1'",
                        "a foreign slot's report is refused")
        r = codic(repo, "report", "7", "done", "owner report lands", "--as", "impl1")
        expect_contains(r.stdout, "report file stands", "the owning slot still reports fine")

        # a dead claim slot strands the work visibly (stub interactive backend)
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import check as C\n"
            "class Stub:\n"
            "    name = 'stub'; interactive = True\n"
            "    def list_agents(self): return {}\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "C.run_check(f, Stub())",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "stranded", "a dead claim slot fails I10")
        (st / "claims" / "7.claim").unlink()

        # glob-aware scope collision, then exclusive resources, then the graph
        codic(repo, "ticket", "new", "22", "--role", "implementer", "--title", "glob a",
              "--question", "Q22?", "--accept", "true", "--file", "src/**")
        codic(repo, "ticket", "new", "23", "--role", "implementer", "--title", "glob b",
              "--question", "Q23?", "--accept", "true", "--file", "src/engine/x.rs")
        codic(repo, "ticket", "move", "22", "doing")
        codic(repo, "ticket", "move", "23", "doing")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "intersecting", "glob scope vs path collides")
        p22 = next((st / "queue" / "doing").glob("22-*.md"))
        p23 = next((st / "queue" / "doing").glob("23-*.md"))
        p23.write_text(p23.read_text().replace("  - src/engine/x.rs", "  - tools/x"))
        for p in (p22, p23):
            p.write_text(p.read_text().replace("role: implementer",
                                               "role: implementer\nresource: win-1"))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "exclusive windows",
                        "two workers on one resource fail")
        p23.write_text(p23.read_text().replace("resource: win-1\n", "")
                       .replace("role: implementer", "role: implementer\nblocked-by: [\"999\"]"))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "no live state or archive",
                        "unknown blocked-by target fails I4")
        p23.write_text(p23.read_text().replace("blocked-by: [\"999\"]", "blocked-by: [\"22\"]"))
        p22.write_text(p22.read_text().replace("resource: win-1\n", "")
                       .replace("role: implementer", "role: implementer\nblocked-by: [\"23\"]"))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "blocked-by cycle", "a blocked-by cycle fails I4")
        p22.unlink()
        p23.unlink()
        codic(repo, "board")

        # verdicts pin the contract; editing the ticket after review fails
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        codic(repo, "verdict", "14", "accept", "--commit", head, "--model", "gpt-5.2",
              "--note", "re-review through the tool")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "pinned verdict is green")
        t14 = next((st / "queue" / "done").glob("14-*.md"))
        t14.write_text(t14.read_text().replace("title:", "title: EDITED AFTER REVIEW x", 1))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "edited after review",
                        "a ticket edited after review invalidates its verdict")
        t14.write_text(t14.read_text().replace("title: EDITED AFTER REVIEW x", "title:", 1))

        # landing reconciles a crashed merge from git, never retries it
        codic(repo, "ticket", "new", "24", "--role", "implementer", "--title", "land me",
              "--question", "Q24?", "--accept", "true", "--worktree", "work/wt/24")
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "ticket-24",
                        "work/wt/24"], check=True, capture_output=True)
        (repo / "work" / "wt" / "24" / "f24.py").write_text("print('24')\n")
        subprocess.run(["git", "-C", str(repo / "work/wt/24"), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo / "work/wt/24"), "-c", "user.name=w",
                        "-c", "user.email=w@x", "commit", "-qm", "ticket 24 work"], check=True)
        codic(repo, "ticket", "move", "24", "reviewed")
        codic(repo, "ticket", "move", "16", "ready")   # clear the queue head
        subprocess.run(["git", "-C", str(repo), "merge", "-q", "--no-ff", "-m", "manual land",
                        "ticket-24"], check=True, capture_output=True)
        r = codic(repo, "merge", "next")
        expect_contains(r.stdout, "reconciled", "a crashed merge's ledger line is repaired")
        codic(repo, "verdict", "24", "accept", "--commit", head, "--model", "gpt-5.2")
        codic(repo, "ticket", "move", "24", "done")
        codic(repo, "ticket", "move", "16", "reviewed")
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", "work/wt/24"],
                       capture_output=True)

        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after all enforcement takes")

        print("[19] one ticket per session")

        # a slot with a live claim refuses the next ticket; --fresh bypasses
        # the refusal and goes for the relaunch (none backend cannot launch)
        codic(repo, "ticket", "new", "25", "--role", "implementer", "--title", "first",
              "--question", "Q25?", "--accept", "true")
        codic(repo, "ticket", "new", "26", "--role", "implementer", "--title", "second",
              "--question", "Q26?", "--accept", "true")
        codic(repo, "ticket", "move", "25", "doing")
        subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "cli._claim_ticket(f, '25', 'impl1')",
            libdir, str(repo)], capture_output=True, text=True, check=True)
        r = codic(repo, "dispatch", "26", "--delta", "next", "--send", "impl1", expect=1)
        expect_contains(r.stdout + r.stderr, "one ticket per session",
                        "a claimed slot refuses the next ticket")
        r = codic(repo, "dispatch", "26", "--delta", "next", "--send", "impl1",
                  "--fresh", expect=1)
        expect_contains(r.stdout + r.stderr, "cannot launch",
                        "--fresh skips the refusal and relaunches")

        # evidence stamps the slot's boot; a second ticket from one boot dies
        (st / "roster.json").write_text(json.dumps({
            "impl1": {"role": "implementer", "agent": "echo", "model": "", "mode": "pane",
                      "target": "x", "kind": "", "started": "2026-01-01T00:00:00Z"},
            "rev1": {"role": "reviewer", "agent": "echo", "model": "", "mode": "pane",
                     "target": "y", "kind": "", "started": "2026-01-02T00:00:00Z"}}, indent=1))
        codic(repo, "report", "25", "done", "first ticket from this boot", "--as", "impl1")
        stamped = [p for p in (st / "reports").glob("*-25-done.md")
                   if "boot=2026-01-01T00:00:00Z" in p.read_text()]
        if stamped:
            print("  ✓ report stamps the slot boot")
        else:
            FAILURES.append("report carries no boot stamp")
            print("  ✗ report stamps the slot boot")
        r = codic(repo, "report", "26", "done", "second ticket same boot",
                  "--as", "impl1", expect=1)
        expect_contains(r.stdout + r.stderr, "one ticket per session",
                        "a second report from one boot is refused")
        forged = st / "reports" / "20260101T000100Z-26-done.md"
        forged.write_text("2026-01-01T00:01:00Z  impl1  ticket 26  done  "
                          "boot=2026-01-01T00:00:00Z\nforged past the refusal\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout + r.stderr, "one ticket per session",
                        "one boot carrying two tickets fails I16")
        forged.unlink()

        # verdicts stamp too, and refuse a reviewer's second ticket
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        codic(repo, "verdict", "24", "accept", "--commit", head, "--as", "rev1")
        vstamped = [p for p in (st / "evidence" / "24").glob("verdict-*.md")
                    if "boot: 2026-01-02T00:00:00Z" in p.read_text()]
        if vstamped:
            print("  ✓ verdict stamps the slot boot")
        else:
            FAILURES.append("verdict carries no boot stamp")
            print("  ✗ verdict stamps the slot boot")
        r = codic(repo, "verdict", "25", "accept", "--commit", head, "--as", "rev1",
                  expect=1)
        expect_contains(r.stdout + r.stderr, "one ticket per session",
                        "a reviewer's second ticket from one boot is refused")

        for p in list((st / "queue" / "doing").glob("25-*.md")) + \
                 list((st / "queue" / "ready").glob("26-*.md")) + \
                 list((st / "dispatch").glob("26-*.md")) + \
                 list((st / "claims").glob("25.claim")):
            p.unlink()
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green with the freshness rule on")

        print("[20] sweep: claimed-work triage")
        r = codic(repo, "sweep")
        expect_contains(r.stdout, "(no claimed work)", "sweep on a quiet fleet")
        codic(repo, "ticket", "new", "27", "--role", "implementer", "--title", "talker",
              "--question", "Q27?", "--accept", "true")
        codic(repo, "ticket", "move", "27", "doing")
        subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "cli._claim_ticket(f, '27', 'imp27')",
            libdir, str(repo)], capture_output=True, text=True, check=True)
        r = codic(repo, "sweep")
        expect_contains(r.stdout, "no report since claim", "sweep flags the unreported slot")
        r = subprocess.run([sys.executable, "-c",
            "import sys, argparse; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli\n"
            "class Stub:\n"
            "    name = 'stub'; interactive = True\n"
            "    def list_agents(self): return {'imp27': {'state': 'idle'}}\n"
            "    def read(self, name, lines): return 'BLOCKED: resource window held by 22'\n"
            "import codic.harness as Hh\n"
            "Hh.get = lambda f: Stub()\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "cli.cmd_sweep(f, argparse.Namespace(lines=12))",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "BLOCKED: resource window", "sweep tails the silent slot")
        codic(repo, "report", "27", "blocked", "resource busy; waiting on window", "--as", "imp27")
        r = codic(repo, "sweep")
        expect_contains(r.stdout, "report landed", "sweep sees the blocked report")
        for p in list((st / "queue" / "doing").glob("27-*.md")) + \
                 list((st / "reports").glob("*-27-*.md")) + \
                 list((st / "claims").glob("27.claim")):
            p.unlink()
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green with sweep on")

        print("[21] cross-role dispatch boots the recipient (#26)")
        roster = json.loads((st / "roster.json").read_text())
        roster["arch1"] = {"role": "architect", "agent": "echo", "model": "test/arch-model",
                           "mode": "pane", "target": "z", "kind": "",
                           "started": "2026-01-03T00:00:00Z"}
        (st / "roster.json").write_text(json.dumps(roster, indent=1))
        codic(repo, "ticket", "new", "28", "--role", "implementer", "--title", "arch hardening",
              "--question", "Q28?", "--accept", "true")
        r = codic(repo, "dispatch", "28", "--delta", "harden", "--send", "arch1", expect=1)
        # full send path (stubbed interactive backend): claim and model stamp
        r = subprocess.run([sys.executable, "-c",
            "import sys, argparse; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli\n"
            "class Stub:\n"
            "    name = 'stub'; interactive = True\n"
            "    def list_agents(self): return {'arch1': {'state': 'idle'}}\n"
            "    def prompt(self, name, text, wait, timeout_ms): return ''\n"
            "import codic.harness as Hh\n"
            "Hh.get = lambda f: Stub()\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "a = argparse.Namespace(id='28', delta='harden', budget='default',\n"
            "                       send='arch1', fresh=False, no_watch=True)\n"
            "raise SystemExit(cli.cmd_dispatch(f, a))",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "state/skills/architect.md",
                        "cross-role dispatch boots the recipient's skill")
        expect_contains(r.stdout, "Ticket-role: implementer", "header names both roles")
        expect_contains(r.stdout, "Role: architect", "header leads with the boot role")
        assert r.returncode == 0, f"cross-role delivery failed: {r.stderr}"
        t28 = next((st / "queue" / "ready").glob("28-*.md")).read_text()
        if "model: test/arch-model" in t28:
            print("  ✓ dispatched model follows the recipient slot")
        else:
            FAILURES.append(f"cross-role dispatch did not stamp the model ({r.stdout[-200:]})")
            print("  ✗ dispatched model follows the recipient slot")
        if (st / "claims" / "28.claim").exists():
            print("  ✓ cross-role dispatch claims the ticket for the slot")
        else:
            FAILURES.append("cross-role dispatch left no claim")
            print("  ✗ cross-role dispatch claims the ticket for the slot")
        for p in list((st / "queue" / "ready").glob("28-*.md")) + \
                 list((st / "dispatch").glob("28-*.md")) + \
                 list((st / "claims").glob("28.claim")):
            p.unlink()
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green with the recipient boot rule")

        print("[22] retired scenarios and satellite pins (#30, #31)")
        # #30: front matter parses, so retirement actually retires
        (st / "scenarios" / "S99.md").write_text(
            "---\nid: S99\ntitle: leak probe\nstatus: retired\ndesignated: 2026-01-01\n---\n"
            "```predicate\nPRED-LEAK-99\n```\n")
        codic(repo, "ticket", "new", "31", "--role", "implementer", "--title", "probe",
              "--question", "PRED-LEAK-99?", "--accept", "true")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "retired scenario's leaked predicate is skipped")
        (st / "scenarios" / "S99.md").write_text(
            "---\nid: S99\ntitle: leak probe\nstatus: active\ndesignated: 2026-01-01\n---\n"
            "```predicate\nPRED-LEAK-99\n```\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "[I8]", "active scenario with the same leak still fails")
        (st / "scenarios" / "S99.md").unlink()
        for p in (st / "queue" / "ready").glob("31-*.md"):
            p.unlink()
        # #31: verdicts may pin commits in explicitly registered satellite repos
        sat = st
        subprocess.run(["git", "init", "-q"], cwd=str(sat), check=True)
        (sat / "sat-note.md").write_text("state history\n")
        subprocess.run(["git", "add", "-A"], cwd=str(sat), check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "sat"], cwd=str(sat), check=True)
        sat_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(sat),
                                 capture_output=True, text=True).stdout.strip()
        codic(repo, "ticket", "new", "30", "--role", "implementer", "--title", "sat pin",
              "--question", "Q30?", "--accept", "true")
        codic(repo, "ticket", "move", "30", "done")
        ev30 = st / "evidence" / "30"
        ev30.mkdir(parents=True, exist_ok=True)
        tp = next((st / "queue" / "done").glob("30-*.md"))
        tsha = hashlib.sha256(tp.read_bytes()).hexdigest()

        def verdict30(body):
            (ev30 / "verdict.md").write_text(body)

        verdict30(f"accept\n\ncommit: {sat_sha}\nmodel: gpt-5.2\n\n"
                  f"ticket-sha: {tsha}\n\nnone.\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "verdict pinning a state-satellite commit passes")
        verdict30("accept\n\nbaseline aabbccddeeff00 was checked\n\n"
                  f"ticket-sha: {tsha}\n\nnone.\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "[I14]", "prose-only sha does not satisfy the strict pin")
        planted = repo / ".codic" / "planted"
        planted.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(planted), check=True)
        (planted / "x").write_text("x\n")
        subprocess.run(["git", "add", "-A"], cwd=str(planted), check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "p"], cwd=str(planted), check=True)
        p_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(planted),
                               capture_output=True, text=True).stdout.strip()
        verdict30(f"accept\n\ncommit: {p_sha}\nmodel: gpt-5.2\n\n"
                  f"ticket-sha: {tsha}\n\nnone.\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "[I14]", "a planted repo under the install tree is no sha source")
        # #45: [check] satellite_roots replaces the hardcoded pair
        tools = repo / ".codic" / "tools"
        tools.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(tools), check=True)
        (tools / "nx-window.py").write_text("print('window')\n")
        subprocess.run(["git", "add", "-A"], cwd=str(tools), check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "tool"], cwd=str(tools), check=True)
        tools_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(tools),
                                   capture_output=True, text=True).stdout.strip()
        cfg_txt = (repo / ".codic" / "codic.toml").read_text()
        verdict30(f"accept\n\ncommit: {tools_sha}\nmodel: gpt-5.2\n\n"
                  f"ticket-sha: {tsha}\n\nnone.\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "a tools-satellite commit passes by default")
        (repo / ".codic" / "codic.toml").write_text(
            cfg_txt.replace('satellite_roots = ["state", "tools"]',
                            'satellite_roots = ["state"]'))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "[I14]", "dropping tools from satellite_roots drops its shas")
        (repo / ".codic" / "codic.toml").write_text(
            cfg_txt.replace('satellite_roots = ["state", "tools"]',
                            'satellite_roots = ["../outside"]'))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "escapes the install tree",
                        "a satellite root outside the install tree is refused")
        (repo / ".codic" / "codic.toml").write_text(cfg_txt)
        shutil.rmtree(tools)
        # leave the fleet green: restore the satellite verdict, retire fixtures
        verdict30(f"accept\n\ncommit: {sat_sha}\nmodel: gpt-5.2\n\n"
                  f"ticket-sha: {tsha}\n\nnone.\n")
        shutil.rmtree(planted)
        shutil.rmtree(sat / ".git")
        (sat / "sat-note.md").unlink()
        for p in (st / "queue" / "done").glob("30-*.md"):
            p.unlink()
        shutil.rmtree(ev30)
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the satellite fixtures")

        print("[23] dispatch respects verdict pins and booted slots (#28, #29)")
        roster = json.loads((st / "roster.json").read_text())
        roster["rev9"] = {"role": "reviewer", "agent": "echo", "model": "test/rev-model",
                          "mode": "pane", "target": "z", "kind": "",
                          "started": "2026-01-04T00:00:00Z"}
        roster["appr1"] = {"role": "approver", "agent": "echo", "model": "test/appr-model",
                           "mode": "pane", "target": "z", "kind": "",
                           "started": "2026-01-04T01:00:00Z"}
        (st / "roster.json").write_text(json.dumps(roster, indent=1))
        codic(repo, "ticket", "new", "32", "--role", "implementer", "--title", "pinned",
              "--question", "Q32?", "--accept", "true")
        codic(repo, "ticket", "new", "33", "--role", "implementer", "--title", "second",
              "--question", "Q33?", "--accept", "true")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo),
                              capture_output=True, text=True).stdout.strip()
        codic(repo, "verdict", "32", "accept", "--commit", head,
              "--model", "test/rev-model", "--as", "rev9")

        def stub_dispatch(tid, slot, force=False):
            return subprocess.run([sys.executable, "-c",
                "import sys, argparse; sys.path.insert(0, sys.argv[1])\n"
                "from pathlib import Path\n"
                "from codic.config import Codic\n"
                "from codic import cli\n"
                "class Stub:\n"
                "    name = 'stub'; interactive = True\n"
                "    def list_agents(self): return {'appr1': {'state': 'idle'},\n"
                "                                    'rev9': {'state': 'idle'}}\n"
                "    def prompt(self, name, text, wait, timeout_ms): return ''\n"
                "import codic.harness as Hh\n"
                "Hh.get = lambda f: Stub()\n"
                "f = Codic(Path(sys.argv[2]) / '.codic')\n"
                "a = argparse.Namespace(id=sys.argv[3], delta='close-out', budget='default',\n"
                "                       send=sys.argv[4], fresh=False, no_watch=True,\n"
                "                       force=" + repr(bool(force)) + ")\n"
                "raise SystemExit(cli.cmd_dispatch(f, a))",
                libdir, str(repo), tid, slot], capture_output=True, text=True)

        tp32 = next((st / "queue" / "ready").glob("32-*.md"))
        before = tp32.read_bytes()
        r = stub_dispatch("32", "appr1")
        expect_contains(r.stdout, "render_skipped: verdict pinned at",
                        "dispatch to a verdict-pinned ticket skips the model stamp")
        if tp32.read_bytes() == before:
            print("  ✓ verdict-pinned ticket bytes are untouched by dispatch")
        else:
            FAILURES.append("dispatch rewrote a verdict-pinned ticket (#29)")
            print("  ✗ verdict-pinned ticket bytes are untouched by dispatch")
        r = codic(repo, "dispatch", "33", "--delta", "x", "--send", "rev9", expect=1)
        expect_contains(r.stdout + r.stderr, "boot already reported ticket 32",
                        "dispatch refuses a slot whose boot already reported")
        r = stub_dispatch("33", "rev9", force=True)
        if "boot already reported" not in r.stdout + r.stderr:
            print("  ✓ --force overrides the boot-reported refusal")
        else:
            FAILURES.append(f"--force did not override the boot check ({r.stderr[-200:]})")
            print("  ✗ --force overrides the boot-reported refusal")
        for p in list((st / "queue" / "ready").glob("3[23]-*.md")) + \
                 list((st / "dispatch").glob("3[23]-*.md")) + \
                 list((st / "claims").glob("3[23].claim")):
            p.unlink()
        shutil.rmtree(st / "evidence" / "32")
        shutil.rmtree(st / "evidence" / "33", ignore_errors=True)
        roster = json.loads((st / "roster.json").read_text())
        del roster["rev9"], roster["appr1"]
        (st / "roster.json").write_text(json.dumps(roster, indent=1))
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the dispatch pin fixtures")

        print("[24] role count is a hard cap (#34, I17)")
        cfg = repo / ".codic" / "codic.toml"
        cfg.write_text(cfg.read_text().replace("count = 3", "count = 2", 1))
        roster = json.loads((st / "roster.json").read_text())
        for nm in ("impl1", "impl2"):
            roster[nm] = {"role": "implementer", "agent": "echo", "model": "",
                          "mode": "pane", "target": "z", "kind": "",
                          "started": "2026-01-05T00:00:00Z"}
        (st / "roster.json").write_text(json.dumps(roster, indent=1))
        r = codic(repo, "launch", "implementer", expect=1)
        expect_contains(r.stdout + r.stderr, "at its cap of 2 slot(s): impl1, impl2",
                        "launch refuses past the configured count")
        r = codic(repo, "launch", "implementer", "--force", expect=1)
        expect_contains(r.stdout + r.stderr, "cannot launch agents",
                        "--force passes the cap (the backend wall is next)")
        codic(repo, "ticket", "new", "34", "--role", "implementer", "--title", "cap",
              "--question", "Q34?", "--accept", "true")
        r = subprocess.run([sys.executable, "-c",
            "import sys, argparse; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli\n"
            "class Stub:\n"
            "    name = 'stub'; interactive = True\n"
            "    def list_agents(self): return {}\n"
            "    def prompt(self, name, text, wait, timeout_ms): return ''\n"
            "    def stop(self, name, entry): pass\n"
            "import codic.harness as Hh\n"
            "Hh.get = lambda f: Stub()\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "a = argparse.Namespace(id='34', delta='x', budget='default',\n"
            "                       send='impl9', fresh=True, no_watch=True, force=False)\n"
            "raise SystemExit(cli.cmd_dispatch(f, a))",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout + r.stderr, "at its cap of 2",
                        "fresh dispatch cannot mint a slot past the cap")
        roster["impl3"] = dict(roster["impl1"], started="2026-01-05T01:00:00Z")
        (st / "roster.json").write_text(json.dumps(roster, indent=1))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "[I17]", "an over-cap roster fails check")
        del roster["impl3"]
        (st / "roster.json").write_text(json.dumps(roster, indent=1))
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "a roster at cap is green")
        for nm in ("impl1", "impl2"):
            del roster[nm]
        (st / "roster.json").write_text(json.dumps(roster, indent=1))
        for p in list((st / "queue" / "ready").glob("34-*.md")) + \
                 list((st / "dispatch").glob("34-*.md")) + \
                 list((st / "claims").glob("34.claim")):
            p.unlink()
        shutil.rmtree(st / "evidence" / "34", ignore_errors=True)
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green with the cap enforced")

        print("[25] bounded reject loops (#36, I19)")
        codic(repo, "ticket", "new", "38", "--role", "implementer", "--title", "loop",
              "--question", "Q38?", "--accept", "true")
        head38 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo),
                                capture_output=True, text=True).stdout.strip()
        codic(repo, "verdict", "38", "reject", "--commit", head38, "--note", "r1")
        r = codic(repo, "check")
        if "[I19]" in r.stdout:
            FAILURES.append("first reject must not raise I19")
            print("  ✗ first reject stays quiet")
        else:
            print("  ✓ first reject stays quiet")
        codic(repo, "verdict", "38", "reject", "--commit", head38, "--note", "r2")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "[I19]", "re-reject with byte-identical acceptance fails")
        t38 = next((st / "queue" / "ready").glob("38-*.md"))
        t38.write_text(t38.read_text().replace("acceptance:\n  - true",
                                               "acceptance:\n  - true\n  - restated gate passes"))
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "a changed contract lifts the failure")
        expect_contains(r.stdout, "[I19]", "the second round still warns while it spins")
        codic(repo, "verdict", "38", "accept", "--commit", head38)
        if "attempts: 0" in t38.read_text():
            print("  ✓ accept resets the round counter")
        else:
            FAILURES.append("accept did not reset attempts")
            print("  ✗ accept resets the round counter")
        r = codic(repo, "check")
        if "[I19]" in r.stdout:
            FAILURES.append("I19 fired after accept reset")
            print("  ✗ reset clears the loop warning")
        else:
            print("  ✓ reset clears the loop warning")
        for p in (st / "queue" / "ready").glob("38-*.md"):
            p.unlink()
        shutil.rmtree(st / "evidence" / "38", ignore_errors=True)
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the loop fixtures")

        print("[26] verdict evidence ladder (#42)")
        codic(repo, "ticket", "new", "39", "--role", "implementer", "--title", "stamp",
              "--question", "Q39?", "--accept", "true")
        head39 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo),
                                capture_output=True, text=True).stdout.strip()
        codic(repo, "verdict", "39", "accept", "--commit", head39, "--evidence", "said")
        codic(repo, "ticket", "move", "39", "done")
        r = codic(repo, "check")
        expect_contains(r.stdout, "did not walk the diff", "an accept graded said warns")
        codic(repo, "verdict", "39", "accept", "--commit", head39, "--evidence", "ran")
        r = codic(repo, "check")
        if "did not walk the diff" in r.stdout:
            FAILURES.append("a later ran verdict is still haunted by the old said stamp")
            print("  ✗ the latest accept grades the ticket")
        else:
            print("  ✓ the latest accept grades the ticket")
        for p in (st / "queue" / "done").glob("39-*.md"):
            p.unlink()
        shutil.rmtree(st / "evidence" / "39", ignore_errors=True)
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the ladder fixtures")

        print("[27] codic trail (#43)")
        codic(repo, "ticket", "new", "40", "--role", "implementer", "--title", "trail",
              "--question", "Q40?", "--accept", "true")
        r = codic(repo, "trail", "40", "use sqlite for the ledger")
        expect_contains(r.stdout, "row 1", "trail appends row 1")
        codic(repo, "trail", "40", "use jsonl for the ledger", "--replaces", "1")
        r = codic(repo, "trail", "40")
        expect_contains(r.stdout, "1 live of 2", "supersede keeps history, prints the live chain")
        expect_contains(r.stdout, "jsonl", "the live row is the replacement")
        if "sqlite" in r.stdout:
            FAILURES.append("a superseded row leaked into the live chain print")
            print("  ✗ superseded rows stay out of the print")
        else:
            print("  ✓ superseded rows stay out of the print")
        r = codic(repo, "trail", "40", "bad supersede", "--replaces", "9", expect=1)
        expect_contains(r.stderr, "the trail has 2 row", "--replaces validates the row number")
        trail_file = st / "evidence" / "40" / "trail.tsv"
        if trail_file.exists() and len(trail_file.read_text().splitlines()) == 2:
            print("  ✓ the rejected append wrote nothing")
        else:
            FAILURES.append("--replaces failure still wrote a row")
            print("  ✗ the rejected append wrote nothing")
        for p in (st / "queue" / "ready").glob("40-*.md"):
            p.unlink()
        shutil.rmtree(st / "evidence" / "40", ignore_errors=True)
        codic(repo, "board")

        print("[28] falsifiable gate pins (#38)")
        (repo / "app.py").write_text("def f():\n    return 1\n")
        subprocess.run(["git", "-C", str(repo), "add", "app.py"], capture_output=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "app"], capture_output=True)
        gate2 = repo / "gate_bug.sh"
        gate2.write_text("#!/bin/sh\ngrep -q BUG app.py && exit 1\nexit 0\n")
        gate2.chmod(0o755)
        (repo / "defect_good.patch").write_text(
            "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def f():\n"
            "-    return 1\n+    return 1  # BUG\n")
        (repo / "defect_harmless.patch").write_text(
            "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,3 @@\n def f():\n     return 1\n"
            "+# harmless\n")
        (repo / "defect_broken.patch").write_text(
            "--- a/app.py\n+++ b/app.py\n@@ -1,1 +1,2 @@\n-def nonexistent():\n"
            "-def nonexistent2():\n+def nonexistent2():  # anchor gone\n")
        r = codic(repo, "gate", "pin", str(gate2))
        expect_contains(r.stdout, "unfalsified", "a pin without a demonstration says so")
        codic(repo, "board")
        expect_contains((st / "STATE.md").read_text(), "unfalsified",
                        "the census labels the unfalsified pin")
        r = codic(repo, "gate", "pin", str(gate2), "--against",
                  str(repo / "defect_harmless.patch"), expect=1)
        expect_contains(r.stderr, "ESCAPED", "a gate that misses the defect is refused")
        r = codic(repo, "gate", "pin", str(gate2), "--against",
                  str(repo / "defect_broken.patch"), expect=1)
        expect_contains(r.stderr, "NOT_INJECTED", "a broken anchor reports, not passes")
        r = codic(repo, "gate", "pin", str(gate2), "--against",
                  str(repo / "defect_good.patch"))
        expect_contains(r.stdout, "falsified", "the pin lands only after the gate went red")
        pins_txt = (st / "gates" / "pins.toml").read_text()
        expect_contains(pins_txt, "defect_sha256", "the pin records the defect demonstration")
        codic(repo, "board")
        board_txt = (st / "STATE.md").read_text()
        gb_line = [l for l in board_txt.splitlines() if l.startswith("- gate_bug")]
        if gb_line and "unfalsified" in gb_line[0]:
            FAILURES.append(f"a falsified pin still labeled unfalsified: {gb_line[0]}")
            print("  ✗ the falsified pin loses the label")
        else:
            print("  ✓ the falsified pin loses the label")

        print("[29] decision queue: ask/answer (#35)")
        codic(repo, "ticket", "new", "41", "--role", "implementer", "--title", "decide",
              "--question", "Q41?", "--accept", "true")
        r = codic(repo, "ask", "41", "retry policy: exponential or fixed?",
                  "--option", "exponential", "--option", "fixed",
                  "--recommend", "exponential")
        expect_contains(r.stdout, "ask ", "the ask lands in the queue")
        codic(repo, "board")
        expect_contains((st / "queue" / "BOARD.md").read_text(), "decisions pending",
                        "the board carries the open ask")
        expect_contains((st / "queue" / "BOARD.md").read_text(), "exponential or fixed",
                        "the question renders")
        r = codic(repo, "ask", "999", "ghost question", expect=1)
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "an open ask does not fail check")
        ask_files = sorted((st / "asks").glob("*-41.md"))
        expect_contains(str(len(ask_files)), "1", "one ask file on disk")
        r = codic(repo, "answer", ask_files[0].stem, "use fixed backoff")
        expect_contains(r.stdout, "overrode recommendation", "the override is recorded")
        led = (st / "NOTES.md").read_text()
        expect_contains(led, "answer to", "the ledger cites the answer")
        r = codic(repo, "answer", ask_files[0].stem, "changed my mind", expect=1)
        expect_contains(r.stderr, "already answered", "a changed mind is a new ask")
        codic(repo, "board")
        board_txt = (st / "queue" / "BOARD.md").read_text()
        if "exponential or fixed" in board_txt:
            FAILURES.append("an answered ask still renders as pending")
            print("  ✗ answered asks leave the pending list")
        else:
            print("  ✓ answered asks leave the pending list")
        for i, dec in ((2, "exponential"), (3, "fixed")):
            r = codic(repo, "ask", "41", f"retry policy: round {i}?", "--option",
                      "exponential", "--option", "fixed", "--recommend", "exponential",
                      "--topic", "retry")
            stem = r.stdout.split()[1].rstrip(";,").removesuffix(".md")
            codic(repo, "answer", stem, dec)
        r = codic(repo, "asks", "--since", "2026")
        expect_contains(r.stdout, "retry: 3 ask(s), 3 answered, 2 overridden",
                        "asks counts recurrence and overrides per topic")
        expect_contains(r.stdout, "Law candidate", "a recurring class is flagged")
        ghost = st / "asks" / "20990101T000000Z-999.md"
        ghost.write_text("status: open\nticket: 999\nasked-by: orchestrator\n"
                         "topic: ghost\nasked: 20990101T000000Z\n\nghost?\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "I20", "an ask on a nonexistent ticket fails check")
        ghost.unlink()
        for p in (st / "queue" / "ready").glob("41-*.md"):
            p.unlink()
        shutil.rmtree(st / "asks", ignore_errors=True)
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the ask fixtures")

        print("[30] gate-red triage (#40)")
        # triage adjudicates the head of the queue: park earlier fixtures'
        # leftovers so ticket 42 is unambiguously the head
        for p in (st / "queue" / "reviewed").glob("*.md"):
            p.unlink()
        (repo / "src" / "main.py").write_text("print('BAD')\n")
        g3 = repo / "gate_src.sh"
        g3.write_text("#!/bin/sh\ngrep -q BAD src/main.py && exit 1\nexit 0\n")
        g3.chmod(0o755)
        codic(repo, "gate", "pin", str(g3), "--scope", "src/**")
        codic(repo, "ticket", "new", "42", "--role", "implementer", "--title", "triage",
              "--question", "Q42?", "--accept", "true", "--worktree", "wt-x",
              "--file", "src/main.py")
        codic(repo, "ticket", "move", "42", "reviewed")
        r = codic(repo, "gate", "triage", "gate_src", expect=1)
        expect_contains(r.stdout, "bounce(scope)", "an in-scope red bounces the ticket")
        if list((st / "queue" / "review").glob("42-*.md")):
            print("  ✓ the bounced ticket sits in review")
        else:
            FAILURES.append("bounce(scope) did not move ticket 42 to review")
            print("  ✗ the bounced ticket sits in review")
        expect_contains((st / "NOTES.md").read_text(), "bounce(scope) ticket 42",
                        "the ledger kind is greppable")
        codic(repo, "ticket", "move", "42", "reviewed")
        g4 = repo / "gate_doc.sh"
        g4.write_text("#!/bin/sh\ngrep -q BAD src/main.py && exit 1\nexit 0\n")
        g4.chmod(0o755)
        codic(repo, "gate", "pin", str(g4), "--scope", "docs/**")
        r = codic(repo, "gate", "triage", "gate_doc", expect=1)
        expect_contains(r.stdout, "escalated", "an out-of-scope red twice reaches the human")
        expect_contains(r.stdout, "ask ", "the escalation is an ask")
        if not list((st / "queue" / "review").glob("42-*.md")):
            print("  ✓ an out-of-scope red does not bounce the ticket")
        else:
            FAILURES.append("out-of-scope triage bounced the ticket anyway")
            print("  ✗ an out-of-scope red does not bounce the ticket")
        expect_contains((st / "NOTES.md").read_text(), "bounce(flaky, rerun-1) still red",
                        "the flaky ledger kind is greppable")
        g5 = repo / "gate_flaky.sh"
        g5.write_text("#!/bin/sh\nn=$(cat .flaky 2>/dev/null || echo 0); n=$((n+1)); "
                      "echo $n > .flaky\n[ $n -ge 2 ] && exit 0\nexit 1\n")
        g5.chmod(0o755)
        codic(repo, "gate", "pin", str(g5), "--scope", "docs/**")
        r = codic(repo, "gate", "triage", "gate_flaky")
        expect_contains(r.stdout, "green on rerun", "one flaky red clears on rerun")
        expect_contains((st / "NOTES.md").read_text(), "bounce(flaky, rerun-1) cleared",
                        "the cleared kind is greppable")
        r = codic(repo, "gate", "triage", "gate_flaky")
        expect_contains(r.stdout, "green at head", "a green gate has nothing to triage")
        for d in ("reviewed", "review", "ready"):
            for p in (st / "queue" / d).glob("42-*.md"):
                p.unlink()
        shutil.rmtree(st / "asks", ignore_errors=True)
        (repo / ".flaky").unlink(missing_ok=True)
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the triage fixtures")

        print("[31] blocked-loop hop cap (#65)")
        codic(repo, "ticket", "new", "43", "--role", "implementer", "--title", "stuck",
              "--question", "Q43?", "--accept", "true", "--file", "src/util.py")
        r = codic(repo, "report", "43", "blocked", "resource held by another ticket",
                  "--as", "impl-9")
        expect_contains(r.stdout, "block round 1", "the first block counts the round")
        r = codic(repo, "report", "43", "blocked", "still held", "--as", "impl-9")
        expect_contains(r.stdout, "block round 2", "the second block sees the unchanged contract")
        expect_contains(r.stdout, "escalated as an ask", "the second identical block escalates")
        r = codic(repo, "dispatch", "43", expect=1)
        expect_contains(r.stderr, "blocked twice", "re-dispatch is refused at the wall")
        bl_ask = sorted((st / "asks").glob("*-43.md"))[-1]
        r = codic(repo, "answer", bl_ask.stem, "fix the environment and retry")
        expect_contains(r.stdout, "released from the blocked-loop gate",
                        "the human answer releases the gate")
        codic(repo, "dispatch", "43")
        codic(repo, "report", "43", "blocked", "held again", "--as", "impl-9")
        t43 = next((st / "queue" / "ready").glob("43-*.md"))
        t43.write_text(t43.read_text().replace("Q43?", "Q43 reworked: use CPU"))
        r = codic(repo, "report", "43", "blocked", "different wall now", "--as", "impl-9")
        expect_contains(r.stdout, "block round 1", "a changed contract restarts the count")
        codic(repo, "dispatch", "43")
        codic(repo, "report", "43", "done", "landed on CPU", "--as", "impl-9")
        expect_contains(t43.read_text(), "blocks: 0", "a done report clears the rounds")
        for p in (st / "queue" / "ready").glob("43-*.md"):
            p.unlink()
        for p in (st / "dispatch").glob("43-*.md"):
            p.unlink()
        shutil.rmtree(st / "asks", ignore_errors=True)
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the blocked-loop fixtures")

        print("[32] bounded orchestration epochs (#67)")
        r = codic(repo, "epoch", "status")
        expect_contains(r.stdout, "disabled", "epochs are off until a fleet enables them")
        toml = repo / ".codic" / "codic.toml"
        txt = toml.read_text()
        assert "[epoch]" in txt, "template ships the epoch section"
        toml.write_text(txt.replace("enabled = false", "enabled = true", 1)
                        .replace("max_wakes = 60", "max_wakes = 1", 1))
        r = codic(repo, "epoch", "status")
        expect_contains(r.stdout, "enabled, no managed slots", "status sees the empty roster")
        r = codic(repo, "epoch", "rotate", "orchestrator", expect=1)
        expect_contains(r.stderr, "cannot stop or launch", "rotation needs an interactive backend")
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli as C, state as S\n"
            "class Fake:\n"
            "    name = 'fake'; interactive = True\n"
            "    def __init__(self): self.calls = []\n"
            "    def prompt(self, n, t, wait, timeout_ms): self.calls.append(('prompt', n)); return ''\n"
            "    def stop(self, n, e): self.calls.append(('stop', n))\n"
            "    def start(self, name, cmd, mode, cwd, kind='', env=None):\n"
            "        self.calls.append(('start', name)); return {'target': 'fp', 'kind': ''}\n"
            "    def resolve(self, n): return True\n"
            "    def list_agents(self): return {}\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "fake = Fake()\n"
            "info, entry = C._start_slot(f, fake, 'orchestrator', 'orchestrator')\n"
            "assert 'epoch' in entry, 'epoch entry recorded at boot'\n"
            "sfx = C.deliver_wake(f, fake, 'orchestrator', 'wake one')\n"
            "assert sfx == '', f'fresh wake passes through: {sfx}'\n"
            "sfx = C.deliver_wake(f, fake, 'orchestrator', 'wake two')\n"
            "assert 'rotated' in sfx, f'expired wake rotates instead: {sfx}'\n"
            "kinds = [c[0] for c in fake.calls]\n"
            "assert 'stop' in kinds and 'start' in kinds, kinds\n"
            "assert kinds == ['start', 'prompt', 'stop', 'start', 'prompt'], kinds\n"
            "import glob\n"
            "h = glob.glob(str(Path(sys.argv[2]) / '.codic/state/epoch/orchestrator-*.md'))\n"
            "assert h, 'handoff checkpoint written'\n"
            "text = Path(h[0]).read_text()\n"
            "assert 'booted_rev' in text and 'board:' in text, text[:200]\n"
            "roster = S.roster_load(f)\n"
            "assert roster['orchestrator']['epoch']['wakes'] == 0, 'fresh epoch budget'\n"
            "print('epoch swap ok')",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "epoch swap ok", "expired wake swaps the session at the boundary")
        if r.returncode != 0:
            FAILURES.append(f"epoch python test: {r.stderr[-400:]}")
        r = codic(repo, "epoch", "status")
        expect_contains(r.stdout, "orchestrator (orchestrator)", "status sees the booted epoch")
        law = st / "STATE.md"
        drift = "- [L9] test law line for epoch drift (orchestrator, today)\n"
        law.write_text(law.read_text().replace("## Law\n", "## Law\n" + drift, 1))
        codic(repo, "board")
        r = codic(repo, "epoch", "status")
        expect_contains(r.stdout, "EXPIRED: law", "a Law change expires the epoch")
        codic(repo, "forget", "orchestrator")
        for p in (st / "epoch").glob("*.md"):
            p.unlink()
        for p in (st / "runs").glob("boot-*.md"):
            p.unlink()
        law.write_text(law.read_text().replace(drift, ""))
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the epoch fixtures")

        print("[33] boot receipts and stale-epoch fencing (#68)")
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli as C\n"
            "class Fake:\n"
            "    name = 'fake'; interactive = True\n"
            "    def prompt(self, n, t, wait, timeout_ms): return ''\n"
            "    def stop(self, n, e): pass\n"
            "    def start(self, name, cmd, mode, cwd, kind='', env=None):\n"
            "        return {'target': 'fp', 'kind': ''}\n"
            "    def resolve(self, n): return True\n"
            "    def list_agents(self): return {}\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "fake = Fake()\n"
            "C._start_slot(f, fake, 'orchestrator', 'orchestrator')\n"
            "C._start_slot(f, fake, 'orchestrator', 'orchestrator-b')\n"
            "receipts = sorted((Path(sys.argv[2]) / '.codic/state/runs')\n"
            "                  .glob('boot-orchestrator-*.md'))\n"
            "assert len(receipts) == 2, f'one receipt per boot: {receipts}'\n"
            "text = receipts[0].read_text()\n"
            "assert 'epoch: orchestrator@' in text and 'law: ' in text, text\n"
            "try:\n"
            "    C._fence(f, 'orchestrator', 'dispatch work')\n"
            "    raise AssertionError('superseded epoch must be fenced')\n"
            "except SystemExit as e:\n"
            "    assert 'superseded by orchestrator-b' in str(e), e\n"
            "C._fence(f, 'orchestrator-b', 'dispatch work')\n"
            "print('fence ok')",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "fence ok", "receipts land; superseded epoch is fenced")
        if r.returncode != 0:
            FAILURES.append(f"fence python test: {r.stderr[-400:]}")
        r = codic(repo, "merge", "next", "--as", "orchestrator-b")
        if r.returncode != 0:
            FAILURES.append(f"fresh epoch must merge: {r.stderr[-200:]}")
        law = st / "STATE.md"
        drift = "- [L9] fence law line (orchestrator, today)\n"
        law.write_text(law.read_text().replace("## Law\n", "## Law\n" + drift, 1))
        codic(repo, "board")
        r = codic(repo, "merge", "next", "--as", "orchestrator-b", expect=1)
        expect_contains(r.stderr, "epoch retired", "superseded Law fences a merge")
        r = codic(repo, "ticket", "move", "999", "done", "--as", "orchestrator-b", expect=1)
        expect_contains(r.stderr, "epoch retired", "superseded Law fences ticket moves")
        law.write_text(law.read_text().replace(drift, ""))
        codic(repo, "forget", "orchestrator")
        codic(repo, "forget", "orchestrator-b")
        for p in (st / "runs").glob("boot-orchestrator-*.md"):
            p.unlink()
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the fencing fixtures")

        print("[41] command-boundary freshness (#84)")
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli as C\n"
            "class Fake:\n"
            "    name = 'fake'; interactive = True\n"
            "    def prompt(self, n, t, wait, timeout_ms): return ''\n"
            "    def stop(self, n, e): pass\n"
            "    def start(self, name, cmd, mode, cwd, kind='', env=None):\n"
            "        return {'target': 'fp', 'kind': ''}\n"
            "    def resolve(self, n): return True\n"
            "    def list_agents(self): return {}\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "C._start_slot(f, Fake(), 'orchestrator', 'orchestrator')\n"
            "print('booted')",
            libdir, str(repo)], capture_output=True, text=True)
        if r.returncode != 0:
            FAILURES.append(f"freshness boot: {r.stderr[-300:]}")
        law = st / "STATE.md"
        drift = "- [L9] freshness law line (orchestrator, today)\n"
        law.write_text(law.read_text().replace("## Law\n", "## Law\n" + drift, 1))
        r = codic(repo, "board", "--as", "orchestrator")
        expect_contains(r.stderr, "EXPIRED (",
                        "a no-wake slot is caught on its own next command")
        expect_contains(r.stderr, "epoch rotate orchestrator", "the directive names the way back")
        r = codic(repo, "dispatch", "7", "--delta", "stale", "--as", "orchestrator", expect=1)
        expect_contains(r.stderr, "epoch retired", "the mutation is refused before it lands")
        law.write_text(law.read_text().replace(drift, ""))
        codic(repo, "forget", "orchestrator")
        for p in (st / "runs").glob("boot-orchestrator-*.md"):
            p.unlink()
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the freshness fixtures")

        print("[42] role authorization (#85)")
        cfg = repo / ".codic" / "codic.toml"
        cfg.write_text(cfg.read_text() + '\n[authz]\nreviewer = ["verdict", "ask"]\n')
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli as C\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "r = S = None\n"
            "from codic import state as ST\n"
            "roster = ST.roster_load(f)\n"
            "roster['rev42'] = {'role': 'reviewer', 'started': '2026-12-01T00:00:00Z'}\n"
            "roster['impl42'] = {'role': 'implementer', 'started': '2026-12-01T00:00:00Z'}\n"
            "ST.roster_save(f, roster)\n"
            "try:\n"
            "    C._authz(f, 'rev42', 'dispatch')\n"
            "    raise AssertionError('reviewer must lack dispatch')\n"
            "except SystemExit as e:\n"
            "    assert 'lacks authority' in str(e) and 'verdict' in str(e), e\n"
            "C._authz(f, 'rev42', 'verdict')\n"
            "C._authz(f, 'impl42', 'report')\n"
            "print('authz ok')",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "authz ok", "the table gates by role")
        if r.returncode != 0:
            FAILURES.append(f"authz python test: {r.stderr[-400:]}")
        r = codic(repo, "dispatch", "7", "--delta", "x", "--as", "rev42", expect=1)
        expect_contains(r.stderr, "lacks authority 'dispatch'",
                        "dispatch refusal names the missing authority")
        r = codic(repo, "ask", "7", "authz question?", "--as", "rev42")
        expect_contains(r.stdout, "ask", "granted authorities still work")
        cfg.write_text(cfg.read_text().replace(
            '[authz]\nreviewer = ["verdict", "ask"]\n',
            '[authz]\nreviewer = ["verdict", "nonsense"]\n'))
        r = codic(repo, "config", expect=1)
        expect_contains(r.stderr + r.stdout, "unknown authority",
                        "a bad authority name fails at config load")
        cfg.write_text(cfg.read_text().replace(
            '[authz]\nreviewer = ["verdict", "nonsense"]\n', ""))
        # #104: strict mode closes the omit-the---as hole for consequential
        # mutations; maintainer env var keeps maintainer operation working
        cfg.write_text(cfg.read_text() + '\n[authz]\nstrict = true\nreviewer = ["verdict", "ask"]\n')
        r = codic(repo, "ticket", "new", "851", "--role", "implementer", "--title", "strict",
                  "--question", "Q851?", "--accept", "true", expect=1)
        expect_contains(r.stderr, "names no slot", "strict refuses an unattributed mutation")
        env = dict(os.environ, CODIC_MAINTAINER="1")
        r = subprocess.run([sys.executable, str(repo / ".codic" / "bin" / "codic"),
                            "ticket", "new", "851", "--role", "implementer", "--title", "strict",
                            "--question", "Q851?", "--accept", "true"],
                           cwd=str(repo), capture_output=True, text=True, env=env)
        expect_contains(r.stdout, "created", "CODIC_MAINTAINER=1 keeps maintainer operation")
        r = codic(repo, "ticket", "move", "851", "review", "--as", "ghost9", expect=1)
        expect_contains(r.stderr, "not a roster-recognized identity",
                        "strict refuses an unknown slot")
        roster85 = repo / ".codic" / "state" / "roster.json"
        import json as _j85
        rr85 = _j85.loads(roster85.read_text()) if roster85.exists() else {}
        rr85["rogue9"] = {"role": "unlisted-role", "started": "2026-12-01T00:00:00Z"}
        roster85.write_text(_j85.dumps(rr85))
        r = codic(repo, "ticket", "move", "851", "review", "--as", "rogue9", expect=1)
        expect_contains(r.stderr, "absent from [authz]", "strict refuses an unlisted role")
        rr85.pop("rogue9", None)
        roster85.write_text(_j85.dumps(rr85))
        cfg.write_text(cfg.read_text().replace(
            '[authz]\nstrict = true\nreviewer = ["verdict", "ask"]\n', ""))
        codic(repo, "ticket", "move", "851", "review")  # default mode: passes again
        for p42 in (st / "queue" / "review").glob("851-*.md"):
            p42.unlink()
        codic(repo, "board")
        for p42 in (st / "asks").glob("*-7.md"):
            p42.unlink()
        roster42 = repo / ".codic" / "state" / "roster.json"
        if roster42.exists():
            import json as _j
            rr = _j.loads(roster42.read_text())
            rr.pop("rev42", None); rr.pop("impl42", None)
            roster42.write_text(_j.dumps(rr))
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the authz fixtures")

        print("[34] objectives on the board (#69)")
        r = codic(repo, "board")
        board_text = (st / "queue" / "BOARD.md").read_text()
        expect_contains(board_text, "## objectives", "board carries the objectives block")
        expect_contains(board_text, "none declared", "an empty block is rendered as empty")
        law = st / "STATE.md"
        obj = "- ship measured p99 latency under 120ms; now 340ms; next: profile the hot path\n"
        law.write_text(law.read_text().replace(
            "Codicil stores them and never invents metrics.\n",
            "Codicil stores them and never invents metrics.\n" + obj))
        codic(repo, "board")
        expect_contains((st / "queue" / "BOARD.md").read_text(), "p99 latency",
                        "project bullets render on the board")
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli as C\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "m = C._epoch_manifest(f, 'orchestrator', 'orchestrator')\n"
            "assert '## Objectives' in m and 'p99 latency' in m, m[:300]\n"
            "print('manifest ok')",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "manifest ok", "epoch boot carries the objectives")
        if r.returncode != 0:
            FAILURES.append(f"manifest python test: {r.stderr[-400:]}")
        law.write_text(law.read_text().replace(obj, ""))
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the objectives fixtures")

        print("[44] objective coverage (#87)")
        law = st / "STATE.md"
        obj44 = "- cut p99 latency under 120ms; now 340ms; next: profile the hot path\n"
        law.write_text(law.read_text().replace(
            "Codicil stores them and never invents metrics.\n",
            "Codicil stores them and never invents metrics.\n" + obj44))
        codic(repo, "ticket", "new", "870", "--role", "implementer", "--title", "latency probe",
              "--question", "Where does p99 latency go?", "--accept", "true")
        codic(repo, "board")
        cov = (st / "queue" / "BOARD.md").read_text()
        expect_contains(cov, "## objective coverage", "coverage renders per objective")
        expect_contains(cov, "ready 870", "the pointing ticket is named")
        expect_contains(cov, "coverage is not advancement", "the disclaimer rides the block")
        codic(repo, "ticket", "new", "871", "--role", "implementer", "--title", "docs pass",
              "--question", "Q871?", "--accept", "true")
        codic(repo, "board")
        cov = (st / "queue" / "BOARD.md").read_text()
        expect_contains(cov, "ready 870", "unrelated tickets do not join coverage")
        for tid44 in ("870", "871"):
            for p44 in (st / "queue" / "ready").glob(f"{tid44}-*.md"):
                p44.unlink()
        law.write_text(law.read_text().replace(obj44, ""))
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the coverage fixtures")

        print("[45] advancement evidence (#88)")
        cfg = repo / ".codic" / "codic.toml"
        cfg.write_text(cfg.read_text().replace("window_days = 14", "window_days = 1"))
        law = st / "STATE.md"
        obj45 = "- reach measured 60 tok/s; now 12 tok/s; next: fuse the hot loop\n"
        law.write_text(law.read_text().replace(
            "Codicil stores them and never invents metrics.\n",
            "Codicil stores them and never invents metrics.\n" + obj45))
        codic(repo, "ticket", "new", "880", "--role", "implementer", "--title", "hot loop fuse",
              "--question", "Q880?", "--accept", "true")
        codic(repo, "ticket", "move", "880", "review")
        r = codic(repo, "check")
        expect_contains(r.stdout, "I24", "an objective without evidence warns")
        pasks = [p for p in (st / "asks").glob("*-progress-1.md")]
        assert pasks, "absence raised one scoped ask"
        codic(repo, "check")
        assert len([p for p in (st / "asks").glob("*-progress-1.md")]) == 1, "ask dedupes"
        # a self-declared event without a verdict is not evidence
        (st / "progress").mkdir(exist_ok=True)
        (st / "progress" / "journal.jsonl").write_text(json.dumps(
            {"event": "deadbeef00000000", "objective": 1, "ticket": "880",
             "verdict": "verdict-fake.md", "commit": "abc",
             "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "not evidence", "a declaration without a verdict does not count")
        # the real verdict-backed event counts and resets the clock
        (st / "progress" / "journal.jsonl").unlink()
        r = codic(repo, "verdict", "880", "accept", "--commit", harness_sha,
                  "--model", "gpt-5.2", "--advance", "1")
        expect_contains(r.stdout, "advancement event", "the accept records the event")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "verdict-backed evidence clears the warning")
        # duplicate publication of the same evidence is a no-op
        vfile = sorted((st / "evidence" / "880").glob("verdict*.md"))[-1]
        eid = hashlib.sha256(f"880|{harness_sha}|1".encode()).hexdigest()[:16]
        (st / "progress" / "journal.jsonl").write_text(
            (st / "progress" / "journal.jsonl").read_text() + json.dumps(
                {"event": eid, "objective": 1, "ticket": "880",
                 "verdict": vfile.name, "commit": harness_sha,
                 "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "duplicate evidence does not manufacture progress")
        # stale evidence does not reset the clock
        j = json.loads((st / "progress" / "journal.jsonl").read_text().splitlines()[0])
        j["at"] = "2026-01-01T00:00:00Z"
        (st / "progress" / "journal.jsonl").write_text(
            json.dumps(j) + "\n" + json.dumps(
                {"event": eid, "objective": 1, "ticket": "880",
                 "verdict": vfile.name, "commit": harness_sha, "at": "2026-01-01T00:00:00Z"}) + "\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "I24", "stale evidence leaves the clock running")
        # #101: fractional ages are precise, not truncated days: 26h old is
        # stale under a 1d window (the .days bug called it fresh)
        fresh_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        (st / "progress" / "journal.jsonl").write_text(json.dumps(
            {"event": eid, "objective": 1, "ticket": "880", "verdict": vfile.name,
             "commit": harness_sha,
             "at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                 time.gmtime(time.time() - 26 * 3600))}) + "\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "I24", "26h evidence is stale under a 1d window")
        # inside the boundary: 22h old is fresh
        (st / "progress" / "journal.jsonl").write_text(json.dumps(
            {"event": eid, "objective": 1, "ticket": "880", "verdict": vfile.name,
             "commit": harness_sha,
             "at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                 time.gmtime(time.time() - 22 * 3600))}) + "\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "22h evidence is fresh under a 1d window")
        # malformed and future stamps are invalid evidence, never free freshness
        for bad_at, why in (("garbage", "malformed timestamp"),
                            (12345, "non-string timestamp"),
                            (time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                           time.gmtime(time.time() + 86400)), "future")):
            (st / "progress" / "journal.jsonl").write_text(json.dumps(
                {"event": eid, "objective": 1, "ticket": "880", "verdict": vfile.name,
                 "commit": harness_sha, "at": bad_at}) + "\n")
            r = codic(repo, "check")
            assert "Traceback" not in r.stderr, f"check crashed on {why} timestamp"
            expect_contains(r.stdout, "I24", f"{why} timestamp is not evidence")
        (st / "progress" / "journal.jsonl").write_text(json.dumps(
            {"event": eid, "objective": 1, "ticket": "880", "verdict": vfile.name,
             "commit": harness_sha, "at": fresh_at}) + "\n")
        for p45 in (st / "asks").glob("*-progress-1.md"):
            p45.unlink()
        (st / "progress" / "journal.jsonl").unlink()
        for p45 in (st / "queue" / "review").glob("880-*.md"):
            p45.unlink()
        import shutil as _sh
        _sh.rmtree(st / "evidence" / "880", ignore_errors=True)
        law.write_text(law.read_text().replace(obj45, ""))
        cfg.write_text(cfg.read_text().replace("window_days = 1", "window_days = 14"))
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the evidence fixtures")

        print("[47] advancement provenance (#102)")
        # [45] cleaned its objective away; [47] needs one to advance
        law.write_text(law.read_text().replace(
            "Codicil stores them and never invents metrics.\n",
            "Codicil stores them and never invents metrics.\n" + obj45))
        # invalid --advance must not leave consequential state behind
        codic(repo, "ticket", "new", "881", "--role", "implementer", "--title", "prov",
              "--question", "Q881?", "--accept", "true")
        codic(repo, "ticket", "move", "881", "review")
        ev881 = st / "evidence" / "881"
        r = codic(repo, "verdict", "881", "accept", "--commit", harness_sha,
                  "--model", "gpt-5.2", "--advance", "99", expect=1)
        expect_contains(r.stdout + r.stderr, "objectives are 1..", "out-of-range advance refused")
        assert not ev881.exists() or not list(ev881.glob("verdict*.md")), \
            "a refused verdict wrote a verdict file"
        t881 = sorted((st / "queue" / "review").glob("881-*.md"))[0]
        assert "reviews: 1" not in t881.read_text(), "a refused verdict bumped review counters"
        r = codic(repo, "verdict", "881", "reject", "--commit", harness_sha,
                  "--model", "gpt-5.2", "--advance", "1", expect=1)
        expect_contains(r.stdout + r.stderr, "belongs to an accept", "advance on reject refused")
        # re-accepting identical evidence is a no-op: the event id is the
        # evidence tuple, so mutable review counters cannot mint new ids
        codic(repo, "verdict", "881", "accept", "--commit", harness_sha,
              "--model", "gpt-5.2", "--advance", "1")
        r = codic(repo, "verdict", "881", "accept", "--commit", harness_sha,
                  "--model", "gpt-5.2", "--advance", "1")
        expect_contains(r.stdout, "already recorded", "identical re-accept replays as no-op")
        ev881 = [json.loads(ln) for ln in (st / "progress" / "journal.jsonl").read_text().splitlines()
                 if json.loads(ln)["ticket"] == "881"]
        assert len(ev881) == 1, f"identical evidence minted {len(ev881)} events"
        # a reject verdict cannot back an advancement event
        codic(repo, "ticket", "new", "882", "--role", "implementer", "--title", "rej",
              "--question", "Q882?", "--accept", "true")
        codic(repo, "ticket", "move", "882", "review")
        codic(repo, "verdict", "882", "reject", "--commit", harness_sha, "--model", "gpt-5.2",
              "--note", "nope")
        v882 = sorted((st / "evidence" / "882").glob("verdict*.md"))[-1]
        journal47 = st / "progress" / "journal.jsonl"
        saved47 = journal47.read_text()
        journal47.write_text(json.dumps(
            {"event": "ffff" * 4, "objective": 1, "ticket": "882", "verdict": v882.name,
             "commit": harness_sha,
             "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "non-accept verdict", "a reject cannot back advancement")
        journal47.write_text(saved47)
        for p47 in (st / "asks").glob("*-progress-1.md"):
            p47.unlink()
        for p47 in (st / "queue" / "review").glob("88*-*.md"):
            p47.unlink()
        for p47 in (st / "queue" / "ready").glob("88*-*.md"):
            p47.unlink()
        import shutil as _sh47
        _sh47.rmtree(st / "evidence" / "881", ignore_errors=True)
        _sh47.rmtree(st / "evidence" / "882", ignore_errors=True)
        (st / "progress" / "journal.jsonl").unlink(missing_ok=True)
        law.write_text(law.read_text().replace(obj45, ""))
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the provenance fixtures")

        print("[46] law enforcement audit (#89)")
        r = codic(repo, "law", "audit", expect=1)
        expect_contains(r.stdout, "no enforcement mapping", "an unmapped law line is reported")
        mp = st / "gates" / "laws.toml"
        mp.write_text('[L1]\nclass = "mechanical"\nrule = "I1"\n\n[L2]\nclass = "review"\nmechanism = "verdict ladder"\n')
        r = codic(repo, "law", "audit")
        expect_contains(r.stdout, "mapped", "mapped lines pass")
        expect_contains(r.stdout, "review=1", "classes are counted")
        mp.write_text(mp.read_text().replace('rule = "I1"', 'rule = "I99"'))
        r = codic(repo, "law", "audit", expect=1)
        expect_contains(r.stdout, "no longer exists in check", "a stale citation fails the audit")
        mp.write_text(mp.read_text().replace('rule = "I99"', 'rule = "I1"')
                      + '\n[L99]\nclass = "advisory"\n')
        r = codic(repo, "law", "audit", expect=1)
        expect_contains(r.stdout, "the Law line is gone", "an orphan mapping is reported")
        mp.unlink()
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the audit fixtures")

        print("[35] ready-work liveness (#70)")
        codic(repo, "ticket", "new", "701", "--role", "implementer", "--title", "sitting idle",
              "--question", "Q701?", "--resource", "rig-a")
        (st / "resources").mkdir(exist_ok=True)
        (st / "resources" / "rig-a.open").write_text("999\n")
        newest = max((p for p in (st / "dispatch").glob("*.md")),
                     key=lambda p: p.stat().st_mtime, default=None)
        old = 1600000000
        if newest:
            os.utime(newest, (old, old))
        codic(repo, "board")
        board_text = (st / "queue" / "BOARD.md").read_text()
        expect_contains(board_text, "## idle capacity", "stalled ready work is named")
        expect_contains(board_text, "resource rig-a held by 999", "the blocker is exact")
        (st / "resources" / "rig-a.open").unlink()
        codic(repo, "board")
        expect_contains((st / "queue" / "BOARD.md").read_text(), "no blocker named",
                        "without the resource the board says nothing hides behind")
        if newest:
            os.utime(newest, (time.time(), time.time()))
        codic(repo, "board")
        if "idle capacity" in (st / "queue" / "BOARD.md").read_text():
            FAILURES.append("recent dispatch must suppress the liveness block")
        codic(repo, "ticket", "move", "701", "done")
        (st / "evidence" / "701").mkdir(exist_ok=True)
        # #91: 701 declared a resource, so done requires the window evidence
        # directory - generalized I7 keys on the declaration, not the name
        (st / "evidence" / "701" / "window").mkdir(exist_ok=True)
        (st / "evidence" / "701" / "window" / "record.md").write_text(
            "rig-a held 2026-11-30T00:00:00Z -> 2026-11-30T01:00:00Z; holder 999\n")
        (st / "evidence" / "701" / "verdict.md").write_text(
            f"accept\n\ncommit: {harness_sha}\nmodel: gpt-5.2\n\nnone.\n")
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the liveness fixtures")

        print("[36] job records (#71)")
        (st / "runs" / "j900.wake").write_text(json.dumps(
            {"wake": "orchestrator", "cmd": "sleep 999", "label": "bench",
             "started": "2026-11-30T00:00:00Z", "ticket": "701",
             "deadline": int(time.time()) - 60}) + "\n")
        (st / "runs" / "j900.log").write_text("warmup\nstep 1/9\nstep 2/9\n")
        (st / "runs" / "j901.wake").write_text(json.dumps(
            {"wake": "orchestrator", "cmd": "true", "ticket": "701",
             "started": "2026-11-30T00:00:00Z"}) + "\n")
        (st / "runs" / "j901.result").write_text(json.dumps(
            {"exit": 0, "finished": "2026-11-30T00:00:05Z", "wake": "orchestrator"}) + "\n")
        r = codic(repo, "jobs")
        expect_contains(r.stdout, "j901 finished exit=0", "finished jobs are attributable")
        expect_contains(r.stdout, "ticket=701", "job records name their ticket")
        expect_contains(r.stdout, "j900 running", "running jobs list with age and wake")
        expect_contains(r.stdout, "OVERDUE", "a passed deadline is named")
        expect_contains(r.stdout, "wake FAILED", "backend none states the wake gap")
        expect_contains(r.stdout, "step 2/9", "the overdue wake carries the log tail")
        if (st / "runs" / "j900.deadline-woken").exists():
            FAILURES.append("failed wake must not mark the job as woken")
        r = codic(repo, "status")
        expect_contains(r.stdout, "j900: wakes orchestrator — bench (ticket 701)",
                        "status names the ticket a job serves")
        for suf in ("wake", "log", "result"):
            p = st / "runs" / f"j900.{suf}"
            p.unlink(missing_ok=True)
            (st / "runs" / f"j901.{suf}").unlink(missing_ok=True)
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the job fixtures")

        print("[43] job completion reconciliation (#86)")
        # durable completion survives a lost wake: result without delivered
        (st / "runs" / "j902.wake").write_text(json.dumps(
            {"wake": "orchestrator", "cmd": "ritual", "label": "device ritual",
             "started": "2026-12-01T00:00:00Z", "ticket": "701", "deadline": 0}) + "\n")
        (st / "runs" / "j902.result").write_text(json.dumps(
            {"exit": 3, "finished": "2026-12-01T00:09:00Z", "wake": "orchestrator"}) + "\n")
        r = codic(repo, "jobs")
        expect_contains(r.stdout, "j902 finished exit=3",
                        "completion is authoritative without delivery")
        expect_contains(r.stdout, "wake undelivered", "the missing notification is named")
        r = codic(repo, "status")
        expect_contains(r.stdout, "j902: exit=3", "status surfaces the unacknowledged job")
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli as C\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "m = C._epoch_manifest(f, 'orchestrator', 'orchestrator')\n"
            "assert 'j902' in m, m[-400:]\n"
            "print('manifest ok')",
            libdir, str(repo)], capture_output=True, text=True)
        expect_contains(r.stdout, "manifest ok", "a rotated successor boots seeing the completion")
        if r.returncode != 0:
            FAILURES.append(f"job manifest python test: {r.stderr[-300:]}")
        # the none backend cannot prompt: the wake fails, the result stands,
        # and no delivered marker is written - the job stays unacknowledged
        r = codic(repo, "_wakeup", "j902")
        expect_contains(r.stdout, "wake failed", "a lost wake leaves the result standing")
        if (st / "runs" / "j902.delivered").exists():
            FAILURES.append("failed delivery must not mark the wake delivered")
        # #106: delivery is not acknowledgment - a delivered-but-unread
        # result still surfaces at status and boot until it is acked
        (st / "runs" / "j902.delivered").write_text("2026-12-01T00:10:00Z\n")
        r = codic(repo, "jobs")
        expect_contains(r.stdout, "unacknowledged", "a delivered wake is not an ack")
        r = codic(repo, "jobs", "--ack", "j999", expect=1)
        expect_contains(r.stderr, "nothing to acknowledge", "ack refuses an unknown job")
        r = codic(repo, "jobs", "--ack", "j902")
        expect_contains(r.stdout, "acknowledged", "ack records the read")
        r = codic(repo, "jobs")
        assert "unacknowledged" not in r.stdout, "acked job stops surfacing"
        r = codic(repo, "status")
        assert "j902" not in r.stdout, "acked job leaves the status block"
        for suf in ("wake", "result", "delivered", "ack"):
            (st / "runs" / f"j902.{suf}").unlink(missing_ok=True)
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the reconciliation fixtures")

        print("[37] typed counters, idempotent reports, pin safety (#77, #78)")
        r = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from codic import ticket as T\n"
            "base = '---\\nid: 1\\ntitle: t\\nrole: implementer\\nquestion: Q?\\n%s\\n---\\n\\nbody\\n'\n"
            "for v, k in (('blocks: 0', 'blocks'), ('blocks: 3', 'blocks'),\n"
            "              ('attempts: 2', 'attempts'), ('reviews: 7', 'reviews')):\n"
            "    fm = T.parse_frontmatter(base % v, 't.md')\n"
            "    assert isinstance(fm[k], int), v\n"
            "for v in ('blocks: \"0\"', 'blocks: -1', 'blocks: 1.5', 'blocks: abc',\n"
            "          'blocks: false', 'blocks: [0]'):\n"
            "    try:\n"
            "        T.parse_frontmatter(base % v, 't.md')\n"
            "        raise AssertionError(f'{v} must fail the schema')\n"
            "    except T.TicketError:\n"
            "        pass\n"
            "fm = T.parse_frontmatter(base % '', 't.md')\n"
            "assert int(fm.get('blocks') or 0) == 0 and not fm.get('blocks')\n"
            "print('schema ok')",
            libdir], capture_output=True, text=True)
        expect_contains(r.stdout, "schema ok",
                        "counters are typed ints; quoted/negative/float/junk fail the schema")
        if r.returncode != 0:
            FAILURES.append(f"schema python test: {r.stderr[-400:]}")
        codic(repo, "ticket", "new", "770", "--role", "implementer", "--title", "pin safety",
              "--question", "Q770?", "--accept", "true")
        codic(repo, "report", "770", "blocked", "--as", "impl77", "wall one")
        codic(repo, "report", "770", "blocked", "--as", "impl77", "wall two")
        r = codic(repo, "report", "770", "blocked", "--as", "impl77", "wall two")
        expect_contains(r.stdout, "already reported", "identical re-report is a no-op")
        r = codic(repo, "report", "770", "blocked", "--as", "impl77", "different wall same contract")
        expect_contains(r.stdout, "already open", "the blocked-loop ask dedupes")
        codic(repo, "ticket", "move", "770", "review")
        codic(repo, "verdict", "770", "accept", "--commit", harness_sha,
              "--model", "gpt-5.2", "--as", "rev77")
        codic(repo, "ticket", "move", "770", "done")
        codic(repo, "board")
        r = codic(repo, "report", "770", "done", "--as", "impl77", "final: shipped")
        expect_contains(r.stdout, "verdict pins",
                        "a done report never rewrites verdict-bound bytes")
        p770 = next((st / "queue" / "done").glob("770-*.md")).read_text()
        expect_contains(p770, "blocks: 3", "the pinned ticket keeps its recorded bytes")
        r = codic(repo, "report", "770", "done", "--as", "impl77", "final: shipped")
        expect_contains(r.stdout, "already reported", "the done re-report is a no-op too")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "report cycles leave the pin valid")

        print("[38] window admission (#79)")
        codic(repo, "ticket", "new", "790", "--role", "implementer", "--title", "device work",
              "--question", "Q790?", "--accept", "true", "--resource", "rig-a")
        r = codic(repo, "window", "open", "rig-a", "--ticket", "790", "--as", "orchestrator",
                  expect=1)
        expect_contains(r.stderr, "doing/held", "queued work cannot hold a window")
        codic(repo, "ticket", "move", "790", "doing")
        r = codic(repo, "window", "open", "rig-b", "--ticket", "790", expect=1)
        expect_contains(r.stderr, "declares resource 'rig-a'",
                        "admission binds the ticket's declared device")
        r = codic(repo, "window", "open", "rig-a", "--ticket", "790", "--as", "orchestrator")
        expect_contains(r.stdout, "admitted ticket 790", "admission binds contract and revisions")
        marker = json.loads((st / "resources" / "rig-a.open").read_text())
        if not (marker.get("ticket") == "790" and len(marker.get("contract-sha", "")) == 64
                and marker.get("law")):
            FAILURES.append(f"marker binding incomplete: {marker}")
        r = codic(repo, "window", "open", "rig-a", "--ticket", "790", expect=1)
        expect_contains(r.stderr, "already exists", "double admission to a held device fails")
        p790 = next((st / "queue" / "doing").glob("790-*.md"))
        p790.write_text(p790.read_text().replace("Q790?", "Q790 changed mid-window?"))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "I21", "contract drift inside a window fails check")
        expect_contains(r.stdout, "nobody admitted", "the failure names the incident")
        codic(repo, "window", "close", "rig-a")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "closing the window clears the drift failure")
        (st / "resources" / "rig-a.open").write_text("999\n")
        r = codic(repo, "check")
        expect_contains(r.stdout, "unbound marker", "legacy markers warn, not fail")
        (st / "resources" / "rig-a.open").unlink()
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the window fixtures")

        print("[40] lineage burn budgets (#83)")
        cfg = repo / ".codic" / "codic.toml"
        cfg.write_text(cfg.read_text().replace("package = 12", "package = 3", 1))
        codic(repo, "ticket", "new", "830", "--role", "implementer", "--title", "root",
              "--question", "Q830?", "--accept", "true")
        codic(repo, "ticket", "new", "831", "--role", "implementer", "--title", "child",
              "--question", "Q831?", "--accept", "true", "--parent", "830")
        codic(repo, "ticket", "new", "832", "--role", "implementer", "--title", "sibling",
              "--question", "Q832?", "--accept", "true", "--parent", "830")
        codic(repo, "ticket", "new", "833", "--role", "implementer", "--title", "unrelated",
              "--question", "Q833?", "--accept", "true", "--blocked-by", "830")
        codic(repo, "dispatch", "830", "--delta", "d1")
        log40 = (st / "evidence" / "830" / "dispatches.log").read_text()
        expect_contains(log40, "burn=1", "the dispatch record carries the burn")
        codic(repo, "dispatch", "831", "--delta", "d2")
        r = codic(repo, "dispatch", "832", "--delta", "d3")
        r = codic(repo, "dispatch", "831", "--delta", "d4", expect=1)
        expect_contains(r.stderr, "package 830 has spent 3 dispatches",
                        "successor dispatch on a spent package is refused")
        r = codic(repo, "dispatch", "832", "--delta", "d5", expect=1)
        expect_contains(r.stderr, "package 830", "siblings share the budget")
        r = codic(repo, "ticket", "new", "834", "--role", "implementer", "--title", "successor",
                  "--question", "Q834?", "--accept", "true", "--parent", "830")
        r = codic(repo, "dispatch", "834", "--delta", "new contract", expect=1)
        expect_contains(r.stderr, "package 830", "a successor starts in the lineage's debt")
        r = codic(repo, "dispatch", "833", "--delta", "d6")
        expect_contains(r.stdout, "833-", "blocked-by does not inherit the freeze")
        asks40 = [p for p in (st / "asks").glob("*-830.md")
                  if "topic: burn-budget" in p.read_text()]
        assert asks40, "the freeze raised a burn-budget ask at the root"
        codic(repo, "dispatch", "832", "--delta", "d7", expect=1)
        asks40b = [p for p in (st / "asks").glob("*-830.md")
                   if "topic: burn-budget" in p.read_text()]
        assert len(asks40b) == len(asks40), "the freeze ask dedupes"
        r = codic(repo, "answer", asks40[0].stem, "grant one more budget")
        expect_contains(r.stdout, "granted 3 more", "the answer grants, history stays")
        r = codic(repo, "dispatch", "832", "--delta", "d8")
        expect_contains(r.stdout, "832-", "the grant releases the freeze")
        p834 = next((st / "queue" / "ready").glob("834-*.md"))
        p834.write_text(p834.read_text().replace("parent: 830", "parent: 835"))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "I23", "a dangling parent fails check")
        p834.write_text(p834.read_text().replace("parent: 835", "parent: 834"))
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "parent cycle", "a self-parent fails check")
        p834.unlink()
        for tid40 in ("830", "831", "832", "833"):
            for d40 in ("ready", "doing", "done"):
                for p40 in (st / "queue" / d40).glob(f"{tid40}-*.md"):
                    p40.unlink()
        shutil.rmtree(st / "burn", ignore_errors=True)
        for p40 in (st / "asks").glob("*-830.md"):
            p40.unlink()
        for p40 in (st / "dispatch").glob("83[0-4]-*.md"):
            p40.unlink()
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the burn fixtures")

        print("[48] package lineage membership hotfix (#116)")
        cfg = repo / ".codic" / "codic.toml"
        cfg.write_text(cfg.read_text().replace("package = 12", "package = 3", 1))
        for tid48, parent48, blocked48 in (
                ("860", "", ""), ("861", "860", ""), ("862", "860", ""),
                ("863", "862", ""), ("870", "", "860"), ("871", "870", ""),
                ("880", "", ""), ("872", "", ""), ("873", "", ""),
                ("874", "", ""), ("875", "", ""), ("876", "", ""),
                ("890", "", ""), ("891", "890", ""), ("892", "890", ""),
                ("893", "890", ""), ("894", "890", ""), ("900", "", "890")):
            args = ["ticket", "new", tid48, "--role", "implementer",
                    "--title", f"lin{tid48}", "--question", f"Q{tid48}?",
                    "--accept", "true"]
            if parent48:
                args += ["--parent", parent48]
            if blocked48:
                args += ["--blocked-by", blocked48]
            codic(repo, *args)

        def _ticket48(tid48):
            return next((st / "queue" / "ready").glob(f"{tid48}-*.md"))

        def _burn_state48(tid48):
            p48 = _ticket48(tid48)
            log48 = st / "evidence" / tid48 / "dispatches.log"
            return p48.read_bytes(), log48.read_bytes() if log48.exists() else None

        def _unchanged48(tid48, before48, why48):
            after48 = _burn_state48(tid48)
            assert after48[0] == before48[0], f"{why48} changed ticket {tid48} frontmatter"
            assert after48[1] == before48[1], f"{why48} changed ticket {tid48} dispatch log"

        def _log48(tid48, n48):
            d48 = st / "evidence" / tid48
            d48.mkdir(parents=True, exist_ok=True)
            (d48 / "dispatches.log").write_text("".join(
                f"2026-12-01T0{n48}:0{tid48[-1]}:00Z file sha256=beef{n48}{tid48}{i}\n"
                for i in range(n48)))

        for tid48, count48 in (("860", 2), ("861", 1), ("862", 1), ("863", 1),
                               ("870", 1), ("871", 1), ("880", 1)):
            _log48(tid48, count48)

        # The root, its child, sibling, and grandchild all see the same five
        # package charges, but unrelated roots do not.
        for tid48 in ("860", "861", "862", "863"):
            before48 = _burn_state48(tid48)
            r = codic(repo, "dispatch", tid48, "--delta", "spent package", expect=1)
            expect_contains(r.stderr, "package 860 has spent 5 dispatches (budget 3)",
                            f"ticket {tid48} is refused on its root's rollup")
            _unchanged48(tid48, before48, f"exhaustion refusal for {tid48}")

        # A dependency is not package ancestry. Root 870 already has two
        # charges of its own and can spend its last budget unit despite 860.
        r = codic(repo, "dispatch", "871", "--delta", "dependency is separate")
        expect_contains(r.stdout, "recorded in evidence/871/dispatches.log",
                        "blocked-by does not inherit the dependency's package spend")
        r = codic(repo, "dispatch", "880", "--delta", "unrelated root")
        expect_contains(r.stdout, "recorded in evidence/880/dispatches.log",
                        "an unrelated root runs while package 860 is exhausted")

        # A grant on 870 cannot release 860. A grant on the correct root can,
        # and dispatch preserves both grant files and the existing charge log.
        (st / "burn").mkdir(exist_ok=True)
        grant870 = st / "burn" / "870.grant"
        grant860 = st / "burn" / "860.grant"
        grant870.write_text("1\n")
        before48 = _burn_state48("861")
        r = codic(repo, "dispatch", "861", "--delta", "wrong root grant", expect=1)
        expect_contains(r.stderr, "package 860 has spent 5 dispatches (budget 3)",
                        "a grant on another root does not release this freeze")
        _unchanged48("861", before48, "wrong-root grant refusal")
        assert grant870.read_text() == "1\n", "dispatch changed the unrelated grant"
        grant860.write_text("3\n")
        old860logs = {
            tid48: (st / "evidence" / tid48 / "dispatches.log").read_bytes()
            for tid48 in ("860", "861", "862", "863")
        }
        r = codic(repo, "dispatch", "861", "--delta", "correct root grant")
        expect_contains(r.stdout, "recorded in evidence/861/dispatches.log",
                        "the root's own grant releases its package")
        assert grant860.read_text() == "3\n", "dispatch changed the correct grant"
        for tid48, oldlog48 in old860logs.items():
            log48 = st / "evidence" / tid48 / "dispatches.log"
            lines48 = log48.read_bytes()
            if tid48 == "861":
                assert lines48.startswith(oldlog48), "the grant rewrote prior dispatch history"
                assert len(lines48.splitlines()) == 2, "the accepted grant dispatch was not charged"
            else:
                assert lines48 == oldlog48, f"grant dispatch changed ticket {tid48}'s history"

        # Invalid ancestry refuses at dispatch admission without charging or
        # rewriting the already-recorded frontmatter or evidence.
        p861 = _ticket48("861")
        valid861 = p861.read_bytes()
        p861.write_bytes(valid861.replace(b"parent: 860", b"parent: 861"))
        before48 = _burn_state48("861")
        r = codic(repo, "dispatch", "861", "--delta", "cycle", expect=1)
        expect_contains(r.stderr, "parent chain contains a cycle",
                        "a parent cycle still refuses dispatch")
        _unchanged48("861", before48, "cycle refusal")
        p861.write_bytes(valid861)

        p863 = _ticket48("863")
        valid863 = p863.read_bytes()
        p863.write_bytes(valid863.replace(b"parent: 862", b"parent: 899"))
        before48 = _burn_state48("863")
        r = codic(repo, "dispatch", "863", "--delta", "missing parent", expect=1)
        expect_contains(r.stderr, "parent 899 does not exist",
                        "a missing parent still refuses dispatch")
        _unchanged48("863", before48, "missing-parent refusal")
        p863.write_bytes(valid863)

        # Independent unspent roots reach their intended refusal gates.
        claim_path48 = st / "claims" / "870.claim"
        assert not claim_path48.exists(), "claim fixture unexpectedly already exists"
        claim_path48.write_text(json.dumps(
            {"slot": "impl8", "epoch": 4, "at": "2026-12-01T00:00:00Z"}) + "\n")
        before48 = _burn_state48("872")
        r = codic(repo, "dispatch", "872", "--delta", "claim refusal", "--send", "impl8",
                  expect=1)
        expect_contains(r.stderr, "slot 'impl8' still holds ticket 870",
                        "claim refusal happens before delivery")
        _unchanged48("872", before48, "claim refusal")
        claim_path48.unlink()

        before48 = _burn_state48("873")
        r = codic(repo, "dispatch", "873", "--delta", "backend unavailable", "--send", "impl7",
                  expect=1)
        expect_contains(r.stderr, "backend 'none' cannot prompt agents",
                        "backend delivery failure is refused")
        _unchanged48("873", before48, "backend delivery failure")

        # A no-send artifact is a successful delivery and charges both records.
        before48 = _burn_state48("874")
        r = codic(repo, "dispatch", "874", "--delta", "file delivery")
        expect_contains(r.stdout, "recorded in evidence/874/dispatches.log",
                        "file dispatch records its charge")
        assert list((st / "dispatch").glob("874-*.md")), "successful file dispatch has no artifact"
        after48 = _burn_state48("874")
        expect_contains(after48[0].decode(), "\nburn: 1\n",
                        "successful file dispatch updates the display counter")
        assert before48[1] is None and len(after48[1].splitlines()) == 1, \
            "successful file dispatch did not add exactly one evidence charge"

        # The verdict pins the ticket bytes. A file dispatch still charges the
        # evidence log without rewriting that pinned record.
        codic(repo, "verdict", "876", "accept", "--commit", harness_sha,
              "--model", "gpt-5.2")
        p876 = _ticket48("876")
        pinned876 = p876.read_bytes()
        r = codic(repo, "dispatch", "876", "--delta", "pinned ticket")
        expect_contains(r.stdout, "recorded in evidence/876/dispatches.log",
                        "pinned file dispatch records its charge")
        assert p876.read_bytes() == pinned876, "dispatch rewrote verdict-pinned ticket bytes"
        assert len((st / "evidence" / "876" / "dispatches.log").read_text().splitlines()) == 1, \
            "pinned dispatch did not charge the evidence log"

        # Real cmd_dispatch delivers through a controlled backend, then the
        # watchdog target refuses to resolve. The delivered assignment remains
        # charged despite that later failure.
        delivered48 = tmp / "watchdog-delivered-875"
        before48 = _burn_state48("875")
        r48 = subprocess.run([sys.executable, "-c",
            "import sys, argparse; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from codic.config import Codic\n"
            "from codic import cli\n"
            "class Stub:\n"
            "    name = 'controlled'; interactive = True\n"
            "    def prompt(self, name, text, wait, timeout_ms):\n"
            "        Path(sys.argv[3]).write_text('delivered\\\\n')\n"
            "        return ''\n"
            "    def resolve(self, name): return False\n"
            "import codic.harness as H\n"
            "H.get = lambda f: Stub()\n"
            "f = Codic(Path(sys.argv[2]) / '.codic')\n"
            "a = argparse.Namespace(id='875', delta='delivered before watchdog fails',\n"
            "    budget='default', send='impl6', fresh=False, no_watch=False, force=False)\n"
            "raise SystemExit(cli.cmd_dispatch(f, a))",
            libdir, str(repo), str(delivered48)], capture_output=True, text=True)
        if r48.returncode == 1:
            print("  ✓ watchdog setup fails after delivered wake")
        else:
            FAILURES.append(f"watchdog failure exit {r48.returncode} != 1\n{r48.stderr[-800:]}")
            print("  ✗ watchdog setup fails after delivered wake")
        expect_contains(r48.stderr, "watchdog wake target",
                        "the failure follows successful delivery")
        if delivered48.exists():
            expect_contains(delivered48.read_text(), "delivered",
                            "the controlled backend delivered the wake")
        else:
            FAILURES.append("controlled backend did not record delivery")
            print("  ✗ the controlled backend delivered the wake")
        after48 = _burn_state48("875")
        expect_contains(after48[0].decode(), "\nburn: 1\n",
                        "delivered wake remains charged after watchdog failure")
        assert before48[1] is None and len(after48[1].splitlines()) == 1, \
            "delivered wake did not add exactly one evidence charge"

        # Four simultaneous assignments against a fresh three-charge package
        # must yield exactly three successes and three charge records.
        r48 = subprocess.run([sys.executable, "-c",
            "import subprocess, sys; from pathlib import Path\n"
            "root = Path(sys.argv[1])\n"
            "cmd = [sys.executable, str(root / '.codic' / 'bin' / 'codic')]\n"
            "procs = [subprocess.Popen(cmd + ['dispatch', t, '--delta', 'parallel'],\n"
            "    cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)\n"
            "    for t in ('891', '892', '893', '894')]\n"
            "results = []\n"
            "for p in procs:\n"
            "    out, err = p.communicate()\n"
            "    results.append((p.returncode, out, err))\n"
            "ok = sum(rc == 0 for rc, _, _ in results)\n"
            "refused = sum(rc == 1 and 'package 890 has spent 3 dispatches' in err\n"
            "              for rc, _, err in results)\n"
            "ev = root / '.codic' / 'state' / 'evidence'\n"
            "charged = sum(len((ev / t / 'dispatches.log').read_text().splitlines())\n"
            "              for t in ('891', '892', '893', '894')\n"
            "              if (ev / t / 'dispatches.log').exists())\n"
            "print(f'successes={ok} refused={refused} charges={charged}')\n"
            "if (ok, refused, charged) != (3, 1, 3): raise SystemExit(1)\n",
            str(repo)], capture_output=True, text=True)
        expect_contains(r48.stdout, "successes=3 refused=1 charges=3",
                        "concurrent dispatches spend exactly the package budget")
        if r48.returncode != 0:
            FAILURES.append(f"concurrent dispatch accounting failed: {r48.stderr[-800:]}")
        r = codic(repo, "dispatch", "900", "--delta", "after unrelated package freeze")
        expect_contains(r.stdout, "recorded in evidence/900/dispatches.log",
                        "a dependency of the exhausted concurrent package still runs")
        assert sum(len((st / "evidence" / tid48 / "dispatches.log").read_text().splitlines())
                   for tid48 in ("891", "892", "893", "894")
                   if (st / "evidence" / tid48 / "dispatches.log").exists()) == 3, \
            "unrelated dispatch changed the exhausted package's three charges"

        ids48 = ("860", "861", "862", "863", "870", "871", "880", "872", "873",
                 "874", "875", "876", "890", "891", "892", "893", "894", "900")
        for tid48 in ids48:
            for state48 in ("ready", "doing", "done"):
                for p48 in (st / "queue" / state48).glob(f"{tid48}-*.md"):
                    p48.unlink()
            for p48 in (st / "dispatch").glob(f"{tid48}-*.md"):
                p48.unlink()
            (st / "claims" / f"{tid48}.claim").unlink(missing_ok=True)
            shutil.rmtree(st / "evidence" / tid48, ignore_errors=True)
        for p48 in (st / "asks").glob("*-860.md"):
            p48.unlink()
        for p48 in (st / "asks").glob("*-890.md"):
            p48.unlink()
        shutil.rmtree(st / "burn", ignore_errors=True)
        cfg.write_text(cfg.read_text().replace("package = 3", "package = 12", 1))
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the lineage fixtures")

        print("[39] harness integrity (#82)")
        r = codic(repo, "harness", "audit")
        expect_contains(r.stdout, "governance dirs: clean", "audit clean at baseline")
        libf = repo / ".codic" / "lib" / "codic" / "board.py"
        orig = libf.read_text()
        libf.write_text(orig + "\n# tampered by the fleet\n")
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "I22", "tampered install tree fails check")
        expect_contains(r.stdout, "differs from pinned harness", "failure names the identity")
        r = codic(repo, "ticket", "new", "820", "--role", "implementer", "--title", "self-patch",
                  "--question", "Q820?", "--accept", "true", "--as", "orchestrator", expect=1)
        expect_contains(r.stderr, "does not edit", "new tickets refused while drifted")
        r = codic(repo, "window", "open", "rig-a", "--ticket", "790", "--as", "orchestrator",
                  expect=1)
        expect_contains(r.stderr, "cannot admit work", "admission refused while drifted")
        r = codic(repo, "report", "790", "blocked", "integrity incident; holding",
                  "--as", "impl9")
        expect_contains(r.stdout, "report", "finalization stays available mid-incident")
        r = codic(repo, "harness", "audit", expect=1)
        expect_contains(r.stdout, "drift: lib/codic/board.py", "audit names the drifted file")
        libf.write_text(orig)
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "restored tree is green")
        codic(repo, "ticket", "move", "790", "doing")
        r = codic(repo, "harness", "audit")
        expect_contains(r.stdout, "governance dirs: clean", "audit clean after restore")
        # #105: committing a change into the local clone clears tree-vs-HEAD
        # drift; the maintainer-approved anchor rev catches the moved HEAD
        anchor = st / "gates" / "harness.toml"
        head_full = subprocess.run(["git", "-C", str(repo / ".codic"), "rev-parse", "HEAD"],
                                   capture_output=True, text=True).stdout.strip()
        anchor.write_text(f'rev = "{head_full}"\n')
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "HEAD at the approved anchor is green")
        libf.write_text(orig + "\n# committed tamper\n")
        subprocess.run(["git", "-C", str(repo / ".codic"), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo / ".codic"), "-c", "user.name=t",
                        "-c", "user.email=t@l", "commit", "-qm", "fleet self-patch"],
                       check=True)
        r = codic(repo, "check", expect=1)
        expect_contains(r.stdout, "!= approved anchor",
                        "a committed self-patch is caught by the anchor")
        r = codic(repo, "ticket", "new", "821", "--role", "implementer", "--title", "anchored",
                  "--question", "Q821?", "--accept", "true", "--as", "orchestrator", expect=1)
        expect_contains(r.stderr, "cannot change tickets", "anchor drift refuses new authority")
        r = codic(repo, "report", "790", "blocked", "anchor incident; holding", "--as", "impl9")
        expect_contains(r.stdout, "report", "finalization stays available under anchor drift")
        subprocess.run(["git", "-C", str(repo / ".codic"), "reset", "-q", "--hard", head_full],
                       check=True)
        anchor.unlink()
        codic(repo, "board")
        r = codic(repo, "check")
        expect_contains(r.stdout, "0 fail", "fleet green after the anchor fixtures")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if FAILURES:
        print(f"\nSMOKE FAILED ({len(FAILURES)} problems):")
        for f in FAILURES:
            print("---\n" + f)
        return 1
    print("\nSMOKE PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
