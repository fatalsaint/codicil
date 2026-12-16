#!/usr/bin/env python3
"""Procedural amendments (#269).

Qualification is digest-bound (#179), so historically ANY amend - including a
pure procedural clarification (point the assignment at already-captured
evidence, add a submission-discipline clause) - invalidated a valid
qualification, queued a fresh architect scoping pass, and fenced the
in-flight worker. A procedural amendment now updates the contract text and
revision while leaving the active attempt and the qualification intact, and
it is refused outright unless the substantive core (acceptance, scope, role,
kind, gate definition, resource requirements, dependencies) is byte-identical.
Substantive amendments keep the invalidation and reconciliation semantics
unchanged.

Run: python3 tests/test_procedural_amend_269.py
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

from codic import planning  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
ARCH = {"role": "architect", "id": "arch"}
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
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-pa269-"))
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


def rig(tmp: Path):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    (f.repo / "SPEC.md").write_text("# Spec\nDo the thing.\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    return f, Controller(f)


def qualified(c, tid="T1", files=("a.py",)):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Original question", acceptance="true",
                 files=list(files), deps=[], actor=MAINT)
    c.ticket_qualify(f"q-{tid}", tid, by="arch", outcome="qualified",
                     actor=ARCH)


def claim(c, tid="T1"):
    out = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", session=f"w-{tid}",
                  actor={"role": "implementer", "id": "test"})
    return out.result["lease_epoch"]


def amend(c, tid, procedural, **kw):
    return c.amend_ticket(f"am-{tid}-{abs(hash(str(kw))) % 9973}-{procedural}",
                          tid, actor=MAINT, procedural=procedural, **kw)


def t_procedural_keeps_attempt_and_qualification(tmp):
    f, c = rig(tmp)
    qualified(c)
    ep = claim(c)
    before = c.state().tickets["T1"]
    out = amend(c, "T1", True,
                question="Original question (clarified: use the captured "
                         "run log already attached as evidence)")
    assert out.result["procedural"] is True
    assert out.result["verdict_invalidated"] is False
    t = c.state().tickets["T1"]
    assert t.status == "implementing", t.status
    assert t.lease_epoch == ep and t.leased_to == "w-T1", \
        "a clarification must not fence the in-flight worker"
    assert t.contract_rev == before.contract_rev + 1
    assert t.contract_digest != before.contract_digest, \
        "the contract text really changed"
    assert planning.qualification_block(t) == "", \
        "the qualification must survive a procedural amend"


def t_procedural_refused_on_substance(tmp):
    f, c = rig(tmp)
    qualified(c)
    c.add_ticket("add-Z", "Z", title="z", role="implementer", question="q",
                 acceptance="true", files=["z.py"], deps=[], actor=MAINT)
    ep = claim(c)
    refusals = [
        dict(acceptance="a stricter bar"),
        dict(files=["other.py"], replace_files=True),
        dict(deps=["Z"]),
        dict(resources=["gpu0"]),
        dict(kind="validation", workload="run.sh", workload_timeout=10,
             resources=["gpu0"]),
    ]
    for kw in refusals:
        try:
            amend(c, "T1", True, **kw)
            raise AssertionError(f"substantive {kw} must not pass --procedural")
        except Rejection as e:
            assert "procedural amendment refused" in str(e), f"{kw}: {e}"
    t = c.state().tickets["T1"]
    assert t.status == "implementing" and t.lease_epoch == ep, \
        "refused amends must leave the ticket untouched"


def t_substantive_still_invalidates(tmp):
    f, c = rig(tmp)
    qualified(c)
    ep = claim(c)
    amend(c, "T1", False, question="A genuinely different assignment")
    t = c.state().tickets["T1"]
    assert t.status == "proposed", "substantive amends keep fencing"
    assert t.lease_epoch == ep + 1, "the in-flight worker is fenced"
    assert "stale" in planning.qualification_block(t), \
        "substantive amends keep invalidating the qualification"


def t_procedural_rebinds_override(tmp):
    f, c = rig(tmp)
    c.add_ticket("add-T1", "T1", title="t", role="implementer",
                 question="q", acceptance="true", files=["a.py"], deps=[],
                 actor=MAINT)
    c.ticket_qualify("q-1", "T1", by="arch", outcome="contract_correction",
                     reason="needs redesign", actor=ARCH)
    c.qual_override("ov-1", "T1", by="m", reason="accepted risk", actor=MAINT)
    assert planning.qualification_block(c.state().tickets["T1"]) == ""
    amend(c, "T1", True, question="q (clarified wording)")
    assert planning.qualification_block(c.state().tickets["T1"]) == "", \
        "a maintainer override must survive a procedural amend"
    amend(c, "T1", False, question="substantive change")
    assert planning.qualification_block(c.state().tickets["T1"]) != "", \
        "and a substantive amend must still void it"


def t_verdict_survives_procedural(tmp):
    f, c = rig(tmp)
    qualified(c)
    ep = claim(c)
    (f.repo / "a.py").write_text("x\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "w")
    commit = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    c.submit("su-1", "T1", worker="w-T1", lease_epoch=ep, commit=commit,
             evidence="ev", actor={"role": "implementer", "id": "test"})
    c.verdict("vd-1", "T1", reviewer="r1", decision="accept", findings=[],
              review_of=commit, actor={"role": "reviewer", "id": "test"})
    t = c.state().tickets["T1"]
    assert t.status == "approval_ready" and t.review, "verdict recorded"
    amend(c, "T1", True, question="clarified: evidence path")
    t = c.state().tickets["T1"]
    assert t.status == "approval_ready", "procedural amends do not requeue"
    assert t.review.get("commit") == commit, \
        "commit-bound verdicts are untouched by procedural amends"
    amend(c, "T1", False, question="substantive change at review")
    t = c.state().tickets["T1"]
    assert t.status == "proposed" and not t.review, \
        "substantive amends still void the verdict"


def t_procedural_on_proposed(tmp):
    f, c = rig(tmp)
    qualified(c)
    out = amend(c, "T1", True, question="q (clarified)")
    assert out.result["procedural"] is True
    t = c.state().tickets["T1"]
    assert t.status == "proposed" and t.contract_rev == 2
    assert planning.qualification_block(t) == ""


def t_journal_key_omitted_when_false(tmp):
    # Journal compatibility (#242 precedent): the journal validator refuses
    # unknown payload fields, so an always-written `procedural: false` would
    # make EVERY amend written by this version unreadable by older readers.
    # The key appears only on genuine procedural amendments.
    f, c = rig(tmp)
    qualified(c)
    amend(c, "T1", False, question="substantive change")
    amend(c, "T1", True, question="substantive change (clarified)")
    amends = []
    for p in sorted(f.events_dir.glob("*.json")):
        for line in p.read_text().splitlines():
            ev = json.loads(line)
            if ev["type"] == "ticket.amend":
                amends.append(ev["payload"])
    assert len(amends) == 2, f"expected 2 amend events, got {len(amends)}"
    assert "procedural" not in amends[0], \
        "substantive amends must not write the key"
    assert amends[1].get("procedural") is True


def t_cli_procedural(tmp):
    f, c = rig(tmp)
    qualified(c)
    codic = [sys.executable, str(REPO / "bin" / "codic"), "--codic", str(f.root)]
    p = subprocess.run(codic + ["ticket", "amend", "T1", "--procedural",
                                "--question", "q (cli clarification)"],
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, f"{p.stdout} {p.stderr}"
    assert '"procedural": true' in p.stdout, p.stdout
    p = subprocess.run(codic + ["ticket", "amend", "T1", "--procedural",
                                "--accept", "different"],
                       capture_output=True, text=True, timeout=120)
    assert p.returncode != 0 and "procedural amendment refused" in \
        (p.stdout + p.stderr), f"substantive --procedural must fail: {p}"


if __name__ == "__main__":
    for fn in [t_procedural_keeps_attempt_and_qualification,
               t_procedural_refused_on_substance,
               t_substantive_still_invalidates,
               t_procedural_rebinds_override,
               t_verdict_survives_procedural,
               t_procedural_on_proposed,
               t_journal_key_omitted_when_false,
               t_cli_procedural]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
