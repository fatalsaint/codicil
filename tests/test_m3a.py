#!/usr/bin/env python3
"""M3a independence-policy proof.

Run: python3 tests/test_m3a.py

Asserts the refined reviewer/approver independence policy:
  * an explicit permitted pairing authorizes a review WITHOUT requiring
    inferred model ancestry (same family is fine when authorized);
  * an explicit prohibited pairing is always refused, even across families;
  * strict model-family separation is optional and, when off with no pairing,
    no longer refuses a same-family review;
  * reviewing one's own implementation is ALWAYS refused, independent of any
    model/pairing configuration;
  * an approver never approves its own review;
  * identity is separate from model: same model under a different agent is
    allowed, the same agent under a different model is still self-review.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
REV = {"role": "reviewer", "id": "test"}
APP = {"role": "approver", "id": "test"}

BASE = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.impl-a]
family = "alpha"
provider = "p"
[models.rev-a]
family = "alpha"
provider = "p"
[models.rev-b]
family = "beta"
provider = "p"
[models.app-c]
family = "gamma"
provider = "p"
[roles.implementer]
models = ["impl-a"]
[roles.reviewer]
models = ["rev-a", "rev-b"]
independent_of = ["implementer"]
[roles.approver]
models = ["app-c"]
independent_of = ["implementer", "reviewer"]
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m3a-"))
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


def ctl(tmp, *, capacity=BASE, worker="w1"):
    f = Codic(tmp / ".codic")
    f.ensure()
    if capacity:
        f.capacity_path.write_text(capacity)
    c = fleet_install(Controller(f))
    c.add_ticket("add", "1", title="t1", role="implementer", question="Q?",
                 acceptance="true", files=["a.py"], deps=[], priority=0, actor=MAINT)
    c.claim("c1", "1", worker=worker, model_id="impl-a", actor=IMPL)
    c.submit("s1", "1", worker=worker, lease_epoch=1, commit="c1", evidence="e", actor=IMPL)
    return c


def verdict(c, model_id, reviewer="r1"):
    return c.verdict("v1", "1", reviewer=reviewer, decision="accept", findings=[],
                     review_of="c1", model_id=model_id, actor=REV)


def t_permitted_pairing_bypasses_family(tmp):
    cap = BASE + '\n[[pairings]]\nactor = "rev-a"\ntarget = "impl-a"\ndecision = "permitted"\n'
    c = ctl(tmp, capacity=cap)
    # rev-a shares the implementer family (alpha); permitted pairing authorizes it
    verdict(c, "rev-a")
    assert c.state().get("1").status == "approval_ready"


def t_prohibited_pairing_denies_across_families(tmp):
    cap = BASE + '\n[[pairings]]\nactor = "rev-b"\ntarget = "impl-a"\ndecision = "prohibited"\n'
    c = ctl(tmp, capacity=cap)
    # rev-b is a different family (beta) but the pairing is explicitly prohibited
    try:
        verdict(c, "rev-b")
        raise AssertionError("prohibited pairing must be refused")
    except Rejection as e:
        assert "prohibited" in str(e), str(e)


def t_strict_separation_off_allows_same_family(tmp):
    cap = BASE + "\n[policy]\nstrict_family_separation = false\n"
    c = ctl(tmp, capacity=cap)
    # no pairing, same family, strict off -> allowed
    verdict(c, "rev-a")
    assert c.state().get("1").status == "approval_ready"


def t_strict_separation_on_refuses_same_family(tmp):
    c = ctl(tmp)  # strict defaults true
    try:
        verdict(c, "rev-a")
        raise AssertionError("strict separation must refuse same family")
    except Rejection as e:
        assert "independence" in str(e), str(e)


def t_self_review_always_refused(tmp):
    # capacity disabled: self-review is refused regardless of model config
    c = ctl(tmp, capacity=None, worker="w1")
    try:
        c.verdict("v1", "1", reviewer="w1", decision="accept", findings=[],
                  review_of="c1", actor=REV)   # same agent that implemented
        raise AssertionError("self-review must be refused")
    except Rejection as e:
        assert "own implementation" in str(e), str(e)


def t_self_review_refused_even_if_permitted(tmp):
    cap = BASE + '\n[[pairings]]\nactor = "*"\ntarget = "*"\ndecision = "permitted"\n'
    c = ctl(tmp, capacity=cap, worker="w1")
    try:
        # different model, permitted pairing, but SAME agent identity as impl
        c.verdict("v1", "1", reviewer="w1", decision="accept", findings=[],
                  review_of="c1", model_id="rev-b", actor=REV)
        raise AssertionError("permitted pairing must not override self-review")
    except Rejection as e:
        assert "own implementation" in str(e), str(e)


def t_same_model_different_agent_allowed(tmp):
    # identity, not model, decides self-review: rev-b model, distinct agent r1
    cap = BASE + '\n[[pairings]]\nactor = "rev-b"\ntarget = "impl-a"\ndecision = "permitted"\n'
    c = ctl(tmp, capacity=cap, worker="w1")
    verdict(c, "rev-b", reviewer="r1")   # r1 != w1 -> allowed
    assert c.state().get("1").status == "approval_ready"


def t_self_approval_refused(tmp):
    c = ctl(tmp)
    c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", model_id="rev-b", actor=REV)   # review by r1
    try:
        c.approve("a1", "1", approver="r1", decision="accept", findings=[],
                  review_of="c1", model_id="app-c", actor=APP)  # same agent approves
        raise AssertionError("approving one's own review must be refused")
    except Rejection as e:
        assert "own review" in str(e), str(e)


def t_wildcard_prohibited_denies(tmp):
    cap = BASE + '\n[[pairings]]\nactor = "*"\ntarget = "family:alpha"\ndecision = "prohibited"\n'
    c = ctl(tmp, capacity=cap)
    try:
        verdict(c, "rev-b")   # target impl-a is family alpha -> prohibited
        raise AssertionError("wildcard prohibited pairing must be refused")
    except Rejection as e:
        assert "prohibited" in str(e), str(e)


if __name__ == "__main__":
    for name, fn in [
        ("permitted pairing bypasses family", t_permitted_pairing_bypasses_family),
        ("prohibited pairing denies across families", t_prohibited_pairing_denies_across_families),
        ("strict separation off allows same family", t_strict_separation_off_allows_same_family),
        ("strict separation on refuses same family", t_strict_separation_on_refuses_same_family),
        ("self-review always refused", t_self_review_always_refused),
        ("self-review refused even if permitted", t_self_review_refused_even_if_permitted),
        ("same model different agent allowed", t_same_model_different_agent_allowed),
        ("self-approval refused", t_self_approval_refused),
        ("wildcard prohibited denies", t_wildcard_prohibited_denies),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print("ALL PASSED")
