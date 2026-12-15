#!/usr/bin/env python3
"""Execution profiles: eligibility, preference, enforcement, escalation.

Run: python3 tests/test_profiles.py
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import cli, eligibility, projections  # noqa: E402
from codic_fleet import cli as fcli
from codic_fleet.agent_worker import _build_planner_prompt  # noqa: E402
from codic.capacity import Capacity, Usage  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402
from codic_fleet import fleet_capacity as fc  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "a1"}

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

CAP_Q_DOWN = CAP.replace(
    "[providers.q]\navailable = true", "[providers.q]\navailable = false")

FAILURES: list[str] = []


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-prof-"))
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


def ctl(tmp, cap_text=CAP):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(cap_text)
    return f, fleet_install(Controller(f))


def add(c, tid, *, profile=None, role="implementer"):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role=role, question="Q?",
                 acceptance="true", files=[f"src/{tid}.py"], deps=[],
                 actor=MAINT, profile=profile)


def reject(fn, needle=""):
    try:
        fn()
    except Rejection as e:
        assert needle in str(e), str(e)
        return
    raise AssertionError(f"expected rejection containing {needle!r}")


def claim(c, tid, worker=None):
    out = c.claim(f"cl-{tid}", tid, worker=worker or f"w-{tid}", actor=IMPL)
    return out


def submit(c, tid, worker, epoch, commit="c1"):
    c.submit(f"su-{tid}-{commit}", tid, worker=worker, lease_epoch=epoch,
             commit=commit, evidence="e1", actor=IMPL)


def to_review(tmp_profile="standard", tmp=None, c=None, tid="A"):
    """Get one ticket to review_ready on its profile's model."""
    if c is None:
        _, c = ctl(tmp)
    out = claim(c, tid)
    assert out.result["model"], out.result
    submit(c, tid, f"w-{tid}", out.result["lease_epoch"])
    return out.result["model"]


# -- configuration ---------------------------------------------------------

def t_config_and_default(tmp):
    f, c = ctl(tmp)
    cap = c.capacity
    assert cap.profile_default == "standard", cap.profile_default
    assert cap.max_escalations == 1, cap.max_escalations
    assert cap.resolve_profile(None) == "standard"
    assert cap.resolve_profile("Deep") == "deep"
    try:
        cap.resolve_profile("ghost")
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "unknown execution profile" in str(e), e
    add(c, "A")
    t = c.state().get("A")
    assert t.profile == "standard", t.profile
    assert t.profile_active == ""
    add(c, "B", profile="deep")
    assert c.state().get("B").profile == "deep"
    reject(lambda: add(c, "X", profile="nope"), "unknown execution profile")


def t_config_fails_closed(tmp):
    def load(bad, needle):
        p = tmp / f"cap-{abs(hash(bad))}.toml"
        p.write_text(bad)
        try:
            Capacity.load(p)
        except Exception as e:  # noqa: BLE001
            assert needle in str(e), f"{needle!r} not in {e}"
            return
        raise AssertionError(f"expected load failure containing {needle!r}")
    load(CAP + '\n[profile.classes.bad]\nreview = ["nosuchmodel"]\n',
         "references unknown model")
    load(CAP + '\n[profile.classes.bad]\nescalate_to = "ghost"\n',
         "escalates to unknown profile")
    load('[profile]\ndefault = "ghost"\n', "not a configured profile")
    load(CAP.replace("max_escalations = 1", "max_escalations = -1"),
         "must be >= 0")
    load(CAP + '\n[profile.classes.badstage]\nbogus_stage = ["cheap"]\n',
         "unknown key")


# -- mechanical enforcement --------------------------------------------------

def t_claim_prefers_profile_order(tmp):
    f, c = ctl(tmp)
    add(c, "A", profile="standard")
    out = claim(c, "A")
    # profile preference (cheap first) overrides role declaration order
    assert out.result["model"] == "cheap", out.result
    add(c, "B", profile="deep")
    out = claim(c, "B")
    assert out.result["model"] == "strong", out.result
    add(c, "D", profile="deeper")
    out = claim(c, "D")
    assert out.result["model"] == "frontier", out.result


def t_claim_refuses_out_of_profile_model(tmp):
    f, c = ctl(tmp)
    add(c, "A", profile="standard")
    reject(lambda: c.claim("cl", "A", worker="w", actor=IMPL,
                           model_id="frontier"),
           "refusing rather than silently switching")
    add(c, "B", profile="deep")
    reject(lambda: c.claim("cl2", "B", worker="w", actor=IMPL,
                           model_id="cheap"),
           "not eligible for ticket B under execution profile")


