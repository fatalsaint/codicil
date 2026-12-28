#!/usr/bin/env python3
"""Dynamic generic worker-pool proof (SPEC 7).

Run: python3 tests/test_pools.py
No network, no LLM, no database. A capacity.toml drives global/role/model/
provider concurrency, reserved capacity, ordered model eligibility, provider
availability/quota/spend, exclusive resources, and model-family independence.
Concurrency is derived from the durable reservation ledger, so the tests assert
both the limits and that a slot is held then released exactly once.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.capacity import Capacity, usage_from  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402
from codic_fleet import fleet_capacity as fc  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-pool-"))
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


def new_codic(tmp, toml):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(toml)
    return f


def add(c, tid, deps=(), role="implementer"):
    # #259: distinct scopes - concurrent claims over one shared path are
    # now refused by claim-time arbitration, and nothing here tests that.
    return c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role=role, question="Q",
                        acceptance="true", files=[f"a{tid}"], deps=list(deps), priority=0,
                        actor=MAINT)


def claim(c, tid, attempt=1):
    return c.claim(f"c-{tid}-{attempt}", tid, worker=f"w-{tid}", actor=IMPL,
                   session=f"w-{tid}-a{attempt}")


BASE = """
[pool]
global = {glob}

[roles.implementer]
limit = {impl_limit}
reserved = {impl_reserved}
models = {impl_models}
resources = {impl_resources}

[roles.reviewer]
reserved = {rev_reserved}
models = ["m-strong", "m-fast"]
independent_of = ["implementer"]

[models.m-fast]
family = "fast"
provider = "local"
paid = false
limit = {fast_limit}

[models.m-strong]
family = "strong"
provider = "acct1"
paid = {strong_paid}
limit = 5

[providers.local]
available = {local_avail}
quota = "{local_quota}"
spend_authorized = true
limit = 4

[providers.acct1]
available = true
quota = "unknown"
spend_authorized = {acct_spend}
limit = {acct_limit}

