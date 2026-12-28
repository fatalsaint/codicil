#!/usr/bin/env python3
"""Phase 4: context views, cross-ticket relevance, unticketed sessions.

Relevance = view scope ∪ dependency closure ∪ one hop of typed knowledge
links (no transitive closure) ∪ scope matches. Explicit links, not inferred
similarity, carry "related but not dependent" (context-reconstruction §2).

Run: python3 tests/test_context_views.py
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-cv-"))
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


def ctl(tmp: Path, objectives: str = "") -> tuple[Codic, Controller]:
    f = Codic(tmp / ".codic")
    f.ensure()
    if objectives:
        f.objectives_path.write_text(objectives)
    return f, Controller(f)


def add(c, eid, kind="finding", scope="project", **kw):
    entry = {"id": eid, "kind": kind, "title": f"title {eid}",
             "body": f"body of {eid}", "scope": scope, **kw}
    return c.knowledge_add(f"add-{eid}", entry, actor=MAINT)


def ticket(c, tid, deps=None):
    c.add_ticket(f"add-t-{tid}", tid, title=f"t{tid}", role="implementer",
                 question=f"Q{tid}?", acceptance="A", files=["a.py"],
                 deps=deps or [], priority=0, actor=MAINT)


def ids(b):
    return {i["id"] for i in b["items"]}


def t_cross_ticket_one_hop(tmp):
    f, c = ctl(tmp)
    ticket(c, "A")
    ticket(c, "B")
    add(c, "fA", scope="ticket:A", body="measurement on A")
    add(c, "fB", scope="ticket:B", body="note on B")
    c.knowledge_link("l1", "fB", link_type="informs", target="fA",
                     actor=IMPL)
    b = ctx.build_bundle(c.state(), view="ticket", ticket="B", budget=6000)
    assert "fA" in ids(b), "one hop from an in-scope entry is relevant"
    # two hops are NOT followed
    add(c, "fC", scope="ticket:A", body="far away")
    c.knowledge_link("l2", "fA", link_type="informs", target="fC",
                     actor=IMPL)
    b2 = ctx.build_bundle(c.state(), view="ticket", ticket="B", budget=6000)
    assert "fC" not in ids(b2), "relevance depth is capped at one hop"


def t_dependency_closure(tmp):
    f, c = ctl(tmp)
    ticket(c, "T2")
    ticket(c, "T1", deps=["T2"])
    c.note_add("n1", session="w2", text="dependency work state",
               actor=IMPL)
    add(c, "fT2", scope="ticket:T2", body="finding on the dependency")
    b = ctx.build_bundle(c.state(), view="ticket", ticket="T1", budget=6000)
    assert "fT2" in ids(b), "dependency scope is in the relevance set"


def t_project_view(tmp):
    from codic import objectives as obj_mod
    f, c = ctl(tmp, objectives='[[objective]]\nid = "ship"\ntitle = "ship it"\n'
                               'tickets = ["P1"]\n')
    ticket(c, "P1")
    add(c, "c1", kind="constraint", body="project-wide rule")
    add(c, "fT", scope="ticket:P1", body="ticket-local detail")
    b = ctx.build_bundle(c.state(), view="project", budget=6000,
                         objectives=obj_mod.load(f.objectives_path))
    classes = {i["class"] for i in b["items"]}
    assert "mandatory:objective" in classes
    assert "c1" in ids(b)
    assert "fT" not in ids(b), "ticket-local detail is not project context"


def t_objective_view(tmp):
    f, c = ctl(tmp, objectives='[[objective]]\nid = "O9"\ntitle = "goal"\n'
                               'tickets = ["O9T"]\n')
    ticket(c, "O9T")
    add(c, "d1", kind="decision", scope="objective:O9", body="chosen path")
    c.knowledge_validate("v1", "d1", standing="accepted", actor=MAINT)
    from codic import objectives as obj_mod
    b = ctx.build_bundle(c.state(), view="objective", objective="O9",
                         budget=6000, objectives=obj_mod.load(
                             f.objectives_path))
    assert "objective:O9" in ids(b)
    assert "d1" in ids(b)


def t_caller_view_with_anchors(tmp):
    f, c = ctl(tmp)
    add(c, "anchor1", body="exploration anchor")
    add(c, "linked", body="linked from the anchor")
    add(c, "unrelated", scope="ticket:Z", body="elsewhere")
    c.knowledge_link("l1", "anchor1", link_type="informs",
                     target="linked", actor=IMPL)
    b = ctx.build_bundle(c.state(), view="caller", anchors=["anchor1"],
                         budget=6000)
    got = ids(b)
    assert "anchor1" in got and "linked" in got
    assert "unrelated" not in got


def t_unticketed_session_view(tmp):
    f, c = ctl(tmp)
    add(c, "c1", kind="constraint", body="applies to everyone")
    c.note_add("n1", session="triage", text="triage state", actor=IMPL)
    b = ctx.build_bundle(c.state(), view="caller", session="triage",
                         budget=6000)
    got = ids(b)
    assert "c1" in got, "project constraints apply to unticketed sessions"
    assert any(i["kind"] == "session_note" for i in b["items"])


def main():
    tests = [
        ("cross-ticket relevance follows one link hop", t_cross_ticket_one_hop),
        ("dependency closure is in scope", t_dependency_closure),
        ("project view: objectives and project knowledge", t_project_view),
        ("objective view: statement and scoped decisions", t_objective_view),
        ("caller view: explicit anchors", t_caller_view_with_anchors),
        ("unticketed sessions get project context plus their notes",
         t_unticketed_session_view),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (context views)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
