#!/usr/bin/env python3
"""Phase 4: knowledge records, standing, authority (docs/design/knowledge-model.md).

Entries carry six orthogonal axes: kind, lifecycle, standing, provenance,
applicability, relationships. Core records and enforces who may set which
standing and that transitions are legal; it never judges engineering truth.
Lifecycle and standing are independent: a refuted entry stays active; a
superseded entry may have been accepted before replacement.

Run: python3 tests/test_knowledge_model.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import knowledge as kmod  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-km-"))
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


def refused(fn, want):
    try:
        fn()
    except Rejection as e:
        assert want in str(e), f"want {want!r} in {str(e)!r}"
        return
    raise AssertionError(f"expected rejection containing {want!r}")


def t_add_and_axes(tmp):
    f, c = ctl(tmp)
    add(c, "f1", kind="finding", scope="ticket:T1",
        conditions={"arch": "gfx1151"})
    e = c.state().knowledge["f1"]
    assert e.kind == "finding" and e.lifecycle == "active"
    assert e.standing == "asserted", "default standing is asserted"
    assert e.scope == "ticket:T1"
    assert e.conditions == {"arch": "gfx1151"}
    assert e.asserted_by["role"] == "maintainer" and e.asserted_by["id"] == "test"
    assert e.asserted_by["op_id"] == "add-f1"
    # duplicate id refused (fresh op id, so this is not the dedup path)
    dup = {"id": "f1", "kind": "finding", "title": "dup", "body": "dup",
           "scope": "project"}
    refused(lambda: c.knowledge_add("add-f1-again", dup, actor=MAINT),
            "already exists")


def t_kind_enum(tmp):
    f, c = ctl(tmp)
    refused(lambda: add(c, "x1", kind="roadmap"), "not in")
    refused(lambda: add(c, "x2", kind="session_note"), "note.add")
    refused(lambda: add(c, "x3", kind="checkpoint"), "checkpoint.record")


def t_negative_result_conditions(tmp):
    f, c = ctl(tmp)
    refused(lambda: add(c, "n1", kind="negative_result"), "conditions")
    refused(lambda: add(c, "n2", kind="negative_result",
                        conditions={"arch": "x"}), "generalization")
    add(c, "n3", kind="negative_result", conditions={"arch": "x"},
        generalization="rules out X on arch x only")
    assert c.state().knowledge["n3"].generalization


def t_scope_format(tmp):
    f, c = ctl(tmp)
    refused(lambda: add(c, "s1", scope="everywhere"), "scope")
    add(c, "s2", scope="objective:O1")
    add(c, "s3", scope="ticket:T9")


def t_standing_authority(tmp):
    f, c = ctl(tmp)
    add(c, "f1")
    refused(lambda: c.knowledge_validate("v1", "f1", standing="accepted",
                                         actor=IMPL),
            "requires a role")
    c.knowledge_validate("v1", "f1", standing="accepted", actor=MAINT)
    assert c.state().knowledge["f1"].standing == "accepted"
    assert c.state().knowledge["f1"].validated_by[-1]["standing"] == "accepted"


def t_standing_transitions(tmp):
    f, c = ctl(tmp)
    add(c, "f1")
    c.knowledge_validate("v1", "f1", standing="refuted", actor=MAINT)
    # refuted is terminal: revive as a new entry, not a transition
    refused(lambda: c.knowledge_validate("v2", "f1", standing="accepted",
                                         actor=MAINT), "terminal")
    add(c, "f2")
    c.knowledge_dispute("d1", "f2", reason="contradicted by rerun", actor=IMPL)
    assert c.state().knowledge["f2"].standing == "disputed"
    c.knowledge_validate("v3", "f2", standing="accepted", actor=MAINT)
    assert c.state().knowledge["f2"].standing == "accepted"


def t_dispute_keeps_both_sides(tmp):
    f, c = ctl(tmp)
    add(c, "f1")
    c.knowledge_validate("v1", "f1", standing="accepted", actor=MAINT)
    c.knowledge_dispute("d1", "f1", reason="not reproducible",
                        evidence="ev-digest", actor=IMPL)
    e = c.state().knowledge["f1"]
    assert e.standing == "disputed"
    assert e.validated_by, "acceptance provenance survives the dispute"
    assert e.disputes[-1]["reason"] == "not reproducible"


def t_lifecycle_standing_orthogonal(tmp):
    f, c = ctl(tmp)
    add(c, "f1")
    c.knowledge_validate("v1", "f1", standing="refuted", actor=MAINT)
    assert c.state().knowledge["f1"].lifecycle == "active", \
        "refuted records history; it stays active"
    add(c, "f2")
    c.knowledge_validate("v2", "f2", standing="accepted", actor=MAINT)
    c.knowledge_supersede("s1", "f1", "f2", reason="f1 refuted the accepted "
                          "claim", actor=MAINT)
    assert c.state().knowledge["f2"].standing == "accepted"
    assert c.state().knowledge["f2"].lifecycle == "superseded"


def t_withdraw(tmp):
    f, c = ctl(tmp)
    add(c, "f1")
    refused(lambda: c.knowledge_withdraw("w1", "f1", reason="gone",
                                         actor={"role": "implementer",
                                                "id": "other"}),
            "author")
    c.knowledge_withdraw("w2", "f1", reason="obsolete", actor=MAINT)
    assert c.state().knowledge["f1"].lifecycle == "withdrawn"


def t_replay_identical(tmp):
    from codic import model
    from codic.journal import Journal
    f, c = ctl(tmp)
    add(c, "f1")
    c.knowledge_validate("v1", "f1", standing="accepted", actor=MAINT)
    c.knowledge_dispute("d1", "f1", reason="x", actor=IMPL)
    events = Journal(f.events_dir).read()
    s1 = model.replay(events)
    s2 = model.replay(events)
    assert s1.knowledge["f1"].projection() == s2.knowledge["f1"].projection()


def main():
    tests = [
        ("add records all axes", t_add_and_axes),
        ("kind is a fixed enum", t_kind_enum),
        ("negative results carry conditions and generalization",
         t_negative_result_conditions),
        ("scope format enforced", t_scope_format),
        ("standing needs the policy grant", t_standing_authority),
        ("standing transitions are legal or refused", t_standing_transitions),
        ("disputes keep both sides with provenance", t_dispute_keeps_both_sides),
        ("lifecycle and standing are orthogonal", t_lifecycle_standing_orthogonal),
        ("withdraw is author or maintainer only", t_withdraw),
        ("knowledge replays identically", t_replay_identical),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (knowledge model)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
