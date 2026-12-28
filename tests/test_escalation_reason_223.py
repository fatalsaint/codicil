#!/usr/bin/env python3
"""#223: a review/approve reject must not hide the objection behind the
gate-verification preamble. The durable `escalation_reason` clipped each finding
to a 120-char prefix; because review findings open with a gate-pass preamble,
the clip landed inside it and the real BLOCKER vanished from the ticket's
durable record. The fix keeps the full findings (bounded by the escalation cap)
and references the verdict/approve event so the complete text is traceable.

Run: python3 tests/test_escalation_reason_223.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "a1"}

FAILURES: list[str] = []

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[providers.q]
available = true
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
[models.strong]
family = "s"
provider = "p"
cost = "free"
[models.revm]
family = "rf"
provider = "p"
cost = "free"
[models.frontier]
family = "f"
provider = "q"
cost = "free"
[roles.implementer]
models = ["strong", "frontier", "cheap"]
[roles.reviewer]
models = ["revm", "frontier"]
independent_of = ["implementer"]
[roles.approver]
models = ["frontier", "revm"]
independent_of = ["implementer", "reviewer"]
[roles.integrator]
models = ["frontier", "revm"]
[profile]
default = "standard"
max_escalations = 1
[profile.classes.standard]
implementation = ["cheap", "strong"]
review = ["revm"]
approval = ["frontier"]
escalate_to = "deep"
[profile.classes.deep]
implementation = ["strong", "frontier"]
review = ["frontier", "revm"]
approval = ["frontier", "revm"]
escalate_to = "deeper"
[profile.classes.deeper]
implementation = ["frontier"]
[profile.classes.flat]
implementation = ["cheap"]
"""

# A review finding opens with a gate-verification preamble that is deliberately
# longer than the old 120-char clip; the actual objection (the BLOCKER) sits
# after it. Pre-fix the clip kept only the preamble and the BLOCKER vanished.
PREAMBLE = ("Reject. Gates pass (verify re-run by reviewer: retained-valid, "
            "failures []; harness verified test/fmt/clippy/hip at this commit, "
            "no regressions detected in the affected suite)")
BLOCKER = "BLOCKER-CANCELLATION-REGRESSION"
FINDING = PREAMBLE + ", but " + BLOCKER + " in the shared default slot"


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-223-"))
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


def ctl(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    return f, fleet_install(Controller(f))


def add(c, tid):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=[f"src/{tid}.py"],
                 deps=[], actor=MAINT, profile="standard")


def to_review(c, tid):
    out = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", actor=IMPL)
    assert out.result["model"], out.result
    c.submit(f"su-{tid}-c1", tid, worker=f"w-{tid}",
             lease_epoch=out.result["lease_epoch"], commit="c1",
             evidence="e1", actor=IMPL)
    return out.result["model"]


# -- (a) the durable reason exposes the objection, not the preamble ----------

def t_review_reject_preserves_objection(tmp):
    f, c = ctl(tmp)
    add(c, "A")
    to_review(c, "A")
    # the preamble must be long enough that the old 120-char clip lands in it
    assert len(PREAMBLE) > 120, len(PREAMBLE)
    c.verdict("vd", "A", reviewer="r1", decision="reject",
              findings=[FINDING], review_of="c1", actor=REV, model_id="revm")
    t = c.state().get("A")
    # the durable reason must expose the objection, not just the preamble
    assert BLOCKER in t.escalation_reason, t.escalation_reason
    # the full findings remain retrievable from the ticket
    assert any(BLOCKER in str(x) for x in t.findings), t.findings
    # the escalation references the verdict event carrying the full findings
    rec = [e for e in Journal(f.events_dir).read()
           if e.type == "verdict.record"][-1]
    assert rec.payload["escalation"].get("source_op") == "vd", rec.payload
    assert rec.payload["findings"] == [FINDING], rec.payload


def t_approval_reject_preserves_objection(tmp):
    f, c = ctl(tmp)
    add(c, "C")
    to_review(c, "C")
    c.verdict("vd", "C", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV, model_id="revm")
    c.approve("ap", "C", approver="a1", decision="reject",
              findings=[FINDING], review_of="c1", actor=APP, model_id="frontier")
    t = c.state().get("C")
    assert BLOCKER in t.escalation_reason, t.escalation_reason
    rec = [e for e in Journal(f.events_dir).read()
           if e.type == "ticket.approve"][-1]
    assert rec.payload["escalation"].get("source_op") == "ap", rec.payload


# -- (b) regression guard: the pre-existing short-finding contract is intact --

def t_short_finding_still_escalates(tmp):
    f, c = ctl(tmp)
    add(c, "B")
    to_review(c, "B")
    c.verdict("vd", "B", reviewer="r1", decision="reject",
              findings=["race in claim loop"], review_of="c1",
              actor=REV, model_id="revm")
    t = c.state().get("B")
    assert t.escalations == 1, t.escalations
    assert "review-reject" in t.escalation_reason and "race" in t.escalation_reason


def main():
    tests = [
        ("review reject keeps the objection past the preamble",
         t_review_reject_preserves_objection),
        ("approval reject keeps the objection past the preamble",
         t_approval_reject_preserves_objection),
        ("short findings still escalate (contract intact)",
         t_short_finding_still_escalates),
    ]
    print("[escalation-reason-223]")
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