[resources.gpu0]
exclusive = true
"""


def cfg(**kw):
    d = dict(glob=8, impl_limit=8, impl_reserved=0, rev_reserved=0,
             impl_models='["m-fast","m-strong"]',
             impl_resources="[]", fast_limit=8, strong_paid="false", local_avail="true",
             local_quota="unknown", acct_spend="true", acct_limit=8)
    d.update(kw)
    return BASE.format(**d)


# -- concurrency limits ----------------------------------------------------
def t_global_limit(tmp):
    f = new_codic(tmp, cfg(glob=2))
    c = fleet_install(Controller(f))
    for i in ("1", "2", "3", "4"):
        add(c, i)
    ok = 0
    for i in ("1", "2", "3", "4"):
        try:
            claim(c, i); ok += 1
        except Rejection:
            pass
    assert ok == 2, f"global limit 2 should admit 2, got {ok}"
    assert usage_from(c.state()).global_used == 2


def t_model_limit(tmp):
    # m-fast concurrency 1: two tickets spread across m-fast then m-strong
    f = new_codic(tmp, cfg(fast_limit=1))
    c = fleet_install(Controller(f))
    add(c, "1"); add(c, "2")
    a = claim(c, "1"); b = claim(c, "2")
    assert a.result["model"] == "m-fast", a.result
    assert b.result["model"] == "m-strong", b.result
    u = usage_from(c.state())
    assert u.model.get("m-fast") == 1 and u.model.get("m-strong") == 1, u.model


def t_provider_shared_limit(tmp):
    # only m-strong eligible; acct1 shared limit 1 -> second claim rejected
    f = new_codic(tmp, cfg(impl_models='["m-strong"]', acct_limit=1))
    c = fleet_install(Controller(f))
    add(c, "1"); add(c, "2")
    claim(c, "1")
    try:
        claim(c, "2"); raise AssertionError("second claim should hit provider limit")
    except Rejection as e:
        assert "provider" in str(e), str(e)
    assert usage_from(c.state()).provider.get("acct1") == 1


def t_reserved_capacity(tmp):
    # global 3, implementer reserved 2, reviewer reserved 1.
    # Implementers can use their 2 reserved + shared(0) = 2; a 3rd implementer
    # is blocked because the reviewer's reserved slot is not consumable.
    f = new_codic(tmp, cfg(glob=3, impl_reserved=2, rev_reserved=1, impl_limit=8))
    c = fleet_install(Controller(f))
    for i in ("1", "2", "3"):
        add(c, i)
    ok = 0
    for i in ("1", "2", "3"):
        try:
            claim(c, i); ok += 1
        except Rejection:
            pass
    assert ok == 2, f"reserved accounting should admit 2, got {ok}"


# -- eligibility, provider state, spend ------------------------------------
def t_eligibility_order(tmp):
    f = new_codic(tmp, cfg())
    c = fleet_install(Controller(f))
    add(c, "1")
    out = claim(c, "1")
    assert out.result["model"] == "m-fast", out.result   # first eligible wins


def t_no_unauthorized_paid(tmp):
    f = new_codic(tmp, cfg(impl_models='["m-strong"]', strong_paid="true", acct_spend="false"))
    c = fleet_install(Controller(f))
    add(c, "1")
    try:
        claim(c, "1"); raise AssertionError("must not escalate to unauthorized paid model")
    except Rejection as e:
        assert "capacity" in str(e) or "spend" in str(e) or "usable" in str(e), str(e)
    assert c.state().get("1").status == "proposed"


def t_provider_unavailable(tmp):
    f = new_codic(tmp, cfg(impl_models='["m-fast"]', local_avail="false"))
    c = fleet_install(Controller(f))
    add(c, "1")
    try:
        claim(c, "1"); raise AssertionError("unavailable provider must block its model")
    except Rejection:
        pass
    assert c.state().get("1").status == "proposed"


def t_quota_exhausted(tmp):
    f = new_codic(tmp, cfg(impl_models='["m-fast"]', local_quota="exhausted"))
    c = fleet_install(Controller(f))
    add(c, "1")
    try:
        claim(c, "1"); raise AssertionError("exhausted quota must block its model")
    except Rejection:
        pass


def t_quota_unknown_is_not_blocked(tmp):
    # unknown quota is not a fabricated limit: work still proceeds
    f = new_codic(tmp, cfg(impl_models='["m-fast"]', local_quota="unknown"))
    c = fleet_install(Controller(f))
    add(c, "1")
    assert claim(c, "1").result["model"] == "m-fast"


# -- resources -------------------------------------------------------------
def t_resource_exclusive(tmp):
    f = new_codic(tmp, cfg(impl_resources='["gpu0"]'))
    c = fleet_install(Controller(f))
    add(c, "1"); add(c, "2")
    claim(c, "1")
    try:
        claim(c, "2"); raise AssertionError("exclusive resource must not double-book")
    except Rejection as e:
        assert "gpu0" in str(e), str(e)


def t_resource_released_on_completion(tmp):
    f = new_codic(tmp, cfg(impl_resources='["gpu0"]'))
    c = fleet_install(Controller(f))
    add(c, "1")
    cl = claim(c, "1")
    assert usage_from(c.state()).resources.get("gpu0") == 1
    c.submit("s-1", "1", worker="w-1", lease_epoch=cl.result["lease_epoch"],
             commit="c1", evidence="e", actor=IMPL)
    assert usage_from(c.state()).resources.get("gpu0", 0) == 0
    # now a second ticket can take it
    add(c, "2")
    assert claim(c, "2").result["resources"] == ["gpu0"]


# -- ledger lifecycle / restart --------------------------------------------
def t_slot_held_then_released(tmp):
    f = new_codic(tmp, cfg())
    c = fleet_install(Controller(f))
    add(c, "1")
    cl = claim(c, "1")
    assert usage_from(c.state()).global_used == 1
    c.submit("s-1", "1", worker="w-1", lease_epoch=cl.result["lease_epoch"],
             commit="c1", evidence="e", actor=IMPL)
    assert usage_from(c.state()).global_used == 0


def t_restart_recomputes_usage(tmp):
    f = new_codic(tmp, cfg())
    c = fleet_install(Controller(f))
    add(c, "1"); add(c, "2")
    claim(c, "1"); claim(c, "2")
    # a fresh controller (restart) derives the same usage from the journal
    c2 = fleet_install(Controller(f))
    assert usage_from(c2.state()).global_used == 2
    # and the limit still holds after restart
    add(c2, "3")
    try:
        c2.claim("c-3", "3", worker="w-3", actor=IMPL, session="w-3-a1")
        # global is 8 here, so it should succeed; assert usage now 3
    except Rejection:
        raise AssertionError("global 8 should admit a third")
    assert usage_from(c2.state()).global_used == 3


def t_failed_launch_no_leak(tmp):
    # a claim reserves a slot; if the worker never runs and the lease expires,
    # reconciliation releases it (no permanent capacity leak).
    from codic_fleet.backend import NoneBackend
    from codic_fleet.reconciler import reconcile
    f = new_codic(tmp, cfg(glob=1))
    c = fleet_install(Controller(f, lease_ttl_secs=1))
    add(c, "1"); add(c, "2")
    claim(c, "1")
    assert usage_from(c.state()).global_used == 1
    try:
        claim(c, "2"); raise AssertionError("global 1 should block second")
    except Rejection:
        pass
    time.sleep(1.2)
    reconcile(c, NoneBackend(), now=_future(5))   # lease expired, no live worker
    assert usage_from(c.state()).global_used == 0, "expired lease must free the slot"
    assert c.state().get("1").status == "proposed"


# -- independence ----------------------------------------------------------
def t_independence_selection(tmp):
    from codic.model import State
    f = new_codic(tmp, cfg())
    cap = Capacity.load(f.capacity_path)
    u = usage_from(State())
    # implementer used family "fast"; reviewer must pick a different family
    m = fc.select_model(cap, "reviewer", u, differ_families={"fast"})
    assert m == "m-strong", m
    # with no family constraint, reviewer prefers its first eligible model
    assert fc.select_model(cap, "reviewer", u) == "m-strong"


def _future(secs):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(seconds=secs)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


TESTS = [
    ("global limit", t_global_limit),
    ("model limit", t_model_limit),
    ("provider shared limit", t_provider_shared_limit),
    ("reserved capacity", t_reserved_capacity),
    ("model eligibility order", t_eligibility_order),
    ("no unauthorized paid escalation", t_no_unauthorized_paid),
    ("provider unavailable blocks model", t_provider_unavailable),
    ("quota exhausted blocks model", t_quota_exhausted),
    ("quota unknown is not a limit", t_quota_unknown_is_not_blocked),
    ("exclusive resource not double-booked", t_resource_exclusive),
    ("resource released on completion", t_resource_released_on_completion),
    ("slot held then released", t_slot_held_then_released),
    ("restart recomputes usage", t_restart_recomputes_usage),
    ("failed launch does not leak", t_failed_launch_no_leak),
    ("model-family independence selection", t_independence_selection),
]


if __name__ == "__main__":
    print("[POOLS] Codicil V2 dynamic worker pool")
    for name, fn in TESTS:
        check(name, fn)
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print(f"\nALL PASSED ({len(TESTS)})")