def t_no_downgrade_when_profile_models_unusable(tmp):
    # provider q down: a "deeper" ticket (frontier only) must hold, while
    # unrelated standard work on provider p continues. No model from outside
    # the profile may be substituted.
    f, c = ctl(tmp, CAP_Q_DOWN)
    add(c, "HIGH", profile="deeper")
    reject(lambda: claim(c, "HIGH"), "under execution profile 'deeper'")
    t = c.state().get("HIGH")
    assert t.status == "proposed" and t.model is None, t.status
    add(c, "STD", profile="standard")
    out = claim(c, "STD")
    assert out.result["model"] in ("cheap", "strong"), out.result
    # infrastructure loss must not journal any escalation
    for e in Journal(f.events_dir).read():
        assert not (e.payload or {}).get("escalation"), e.type


def t_review_and_approve_stages_enforced(tmp):
    f, c = ctl(tmp)
    add(c, "A", profile="standard")
    impl_model = to_review(c=c, tid="A")
    assert impl_model == "cheap"
    # reviewer launch on a model outside the ticket's review stage: refused
    reject(lambda: c.worker_start("ws1", "r-A", role="reviewer", ticket="A",
                                  kind="review", model="frontier", actor=REV),
           "not eligible to review")
    # an eligible reviewer launches and judges
    c.worker_start("ws2", "r-A", role="reviewer", ticket="A", kind="review",
                   model="revm", actor=REV)
    # a verdict from an ineligible model is refused even without a launch
    reject(lambda: c.verdict("vd1", "A", reviewer="rx", decision="accept",
                             findings=[], review_of="c1", actor=REV,
                             model_id="frontier"),
           "not eligible to review")
    c.verdict("vd2", "A", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV, model_id="revm")
    # approval stage: standard profile allows only frontier to approve
    reject(lambda: c.approve("ap1", "A", approver="ax", decision="accept",
                             findings=[], review_of="c1", actor=APP,
                             model_id="revm"),
           "not eligible to approve")
    out = c.approve("ap2", "A", approver="a1", decision="accept", findings=[],
                    review_of="c1", actor=APP, model_id="frontier")
    assert out.result["status"] == "merge_ready", out.result


def t_profile_never_bypasses_independence(tmp):
    # standard's review stage is ["revm"] only. If the implementation family
    # clashes with revm, selection must hold — it must NOT reach outside the
    # profile to frontier just to satisfy family separation.
    f, c = ctl(tmp)
    cap = c.capacity
    restricted = cap.profile_eligible("standard", "review",
                                      cap.role_models("reviewer"))
    assert restricted == ["revm"]
    got = fc.select_model(cap, "reviewer", Usage(), differ_families={"rf"},
                           restrict=restricted)
    assert got is None, got


# -- escalation --------------------------------------------------------------

def t_escalation_on_review_reject(tmp):
    f, c = ctl(tmp)
    add(c, "A", profile="standard")
    impl = to_review(c=c, tid="A")
    assert impl == "cheap"
    out = c.verdict("vd", "A", reviewer="r1", decision="reject",
                    findings=["race in claim loop"], review_of="c1",
                    actor=REV, model_id="revm")
    esc = out.result.get("profile_escalated") or {}
    assert esc.get("to") == "deep", out.result
    t = c.state().get("A")
    assert t.profile == "standard" and t.profile_active == "deep", t.profile
    assert t.escalations == 1
    assert "review-reject" in t.escalation_reason and "race" in t.escalation_reason
    # the journalled reject carries the escalation with its reason
    rec = [e for e in Journal(f.events_dir).read()
           if e.type == "verdict.record"][-1]
    assert rec.payload["escalation"]["to"] == "deep", rec.payload
    assert rec.payload["escalation"]["cause"] == "review-reject"
    # rework runs on the escalated profile's preference
    out = c.claim("cl2", "A", worker="w-A2", actor=IMPL)
    assert out.result["model"] == "strong", out.result


def t_escalation_bounded_and_opt_in(tmp):
    f, c = ctl(tmp)
    # deep -> deeper is configured but the lifetime bound is 1: a second
    # substantive reject must not escalate past deep.
    add(c, "A", profile="standard")
    to_review(c=c, tid="A")
    c.verdict("vd1", "A", reviewer="r1", decision="reject", findings=["bad"],
              review_of="c1", actor=REV, model_id="revm")
    out = c.claim("cl2", "A", worker="w2", actor=IMPL)
    submit(c, "A", "w2", out.result["lease_epoch"], commit="c2")
    c.verdict("vd2", "A", reviewer="r2", decision="reject", findings=["still"],
              review_of="c2", actor=REV, model_id="frontier")
    t = c.state().get("A")
    assert t.escalations == 1 and t.profile_active == "deep", t.escalations
    # opt-in: a profile without escalate_to never escalates
    add(c, "F", profile="flat")
    out = c.claim("clF", "F", worker="wF", actor=IMPL)
    assert out.result["model"] == "cheap"
    submit(c, "F", "wF", out.result["lease_epoch"])
    c.verdict("vdF", "F", reviewer="r1", decision="reject", findings=["meh"],
              review_of="c1", actor=REV, model_id="revm")
    t = c.state().get("F")
    assert t.escalations == 0 and t.profile_active == "", t.escalations


