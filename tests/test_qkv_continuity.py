#!/usr/bin/env python3
"""Phase 4: realistic offline continuity fixture (stacked-QKV investigation).

Inspired by a real perf investigation, run entirely offline against a
temporary state with generic Core verbs: no Ninox terminology or
engineering semantics live in Core. The fixture demonstrates that a
reconstructed bundle distinguishes:

  measured observations        finding / accepted  (+ evidence, conditions)
  unverified causal hypothesis hypothesis / asserted
  candidate perf result        finding / asserted  (not yet accepted)
  outstanding correctness      question / open     (mandatory)
  applicable constraints       constraint          (mandatory, conditions)
  recommended next actions     decision / asserted (recommendation != accepted)

plus a superseded early hypothesis that stays out of the default bundle.

Run: python3 tests/test_qkv_continuity.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import context as ctx  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "maint"}
IMPL = {"role": "implementer", "id": "perf-agent"}


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-qkv-"))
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


def build(tmp: Path) -> tuple[Codic, Controller]:
    f = Codic(tmp / ".codic")
    f.ensure()
    c = Controller(f)
    c.add_ticket("a1", "P1", title="prefill throughput", role="implementer",
                 question="raise prefill throughput on the wide path",
                 acceptance=">=2x prefill t/s and reference outputs match",
                 files=["model/*.py"], deps=[], priority=0, actor=MAINT)

    def add(eid, kind, title, body, **kw):
        entry = {"id": eid, "kind": kind, "title": title, "body": body,
                 "scope": kw.pop("scope", "ticket:P1"), **kw}
        c.knowledge_add(f"add-{eid}", entry, actor=kw.pop("actor", IMPL))

    # measured observation: accepted, with evidence and conditions
    add("obs-1", "finding", "baseline prefill measured",
        "330 t/s at 32K context, chunk 1024, fp8 off. Measured twice, "
        "delta < 1%.",
        conditions={"arch": "gfx1151", "config": "fp8-off"},
        evidence=["sha256:baseline-run-1", "sha256:baseline-run-2"])
    c.knowledge_validate("v1", "obs-1", standing="accepted",
                         evidence="sha256:baseline-run-2", actor=MAINT)
    # candidate performance result: asserted, evidence attached, NOT accepted
    add("cand-1", "finding", "stacked attention projection candidate",
        "Fusing the four attention projections into one wide matmul: "
        "692 t/s at 32K (2.1x). Candidate: correctness qualification "
        "pending.",
        conditions={"arch": "gfx1151", "config": "fp8-off"},
        evidence=["sha256:bench-wide-4096"])
    # unverified causal hypothesis: asserted only
    add("hyp-1", "hypothesis", "launch overhead dominates narrow path",
        "The narrow path issues ~147k small matmuls per prefill; fusing "
        "reduces them to ~48 wide ones. Unverified attribution.",
        links=[{"type": "informs", "target": "cand-1"}])
    # an early hypothesis, later superseded (stays out of default bundles)
    add("hyp-0", "hypothesis", "file-scope restriction caused it",
        "Early guess: integration file restrictions blocked fusion.")
    c.knowledge_supersede("sup1", "hyp-1", "hyp-0",
                          reason="profiler shows launch overhead, not "
                          "scope restrictions", actor=MAINT)
    # outstanding correctness qualification: open question (mandatory)
    add("q-1", "question", "reference outputs qualified?",
        "Reference capture against the unfused model has not been run. "
        "Blocks done.")
    # applicable constraint with conditions
    add("con-1", "constraint", "device lane is exclusive during measurement",
        "Benchmarks must hold the device lane; no concurrent inference.",
        scope="project")
    # recommended next action: asserted decision (recommendation, not policy)
    add("dec-1", "decision", "next: reference capture, then chunk sweep",
        "Run reference capture on the fused branch; then sweep chunk "
        "width 1024/4096/8192 at 32K.",
        links=[{"type": "requires", "target": "q-1"}])
    # negative result with conditions (for the differ demo)
    add("neg-1", "negative_result", "fp8 gate failed on rev X",
        "fp8 acceptance gate failed at rev X on gfx1151.",
        conditions={"arch": "gfx1151", "config": "fp8-on"},
        generalization="rules out fp8-on at rev X on gfx1151 only; says "
        "nothing about fp8-off or other revisions")
    # mid-session continuity (unticketed until the lease exists)
    c.note_add("n1", session="perf-agent",
               text="baseline + candidate benchmarked; capture pending",
               actor=IMPL)
    return f, c


def bundle(c, **kw):
    kw.setdefault("budget", 6000)
    return ctx.build_bundle(c.state(), view="ticket", ticket="P1", **kw)


def by_class(b, cls):
    return [i for i in b["items"] if i["class"] == cls]


def t_distinguishes_six_categories(tmp):
    f, c = build(tmp)
    b = bundle(c)
    got = {i["id"]: i for i in b["items"]}
    # measured observation: accepted finding
    assert got["obs-1"]["standing"] == "accepted"
    # unverified causal hypothesis: asserted, ranked in hypotheses
    assert got["hyp-1"]["standing"] == "asserted"
    assert got["hyp-1"]["class"] == "optional:hypotheses"
    # candidate result: asserted finding, ranked below accepted findings
    assert got["cand-1"]["standing"] == "asserted"
    order = [i["id"] for i in by_class(b, "optional:findings")]
    assert order.index("obs-1") < order.index("cand-1"), \
        "accepted findings rank above asserted candidates"
    # outstanding correctness qualification: mandatory open question
    assert any(i["id"] == "q-1" for i in by_class(b, "mandatory:open-question"))
    # applicable constraint: mandatory
    assert any(i["id"] == "con-1" for i in by_class(b, "mandatory:constraint"))
    # recommended next action: asserted decision is NOT mandatory (only
    # accepted decisions are); it appears as context, standing visible
    assert got["dec-1"]["standing"] == "asserted"
    assert not any(i["id"] == "dec-1"
                   for i in by_class(b, "mandatory:decision"))


def t_superseded_stays_out(tmp):
    f, c = build(tmp)
    assert "hyp-0" not in {i["id"] for i in bundle(c)["items"]}
    hist = bundle(c, include_superseded=True)
    assert "hyp-0" in {i["id"] for i in hist["items"]}


def t_conditions_differ_demo(tmp):
    f, c = build(tmp)
    same = bundle(c, values={"arch": "gfx1151", "config": "fp8-on"})
    neg = [i for i in same["items"] if i["id"] == "neg-1"][0]
    assert neg["class"] == "optional:negative-matching"
    other = bundle(c, values={"arch": "other-arch", "config": "fp8-off"})
    neg2 = [i for i in other["items"] if i["id"] == "neg-1"][0]
    assert "conditions-differ" in neg2["flags"], \
        "a failure on one arch must not silently generalize"
    assert "generalization:" in neg2["text"]


def t_evidence_provenance_visible(tmp):
    f, c = build(tmp)
    e = c.state().knowledge["obs-1"]
    assert e.evidence and e.validated_by[-1]["standing"] == "accepted"
    b = bundle(c)
    item = [i for i in b["items"] if i["id"] == "obs-1"][0]
    assert "validated accepted" in item["text"]


def main():
    tests = [
        ("bundle distinguishes the six continuity categories",
         t_distinguishes_six_categories),
        ("superseded early hypothesis stays out of defaults",
         t_superseded_stays_out),
        ("negative results never silently generalize",
         t_conditions_differ_demo),
        ("evidence and validation provenance are visible",
         t_evidence_provenance_visible),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (qkv continuity fixture)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
