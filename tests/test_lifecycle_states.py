#!/usr/bin/env python3
"""Generic lifecycle states and derived stage views (Phase 7).

The kernel lifecycle is methodology-agnostic: proposed / active / done /
held / blocked / cancelled. V2 stage names (review_ready, approval_ready,
merge_ready, merging) are the v2-compat profile's methodology view, and a
declared project's stage view is derived from recorded facts bound to the
current revision. Stored history is never rewritten: the generic state is
a view over the same fold, so replay-equivalence is untouched.

Run: python3 tests/test_lifecycle_states.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import model  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "maint"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "rev1"}
APP = {"role": "approver", "id": "app1"}

DECLARED = '[preconditions]\nmode = "declared"\n'


def ctl(tmp: Path, extra: str = "") -> tuple[Codic, Controller]:
    f = Codic(tmp / ".codic")
    f.ensure()
    base = f.policy_path.read_text() if f.policy_path.exists() else ""
    f.policy_path.write_text(base + extra)
    return f, Controller(f)


def t_state_mapping(tmp):
    f, c = ctl(tmp)
    c.add_ticket("add-A", "A", title="t", role="implementer", question="Q?",
                 acceptance="A", files=["a.py"], deps=[], actor=MAINT)
    c.add_ticket("add-B", "B", title="t", role="implementer", question="Q?",
                 acceptance="A", files=["b.py"], deps=["A"], actor=MAINT)
    st = c.state()
    assert model.work_state(st, st.get("A")) == "proposed"
    assert model.work_state(st, st.get("B")) == "blocked"   # dep open
    c.hold("h-1", "B", reason="wait", actor=MAINT)
    st = c.state()
    assert model.work_state(st, st.get("B")) == "held"
    c.resume("r-1", "B", actor=MAINT)
    c.claim("cl-A", "A", worker="w1", actor=IMPL)
    st = c.state()
    assert model.work_state(st, st.get("A")) == "active"
    c.submit("sb-A", "A", worker="w1", lease_epoch=1, commit="c1",
             evidence="e", actor=IMPL)
    st = c.state()
    assert model.work_state(st, st.get("A")) == "active"   # review_ready
    c.verdict("v-1", "A", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV)
    st = c.state()
    assert model.work_state(st, st.get("A")) == "active"   # approval_ready
    c.approve("ap-1", "A", approver="p1", decision="accept", findings=[],
              review_of="c1", actor=APP)
    st = c.state()
    assert model.work_state(st, st.get("A")) == "active"   # merge_ready
    c.cancel("cx-1", "B", reason="no", actor=MAINT)
    st = c.state()
    assert model.work_state(st, st.get("B")) == "cancelled"


def t_v2compat_stage_view(tmp):
    f, c = ctl(tmp)   # default policy: v2-compat
    c.add_ticket("add-A", "A", title="t", role="implementer", question="Q?",
                 acceptance="A", files=["a.py"], deps=[], actor=MAINT)
    c.claim("cl-A", "A", worker="w1", actor=IMPL)
    st = c.state()
    v = model.stage_view(st, st.get("A"), "v2-compat")
    assert v == {"state": "active", "stage": "implementing"}, v
    c.submit("sb-A", "A", worker="w1", lease_epoch=1, commit="c1",
             evidence="e", actor=IMPL)
    st = c.state()
    v = model.stage_view(st, st.get("A"), "v2-compat")
    assert v["stage"] == "review_ready", v   # methodology stage preserved


def t_declared_stage_from_facts(tmp):
    f, c = ctl(tmp, DECLARED)
    c.add_ticket("add-A", "A", title="t", role="implementer", question="Q?",
                 acceptance="A", files=["a.py"], deps=[], actor=MAINT)
    c.claim("cl-A", "A", worker="w1", actor=IMPL)
    c.submit("sb-A", "A", worker="w1", lease_epoch=1, commit="c1",
             evidence="e", actor=IMPL)
    st = c.state()
    assert model.stage_view(st, st.get("A"), "declared")["stage"] == "submitted"
    c.verdict_record("v-1", "A", kind="review", decision="accept", actor=REV)
    st = c.state()
    assert model.stage_view(st, st.get("A"), "declared")["stage"] == "reviewed"
    c.verdict_record("ap-1", "A", kind="approval", decision="accept", actor=APP)
    st = c.state()
    assert model.stage_view(st, st.get("A"), "declared")["stage"] == "approved"
    # an amendment re-opens the work: the fact-derived stage does NOT carry
    # a stale blessing forward (the accepted verdict is now stale-bound)
    c.amend_ticket("am-1", "A", question="Q2?", actor=MAINT)
    st = c.state()
    v = model.stage_view(st, st.get("A"), "declared")
    assert v == {"state": "proposed", "stage": "proposed"}, v


def t_replay_unaffected(tmp):
    # the generic state is a view: replaying the same journal twice yields
    # identical stored state (no new fold state, no history rewrite)
    f, c = ctl(tmp)
    c.add_ticket("add-A", "A", title="t", role="implementer", question="Q?",
                 acceptance="A", files=["a.py"], deps=[], actor=MAINT)
    c.claim("cl-A", "A", worker="w1", actor=IMPL)
    c.submit("sb-A", "A", worker="w1", lease_epoch=1, commit="c1",
             evidence="e", actor=IMPL)
    from codic.journal import Journal
    s1 = model.replay(Journal(f.events_dir).read())
    s2 = model.replay(Journal(f.events_dir).read())
    assert s1.get("A").status == s2.get("A").status == "review_ready"
    assert model.work_state(s1, s1.get("A")) == \
        model.work_state(s2, s2.get("A")) == "active"


if __name__ == "__main__":
    for name, fn in [
        ("generic state mapping", t_state_mapping),
        ("v2-compat stage view", t_v2compat_stage_view),
        ("declared stage derived from facts", t_declared_stage_from_facts),
        ("replay unaffected by the view layer", t_replay_unaffected),
    ]:
        tmp = Path(tempfile.mkdtemp(prefix="codic-ls-"))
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
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