def t_approval_reject_and_substantive_fail_escalate(tmp):
    f, c = ctl(tmp)
    add(c, "A", profile="standard")
    to_review(c=c, tid="A")
    c.verdict("vd", "A", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV, model_id="revm")
    out = c.approve("ap", "A", approver="a1", decision="reject",
                    findings=["integration risk"], review_of="c1", actor=APP,
                    model_id="frontier")
    assert (out.result.get("profile_escalated") or {}).get("to") == "deep"
    t = c.state().get("A")
    assert t.profile_active == "deep" and t.escalations == 1
    assert "approval-reject" in t.escalation_reason
    # work-product attempt failures escalate; plain failures do not
    add(c, "B", profile="standard")
    out = c.claim("clB", "B", worker="wB", actor=IMPL)
    c.attempt_fail("afB", "B", worker="wB", lease_epoch=out.result["lease_epoch"],
                   reason="agent produced no changes", actor=IMPL,
                   substantive=True)
    assert c.state().get("B").profile_active == "deep"
    add(c, "C", profile="standard")
    out = c.claim("clC", "C", worker="wC", actor=IMPL)
    c.attempt_fail("afC", "C", worker="wC", lease_epoch=out.result["lease_epoch"],
                   reason="simulated failure", actor=IMPL)
    assert c.state().get("C").profile_active == ""
    assert c.state().get("C").escalations == 0


def t_escalation_is_non_preemptive(tmp):
    f, c = ctl(tmp)
    add(c, "BUSY", profile="standard")
    out = c.claim("clBusy", "BUSY", worker="wBusy", actor=IMPL)
    before = c.state().get("BUSY")
    assert before.model == "cheap" and before.status == "implementing"
    epoch = before.lease_epoch
    add(c, "A", profile="standard")
    to_review(c=c, tid="A")
    c.verdict("vd", "A", reviewer="r1", decision="reject", findings=["bad"],
              review_of="c1", actor=REV, model_id="revm")
    after = c.state().get("BUSY")
    assert after.model == "cheap" and after.lease_epoch == epoch, after.model
    assert after.status == "implementing" and after.leased_to == "wBusy"


# -- maintainer amendment ----------------------------------------------------

def t_set_profile_prospective_and_supersedes(tmp):
    f, c = ctl(tmp)
    add(c, "A", profile="standard")
    out = c.claim("cl", "A", worker="w", actor=IMPL, session="s-A")
    before = c.state().get("A")
    assert before.model == "cheap"
    # a profile-only amendment routes through ticket.profile, fences nothing
    c.amend_ticket("am", "A", profile="deep", actor=MAINT)
    t = c.state().get("A")
    assert t.status == "implementing" and t.lease_epoch == before.lease_epoch
    assert t.model == "cheap" and t.leased_to == before.leased_to
    assert "s-A" in c.state().reservations
    assert t.profile == "deep" and t.profile_active == ""
    kinds = [e.type for e in Journal(f.events_dir).read()]
    assert kinds.count("ticket.profile") == 1, kinds
    # maintainer declaration supersedes an automatic escalation
    c.set_profile("sp2", "A", profile="flat", actor=MAINT)
    t = c.state().get("A")
    assert t.profile == "flat" and t.profile_active == ""
    reject(lambda: c.set_profile("sp3", "A", profile="ghost", actor=MAINT),
           "unknown execution profile")


# -- surfaces ------------------------------------------------------------------

def t_surfaces_expose_profiles(tmp):
    f, c = ctl(tmp)
    add(c, "A", profile="standard")
    to_review(c=c, tid="A")
    c.verdict("vd", "A", reviewer="r1", decision="reject", findings=["race"],
              review_of="c1", actor=REV, model_id="revm")
    st = c.state()
    projections.render(f, st, capacity=c.capacity)
    board = f.board_path.read_text()
    assert "profile standard->deep (1)" in board, board
    md = (f.tickets_dir / "A.md").read_text()
    assert 'profile: "standard"' in md, md
    assert 'profile_effective: "deep"' in md, md
    assert "escalations: 1" in md, md
    assert "review-reject" in md, md
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert fcli.cmd_status(f, SimpleNamespace()) == 0
    status = json.loads(buf.getvalue())
    entry = {r["id"]: r for r in status["priorities"]["tickets"]}["A"]
    assert entry["profile"] == "standard", entry
    assert entry["profile_effective"] == "deep", entry
    assert entry["escalations"] == 1, entry
    prof = status["profiles"]
    assert prof["default"] == "standard", prof
    assert "deep" in prof["configured"], prof
    assert prof["max_escalations"] == 1, prof
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert cli.cmd_ticket_show(f, SimpleNamespace(id="A")) == 0
    shown = json.loads(buf.getvalue())
    assert shown["profile"] == "standard", shown
    assert shown["profile_effective"] == "deep", shown


