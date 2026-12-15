#!/usr/bin/env python3
"""Phase 4: context reconstruction determinism and budgets.

Anti-accumulation guarantees (context-reconstruction §7), each tested:
superseded/refuted never appear by default; only the last N notes per ticket;
output bounded by the budget regardless of journal size; determinism;
mandatory items fully present or explicitly incomplete (exit contract §6).

Run: python3 tests/test_context_reconstruction.py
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
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-ctx-"))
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


def ctl(tmp: Path) -> tuple[Codic, Controller]:
    f = Codic(tmp / ".codic")
    f.ensure()
    return f, Controller(f)


def add(c, eid, kind="finding", scope="project", **kw):
    entry = {"id": eid, "kind": kind, "title": f"title {eid}",
             "body": f"body of {eid}", "scope": scope, **kw}
    return c.knowledge_add(f"add-{eid}", entry, actor=MAINT)


def bundle(c, **kw):
    kw.setdefault("budget", 6000)
    return ctx.build_bundle(c.state(), **kw)


def t_determinism(tmp):
    f, c = ctl(tmp)
    add(c, "c1", kind="constraint")
    add(c, "f1")
    c.knowledge_validate("v1", "f1", standing="accepted", actor=MAINT)
    b1 = bundle(c, view="project")
    b2 = bundle(c, view="project")
    import json
    assert json.dumps(b1, sort_keys=True) == json.dumps(b2, sort_keys=True)


def t_superseded_refuted_excluded(tmp):
    f, c = ctl(tmp)
    add(c, "h1", kind="hypothesis")
    add(c, "h2", kind="hypothesis")
    c.knowledge_supersede("s1", "h2", "h1", reason="better", actor=MAINT)
    add(c, "r1")
    c.knowledge_validate("v1", "r1", standing="refuted", actor=MAINT)
    ids = {i["id"] for i in bundle(c, view="project")["items"]}
    assert "h1" not in ids and "r1" not in ids
    assert "h2" in ids
    ids2 = {i["id"] for i in bundle(c, view="project",
                                    include_superseded=True)["items"]}
    assert "h1" in ids2 and "r1" in ids2, "opt-in history"


def t_note_retention(tmp):
    f, c = ctl(tmp)
    for i in range(5):
        c.note_add(f"n{i}", session="s1", text=f"note {i}", actor=IMPL)
    b = bundle(c, view="caller", session="s1", notes_per_ticket=2)
    note_items = [i for i in b["items"] if i["kind"] == "session_note"]
    assert len(note_items) == 2, [i["id"] for i in note_items]
    # the mandatory one is the newest
    assert "note 4" in note_items[0]["text"]


def t_budget_bounded_as_history_grows(tmp):
    f, c = ctl(tmp)
    sizes = []
    for i in range(60):
        add(c, f"f{i:03d}", scope="project")
        c.note_add(f"n{i}", session="s1", text=f"progress {i} " + "x" * 50,
                   actor=IMPL)
        b = bundle(c, view="project", session="s1", budget=1500)
        sizes.append(b["estimated_tokens"])
        assert b["estimated_tokens"] <= 1500, \
            f"bundle exceeded budget at {i} entries"
    assert sizes[-1] <= 1500


def t_mandatory_overflow_incomplete(tmp):
    f, c = ctl(tmp)
    add(c, "c1", kind="constraint", body="x" * 400)
    add(c, "c2", kind="constraint", body="y" * 400)
    b = bundle(c, view="project", budget=50)
    assert b["incomplete_context"] is True
    assert b["mandatory_omitted"], "mandatory items must be named"
    assert b["mandatory_tokens"] > b["budget"]
    assert ctx.INCOMPLETE_EXIT == 3


def t_optional_remainder_named(tmp):
    f, c = ctl(tmp)
    add(c, "c1", kind="constraint")
    for i in range(30):
        add(c, f"f{i:02d}")
    b = bundle(c, view="project", budget=120)
    assert not b["incomplete_context"]
    assert b["omitted_optional"], "optional overflow must be reported"
    assert "knowledge query" in b["remainder_hint"]


def t_conditions_flags(tmp):
    f, c = ctl(tmp)
    add(c, "neg", kind="negative_result", conditions={"arch": "gfx1151"},
        generalization="only gfx1151")
    b_match = bundle(c, view="project", values={"arch": "gfx1151"})
    m = [i for i in b_match["items"] if i["id"] == "neg"]
    assert m and m[0]["class"] == "optional:negative-matching"
    b_differ = bundle(c, view="project", values={"arch": "other"})
    d = [i for i in b_differ["items"] if i["id"] == "neg"]
    assert d and "conditions-differ" in d[0]["flags"]
    b_unknown = bundle(c, view="project")
    u = [i for i in b_unknown["items"] if i["id"] == "neg"]
    assert u and "conditions-unknown" in u[0]["flags"]


def t_ticket_mandatory(tmp):
    f, c = ctl(tmp)
    c.add_ticket("a1", "T1", title="t", role="implementer", question="Q?",
                 acceptance="A", files=["a.py"], deps=[], priority=0,
                 actor=MAINT)
    add(c, "c1", kind="constraint")
    add(c, "dec", kind="decision")
    c.knowledge_validate("v1", "dec", standing="accepted", actor=MAINT)
    add(c, "q1", kind="question")
    b = bundle(c, view="ticket", ticket="T1")
    classes = {i["class"] for i in b["items"]}
    assert "mandatory:contract" in classes
    assert "mandatory:constraint" in classes
    assert "mandatory:decision" in classes
    assert "mandatory:open-question" in classes
    # contract digest present
    contract = [i for i in b["items"] if i["class"] == "mandatory:contract"][0]
    t = c.state().tickets["T1"]
    assert t.contract_digest[:12] in contract["text"]


def t_exclude(tmp):
    f, c = ctl(tmp)
    add(c, "f1"); add(c, "f2")
    b = bundle(c, view="project", excludes=["f2"])
    ids = {i["id"] for i in b["items"]}
    assert "f1" in ids and "f2" not in ids


def t_withdrawn_excluded(tmp):
    f, c = ctl(tmp)
    add(c, "f1")
    c.knowledge_withdraw("w1", "f1", reason="gone", actor=MAINT)
    ids = {i["id"] for i in bundle(c, view="project")["items"]}
    assert "f1" not in ids


def main():
    tests = [
        ("same journal plus args yields identical bytes", t_determinism),
        ("superseded and refuted excluded by default", t_superseded_refuted_excluded),
        ("only the last N session notes appear", t_note_retention),
        ("bundle stays bounded as history grows", t_budget_bounded_as_history_grows),
        ("mandatory overflow is explicit, never silent", t_mandatory_overflow_incomplete),
        ("omitted optional items are a named remainder", t_optional_remainder_named),
        ("negative results flagged by condition match", t_conditions_flags),
        ("ticket view mandatory classes present", t_ticket_mandatory),
        ("caller-defined excludes honored", t_exclude),
        ("withdrawn entries excluded", t_withdrawn_excluded),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (context reconstruction)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
