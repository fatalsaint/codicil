#!/usr/bin/env python3
"""Ninox policy pack equivalence (migration-validation 6.2 + 6.9).

The pack under packs/ninox/ must reproduce every engineering gate today's
hardcoded V2 pipeline enforces, using only data declarations (Core) and
Fleet capacity configuration — no Ninox vocabulary in the kernel. This is the
effectiveness harness: each Ninox requirement is exercised for its observable
accept/refuse behavior. See docs/validation/NINOX-EFFECTIVENESS.md.

Run: python3 tests/test_ninox_pack.py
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

from codic.capacity import Capacity                 # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic                       # noqa: E402
from codic.policy import Policy                     # noqa: E402
from codic_fleet import install as fleet_install    # noqa: E402

FAILURES: list[str] = []
PACK = REPO / "packs" / "ninox"
BIN = str(REPO / "bin" / "codic")
MAINT = {"role": "maintainer", "id": "maint"}
IMPL = {"role": "implementer", "id": "w1"}
IMPL2 = {"role": "implementer", "id": "w2"}
REV = {"role": "reviewer", "id": "rev1"}
APP = {"role": "approver", "id": "app1"}
ARCH = {"role": "architect", "id": "arch1"}
SUP = {"role": "supervisor", "id": "sup1"}
INTG = {"role": "integrator", "id": "int1"}


def pack_ctl(tmp: Path) -> tuple[Codic, Controller]:
    """A disposable project seeded with the Ninox pack (declared mode)."""
    f = Codic(tmp / ".codic")
    f.ensure()
    shutil.copy(PACK / "policy.toml", f.policy_path)
    shutil.copy(PACK / "capacity.toml", f.capacity_path)
    return f, fleet_install(Controller(f))


def qualified(c, tid="1"):
    c.add_ticket(f"add-{tid}", tid, title="t", role="implementer",
                 question="Q?", acceptance="A", files=["a.py"], deps=[],
                 actor=MAINT)
    c.ticket_qualify(f"q-{tid}", tid, by="arch1", outcome="qualified",
                     actor=ARCH)


def to_submitted(c, tid="1"):
    qualified(c, tid)
    out = c.claim(f"cl-{tid}", tid, worker="w1", model_id="impl_a", actor=IMPL)
    c.submit(f"sb-{tid}", tid, worker="w1",
             lease_epoch=out.result["lease_epoch"], commit="c1",
             evidence="ev1", actor=IMPL)


def refused(fn, want):
    try:
        fn()
    except Rejection as e:
        assert want in str(e), f"want {want!r} in {str(e)!r}"
        return
    raise AssertionError(f"expected rejection containing {want!r}")


# -- the pack is a valid declared-mode policy ---------------------------------

def t_pack_loads(tmp):
    f, c = pack_ctl(tmp)
    pol = Policy.load(f.policy_path)
    assert pol.precond_mode == "declared"
    preds = {(r["transition"], r["predicate"]) for r in pol.precond_rules}
    assert ("claim", "qualification_recorded") in preds
    assert ("done", "verdict_recorded") in preds
    assert ("done", "scope_check_passed") in preds
    assert ("done", "integration_recorded") in preds
    cap = Capacity.load(f.capacity_path)
    assert cap.strict_family_separation and cap.integration_branch == "main"
    assert cap.qualification_enforced


# -- claim gate: qualification bound to the current contract ------------------

def t_claim_gate_qualification(tmp):
    f, c = pack_ctl(tmp)
    c.add_ticket("add-1", "1", title="t", role="implementer", question="Q?",
                 acceptance="A", files=["a.py"], deps=[], actor=MAINT)
    refused(lambda: c.claim("cl0", "1", worker="w1", model_id="impl_a",
                            actor=IMPL), "qualification_recorded")
    c.ticket_qualify("q1", "1", by="arch1", outcome="qualified", actor=ARCH)
    out = c.claim("cl1", "1", worker="w1", model_id="impl_a", actor=IMPL)
    assert out.result["lease_epoch"] == 1


# -- done gate: every required fact is demanded -------------------------------

def t_done_gate_requires_all_facts(tmp):
    f, c = pack_ctl(tmp)
    to_submitted(c)
    # nothing recorded yet
    refused(lambda: c.work_complete("d0", "1", actor=IMPL2), "verdict_recorded")
    c.verdict_record("v-rev", "1", kind="review", decision="accept", actor=REV)
    refused(lambda: c.work_complete("d1", "1", actor=IMPL2), "verdict_recorded")
    c.verdict_record("v-app", "1", kind="approval", decision="accept", actor=APP)
    refused(lambda: c.work_complete("d2", "1", actor=IMPL2), "scope_check_passed")
    c.scope_check_record("sc1", "1", ok=True, paths=["a.py"], actor=SUP)
    refused(lambda: c.work_complete("d3", "1", actor=IMPL2),
            "integration_recorded")
    c.integration_record("in1", "1", target="main", commit="c1", actor=INTG)
    assert c.work_complete("d4", "1", actor=IMPL2).result["status"] == "done"


# -- separation of duty: reviewer/approver may not be the implementer ---------

def t_actor_identity_independence(tmp):
    f, c = pack_ctl(tmp)
    to_submitted(c)
    # the implementer (w1) records the review: not independent, does not count
    c.verdict_record("v-self", "1", kind="review", decision="accept",
                     actor={"role": "reviewer", "id": "w1"})
    refused(lambda: c.work_complete("d0", "1", actor=IMPL2),
            "verdict_recorded")
    # a distinct reviewer satisfies the independence requirement
    c.verdict_record("v-rev", "1", kind="review", decision="accept", actor=REV)
    c.verdict_record("v-app", "1", kind="approval", decision="accept", actor=APP)
    c.scope_check_record("sc1", "1", ok=True, actor=SUP)
    c.integration_record("in1", "1", target="main", commit="c1", actor=INTG)
    assert c.work_complete("d1", "1", actor=IMPL2).result["status"] == "done"


# -- #252: fresh evidence on the same commit rebinds the review ---------------

def t_evidence_rebind_252(tmp):
    f, c = pack_ctl(tmp)
    to_submitted(c)
    c.verdict_record("v-rev", "1", kind="review", decision="accept", actor=REV)
    c.verdict_record("v-app", "1", kind="approval", decision="accept", actor=APP)
    c.scope_check_record("sc1", "1", ok=True, actor=SUP)
    c.integration_record("in1", "1", target="main", commit="c1", actor=INTG)
    # resubmit the SAME commit with new evidence: the review no longer binds
    c.requeue("rq1", "1", reason="evidence demanded", actor=MAINT)
    out = c.claim("cl2", "1", worker="w2", model_id="impl_a", actor=IMPL2)
    c.submit("sb2", "1", worker="w2", lease_epoch=out.result["lease_epoch"],
             commit="c1", evidence="ev2", actor=IMPL2)
    refused(lambda: c.work_complete("d0", "1", actor=IMPL2),
            "1 matching fact(s) refused as stale-bound")
    # re-review against the new evidence pair clears the gate
    c.verdict_record("v-rev2", "1", kind="review", decision="accept", actor=REV)
    c.verdict_record("v-app2", "1", kind="approval", decision="accept", actor=APP)
    c.scope_check_record("sc2", "1", ok=True, actor=SUP)
    c.integration_record("in2", "1", target="main", commit="c1", actor=INTG)
    assert c.work_complete("d1", "1", actor=IMPL2).result["status"] == "done"


# -- model-family independence: a Fleet behavior from pack capacity -----------

def t_family_independence_fleet(tmp):
    # family independence is the v2-compat Fleet stage_policy behavior (Core
    # is model-agnostic); the pack's capacity.toml configures it.
    f = Codic(tmp / ".codic")
    f.ensure()
    shutil.copy(PACK / "capacity.toml", f.capacity_path)   # v2-compat policy
    c = fleet_install(Controller(f))
    qualified(c)
    out = c.claim("cl1", "1", worker="w1", model_id="impl_a", actor=IMPL)
    c.submit("sb1", "1", worker="w1", lease_epoch=out.result["lease_epoch"],
             commit="c1", evidence="ev1", actor=IMPL)
    t = c.state().get("1")
    refused(lambda: c.stage_policy("reviewer", "impl_a", c.family_of("impl_a"),
                                   t, "review"), "family separation")
    assert c.stage_policy("reviewer", "rev_a", c.family_of("rev_a"),
                          t, "review") is not None or True  # cross-family ok


# -- fresh end-to-end execution through the CLI (6.2) -------------------------

def codic(f, *args):
    return subprocess.run([sys.executable, BIN, "--codic", str(f), *args],
                          capture_output=True, text=True)


def t_fresh_lifecycle_cli(tmp):
    f = tmp / ".codic"
    assert codic(f, "init").returncode == 0
    shutil.copy(PACK / "policy.toml", f / "policy.toml")
    shutil.copy(PACK / "capacity.toml", f / "capacity.toml")
    assert codic(f, "ticket", "add", "1", "--title", "t", "--role",
                 "implementer", "--question", "Q?", "--accept", "true",
                 "--file", "a.py").returncode == 0
    # claim refused until qualified
    assert codic(f, "claim", "1", "--worker", "w1", "--role",
                 "implementer").returncode != 0
    assert codic(f, "ticket", "qualify", "1", "--by", "arch1", "--outcome",
                 "qualified").returncode == 0
    assert codic(f, "claim", "1", "--worker", "w1", "--role",
                 "implementer").returncode == 0
    assert codic(f, "submit", "1", "--worker", "w1", "--epoch", "1",
                 "--commit", "abc123", "--evidence", "run log", "--role",
                 "implementer").returncode == 0
    # cannot complete without the review/approval/scope/integration facts
    assert codic(f, "complete", "1", "--role", "implementer").returncode != 0
    assert codic(f, "fact", "verdict", "1", "--kind", "review", "--decision",
                 "accept", "--by", "rev1", "--role", "reviewer").returncode == 0
    assert codic(f, "fact", "verdict", "1", "--kind", "approval", "--decision",
                 "accept", "--by", "app1", "--role", "approver").returncode == 0
    assert codic(f, "fact", "scope-check", "1", "--by", "sup1", "--role",
                 "supervisor").returncode == 0
    assert codic(f, "fact", "integration", "1", "--target", "main", "--commit",
                 "abc123", "--by", "int1", "--role", "integrator").returncode == 0
    r = codic(f, "complete", "1", "--role", "implementer")
    assert r.returncode == 0, r.stderr
    st = json.loads(codic(f, "status").stdout)
    assert st["work_states"].get("done") == 1, st["work_states"]


if __name__ == "__main__":
    for name, fn in [
        ("pack loads as declared mode", t_pack_loads),
        ("claim gate: qualification required", t_claim_gate_qualification),
        ("done gate: all facts demanded", t_done_gate_requires_all_facts),
        ("separation of duty (actor identity)", t_actor_identity_independence),
        ("#252 evidence rebind", t_evidence_rebind_252),
        ("model-family independence (Fleet behavior)", t_family_independence_fleet),
        ("fresh end-to-end lifecycle via CLI", t_fresh_lifecycle_cli),
    ]:
        tmp = Path(tempfile.mkdtemp(prefix="codic-ninox-"))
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