def t_cli_ticket_profile_command(tmp):
    f, c = ctl(tmp)
    add(c, "A")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert cli.cmd_ticket_profile(
            f, SimpleNamespace(id="A", profile="deep", op_id=None)) == 0
    assert c.state().get("A").profile == "deep"


# -- planner --------------------------------------------------------------------

def t_planner_prompt_and_plan_apply(tmp):
    prompt = _build_planner_prompt(
        "SPEC", ["implementer"], "", {"normal": 0}, "normal",
        {"standard": {"implementation": ["cheap"], "escalate_to": "deep"},
         "deep": {"implementation": ["frontier"]}}, "standard")
    assert '"profile":"standard"' in prompt.replace(" ", ""), prompt[:400]
    assert "cheap" in prompt and "escalates to deep" in prompt
    assert "technical complexity, correctness" in prompt
    f, c = ctl(tmp)
    out = c.propose("pp", adds=[
        {"id": "P1", "title": "hard part", "role": "implementer",
         "question": "Q?", "acceptance": "true", "files": ["src/p1.py"],
         "deps": [], "profile": "deep"},
        {"id": "P2", "title": "routine", "role": "implementer",
         "question": "Q?", "acceptance": "true", "files": ["src/p2.py"],
         "deps": []},
    ], amends=[], actor=MAINT)
    assert out.result["added"] == ["P1", "P2"], out.result
    assert c.state().get("P1").profile == "deep"
    assert c.state().get("P2").profile == "standard"
    reject(lambda: c.propose("pp2", adds=[
        {"id": "P3", "title": "x", "role": "implementer", "question": "Q?",
         "acceptance": "true", "files": ["src/p3.py"], "deps": [],
         "profile": "ghost"}], amends=[], actor=MAINT),
        "unknown execution profile")
    # planner amendments carry profiles too
    c.propose("pp3", adds=[], amends=[{"id": "P2", "profile": "flat"}],
              actor=MAINT)
    assert c.state().get("P2").profile == "flat"


def t_legacy_journals_replay(tmp):
    # a journal written before profiles (no profile key) still replays and
    # selects via the role list under the implicit unrestricted standard
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    c = fleet_install(Controller(f))
    c.add_ticket("a1", "L", title="legacy", role="implementer", question="Q?",
                 acceptance="true", files=["src/l.py"], deps=[], actor=MAINT)
    from codic import model
    st = model.replay(Journal(f.events_dir).read())
    assert st.get("L").profile == "standard"  # canonicalised at add
    out = claim(c, "L")
    assert out.result["model"] == "cheap"


def main():
    tests = [
        ("profile config, default and fail-closed names", t_config_and_default),
        ("profile config validation fails closed", t_config_fails_closed),
        ("claim prefers profile order per profile", t_claim_prefers_profile_order),
        ("claim refuses out-of-profile models", t_claim_refuses_out_of_profile_model),
        ("unusable profile models hold; no silent downgrade", t_no_downgrade_when_profile_models_unusable),
        ("review and approval stages enforce profiles", t_review_and_approve_stages_enforced),
        ("profiles never bypass independence", t_profile_never_bypasses_independence),
        ("review reject escalates with journalled reason", t_escalation_on_review_reject),
        ("escalation bounded and opt-in", t_escalation_bounded_and_opt_in),
        ("approval reject and substantive failures escalate", t_approval_reject_and_substantive_fail_escalate),
        ("escalation never preempts active work", t_escalation_is_non_preemptive),
        ("maintainer amendment is prospective and supersedes", t_set_profile_prospective_and_supersedes),
        ("board, ticket files, status and show expose profiles", t_surfaces_expose_profiles),
        ("codic ticket profile command", t_cli_ticket_profile_command),
        ("planner assigns profiles; unknown names refused", t_planner_prompt_and_plan_apply),
        ("legacy journals replay under profiles", t_legacy_journals_replay),
    ]
    for name, fn in tests:
        check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        for fmsg in FAILURES:
            print(f"  - {fmsg}")
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
