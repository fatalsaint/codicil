#!/usr/bin/env python3
"""Phase 4: supersession, links, and question integrity.

Supersession integrity (knowledge-model §7.1): cycle prevention at record
time, one active superseder per entry (competing corrections must dispute or
withdraw first), kind match, authority gate, full history retained. Links
are typed and validated; a question is open until an active entry answers it.

Run: python3 tests/test_knowledge_integrity.py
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-ki-"))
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


def add(c, eid, kind="finding", **kw):
    entry = {"id": eid, "kind": kind, "title": f"title {eid}",
             "body": f"body of {eid}", "scope": "project", **kw}
    return c.knowledge_add(f"add-{eid}", entry, actor=MAINT)


def refused(fn, want):
    try:
        fn()
    except Rejection as e:
        assert want in str(e), f"want {want!r} in {str(e)!r}"
        return
    raise AssertionError(f"expected rejection containing {want!r}")


def t_supersede_basics(tmp):
    f, c = ctl(tmp)
    add(c, "old")
    c.knowledge_validate("v1", "old", standing="accepted", actor=MAINT)
    add(c, "new")
    c.knowledge_supersede("s1", "new", "old", reason="measured again",
                          actor=MAINT)
    st = c.state().knowledge
    assert st["old"].lifecycle == "superseded"
    assert st["old"].standing == "accepted", "history keeps its standing"
    assert {"type": "supersedes", "target": "old"} in st["new"].links


def t_supersede_authority(tmp):
    f, c = ctl(tmp)
    add(c, "old"); add(c, "new")
    refused(lambda: c.knowledge_supersede("s1", "new", "old", reason="x",
                                          actor=IMPL),
            "supersession requires a role")


def t_supersede_kind_match(tmp):
    f, c = ctl(tmp)
    add(c, "d1", kind="decision"); add(c, "f1", kind="finding")
    refused(lambda: c.knowledge_supersede("s1", "f1", "d1", reason="x",
                                          actor=MAINT),
            "cannot supersede")


def t_supersede_cycle(tmp):
    f, c = ctl(tmp)
    add(c, "a"); add(c, "b"); add(c, "z")
    c.knowledge_supersede("s1", "b", "a", reason="b fixes a", actor=MAINT)
    c.knowledge_supersede("s2", "z", "b", reason="z fixes b", actor=MAINT)
    # a cannot supersede anything already above it: a -> z closes the cycle
    refused(lambda: c.knowledge_supersede("s3", "a", "z", reason="cycle",
                                          actor=MAINT),
            "cycle")
    refused(lambda: c.knowledge_supersede("s4", "a", "b", reason="cycle2",
                                          actor=MAINT),
            "only active")
    refused(lambda: c.knowledge_supersede("s5", "a", "a", reason="self",
                                          actor=MAINT),
            "itself")


def t_supersede_competing(tmp):
    f, c = ctl(tmp)
    add(c, "old"); add(c, "n1"); add(c, "n2")
    c.knowledge_supersede("s1", "n1", "old", reason="first correction",
                          actor=MAINT)
    refused(lambda: c.knowledge_supersede("s2", "n2", "old",
                                          reason="competing", actor=MAINT),
            "only active")
    # resolving the conflict: withdraw the superseder, then correct again
    c.knowledge_withdraw("w1", "n1", reason="bad correction", actor=MAINT)
    c.knowledge_supersede("s2", "n2", "old", reason="accepted correction",
                          actor=MAINT)
    assert c.state().knowledge["old"].lifecycle == "superseded"


def t_links(tmp):
    f, c = ctl(tmp)
    add(c, "fA"); add(c, "fB")
    c.knowledge_link("l1", "fA", link_type="informs", target="fB",
                     actor=IMPL)
    assert {"type": "informs", "target": "fB"} in \
        c.state().knowledge["fA"].links
    refused(lambda: c.knowledge_link("l2", "fA", link_type="informs",
                                     target="ghost", actor=IMPL),
            "does not exist")
    refused(lambda: c.knowledge_link("l3", "fA", link_type="informs",
                                     target="fA", actor=IMPL),
            "itself")
    refused(lambda: c.knowledge_link("l4", "fA", link_type="informs",
                                     target="fB", actor=IMPL),
            "already links")
    refused(lambda: c.knowledge_link("l5", "fA", link_type="inspires",
                                     target="fB", actor=IMPL),
            "not in")


def t_questions_open_and_answered(tmp):
    f, c = ctl(tmp)
    add(c, "q1", kind="question")
    assert kmod.question_is_open(c.state(), c.state().knowledge["q1"])
    add(c, "ans")
    refused(lambda: c.knowledge_link("l1", "ans", link_type="answers",
                                     target="fX", actor=MAINT),
            "does not exist")
    add(c, "fX")
    refused(lambda: c.knowledge_link("l2", "ans", link_type="answers",
                                     target="fX", actor=MAINT),
            "not a question")
    c.knowledge_link("l3", "ans", link_type="answers", target="q1",
                     actor=MAINT)
    assert not kmod.question_is_open(c.state(), c.state().knowledge["q1"])
    # an answered question reopens if the answer is withdrawn
    c.knowledge_withdraw("w1", "ans", reason="wrong answer", actor=MAINT)
    assert kmod.question_is_open(c.state(), c.state().knowledge["q1"])


def t_history_chain(tmp):
    f, c = ctl(tmp)
    add(c, "v1"); add(c, "v2"); add(c, "v3")
    c.knowledge_supersede("s1", "v2", "v1", reason="r1", actor=MAINT)
    c.knowledge_supersede("s2", "v3", "v2", reason="r2", actor=MAINT)
    chain = [e.id for e in kmod.history(c.state(), "v2")]
    assert chain == ["v1", "v2", "v3"], chain
    chain = [e.id for e in kmod.history(c.state(), "v3")]
    assert chain == ["v1", "v2", "v3"], chain


def t_query_bounded(tmp):
    f, c = ctl(tmp)
    for i in range(12):
        add(c, f"f{i:02d}")
    rows, nxt = kmod.query(c.state(), kind="finding", limit=5)
    assert len(rows) == 5 and nxt == 5
    rows2, nxt2 = kmod.query(c.state(), kind="finding", limit=5, cursor=5)
    assert len(rows2) == 5 and nxt2 == 10
    ids = [e.id for e in rows] + [e.id for e in rows2]
    assert len(set(ids)) == 10
    rows3, nxt3 = kmod.query(c.state(), text="body of f1", limit=50)
    assert {e.id for e in rows3} == {"f10", "f11"}, [e.id for e in rows3]
    assert nxt3 is None


def main():
    tests = [
        ("supersede records lifecycle and link", t_supersede_basics),
        ("supersede needs the policy grant", t_supersede_authority),
        ("corrections stay within their kind", t_supersede_kind_match),
        ("supersession cycles are refused", t_supersede_cycle),
        ("competing corrections must resolve first", t_supersede_competing),
        ("links are typed, existing, non-self, non-duplicate", t_links),
        ("questions open until answered", t_questions_open_and_answered),
        ("history prints the full chain", t_history_chain),
        ("query is bounded, paginated, deterministic", t_query_bounded),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (knowledge integrity)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
