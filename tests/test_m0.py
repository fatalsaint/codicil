#!/usr/bin/env python3
"""M0 transactional-core proof for Codicil V2.

Run: python3 tests/test_m0.py
No network, no LLM, no database. Deterministic mock workers drive the real
controller and the real CLI. Every required property is asserted: competing
claims, dependency eligibility, lease fencing, idempotency (retry vs new
execution), rejection/requeue, deterministic replay, crash recovery, restart,
lease reconciliation, mechanical-law fail-closed, projection drift, admission
control, and concurrent claims under the single-writer lock.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import contracts, eligibility, laws, model  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.events import Event, EventError, make  # noqa: E402
from codic.journal import Journal, JournalError  # noqa: E402
from codic.paths import Codic  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m0-"))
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


def new_codic(tmp: Path) -> Codic:
    f = Codic(tmp / ".codic")
    f.ensure()
    return f


def add(c: Controller, tid, deps=(), role="implementer", prio=0):
    return c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role=role,
                        question=f"Q{tid}?", acceptance="true", files=["a.py"],
                        deps=list(deps), priority=prio, actor=MAINT)


def full_cycle(c: Controller, tid, worker="w1", reviewer="r1", approver="a1"):
    cl = c.claim(f"c-{tid}", tid, worker=worker, actor={"role": "implementer", "id": worker})
    ep = cl.result["lease_epoch"]
    c.submit(f"s-{tid}", tid, worker=worker, lease_epoch=ep, commit=f"commit-{tid}",
             evidence=f"ev-{tid}", actor={"role": "implementer", "id": worker})
    c.verdict(f"v-{tid}", tid, reviewer=reviewer, decision="accept", findings=[],
              review_of=f"commit-{tid}", actor={"role": "reviewer", "id": reviewer})
    c.approve(f"ap-{tid}", tid, approver=approver, decision="accept", findings=[],
              review_of=f"commit-{tid}", actor={"role": "approver", "id": approver})
    c.merge_start(f"ms-{tid}", tid, actor=MAINT)
    c.merge_complete(f"mc-{tid}", tid, merge_commit=f"merge-{tid}", actor=MAINT)


# -- happy path ------------------------------------------------------------
def t_happy(tmp):
    c = Controller(new_codic(tmp))
    add(c, "1")
    full_cycle(c, "1")
    t = c.state().get("1")
    assert t.status == "done" and t.commit == "commit-1", t.status


# -- dependency eligibility ------------------------------------------------
def t_dependency(tmp):
    c = Controller(new_codic(tmp))
    add(c, "1")
    add(c, "2", deps=["1"])
    assert eligibility.claimable(c.state()) == [c.state().get("1")], "only dep is ready"
    try:
        c.claim("c2", "2", worker="w1", actor=MAINT)
        raise AssertionError("claim of blocked ticket should be refused")
    except Rejection as e:
        assert "blocked on 1" in str(e), str(e)
    full_cycle(c, "1")
    assert [t.id for t in eligibility.claimable(c.state())] == ["2"], "2 ready after 1 done"


# -- competing claims ------------------------------------------------------
def t_competing_claims(tmp):
    c = Controller(new_codic(tmp))
    add(c, "1")
    a = c.claim("cA", "1", worker="wA", actor=MAINT)
    assert a.result["lease_epoch"] == 1
    try:
        c.claim("cB", "1", worker="wB", actor=MAINT)
        raise AssertionError("second claim should be refused")
    except Rejection as e:
        assert "implementing" in str(e), str(e)
    assert c.state().get("1").leased_to == "wA"


# -- lease fencing / stale submission -------------------------------------
def t_fencing(tmp):
    c = Controller(new_codic(tmp))
    add(c, "1")
    c.claim("c1", "1", worker="w1", actor=MAINT)          # epoch 1
    c.requeue("rq", "1", reason="replan", actor=MAINT)    # epoch 2
    c.claim("c2", "1", worker="w2", actor=MAINT)          # epoch 3, leased to w2
    assert c.state().get("1").lease_epoch == 3
    try:
        c.submit("s-old", "1", worker="w1", lease_epoch=1, commit="x", evidence="e", actor=MAINT)
        raise AssertionError("stale-epoch submit should be refused")
    except Rejection as e:
        assert "stale lease" in str(e), str(e)
    # current epoch but wrong worker is refused too
    try:
        c.submit("s-wrong", "1", worker="w1", lease_epoch=3, commit="x", evidence="e", actor=MAINT)
        raise AssertionError("wrong-worker submit should be refused")
    except Rejection as e:
        assert "leased to" in str(e), str(e)


# -- idempotency: retry of intent vs new execution ------------------------
def t_idempotency(tmp):
    c = Controller(new_codic(tmp))
    add(c, "1")
    first = c.claim("same-op", "1", worker="w1", actor=MAINT)
    retry = c.claim("same-op", "1", worker="w1", actor=MAINT)   # retry of the same intent
    assert retry.deduped and retry.result == first.result, "retry must dedupe"
    assert c.state().get("1").attempts == 1, "retry must not double-count an attempt"
    assert len(Journal((new_codic(tmp)).events_dir).read()) == len(c.journal.read())
    # a genuinely new execution (new op_id) after requeue is a new attempt
    c.requeue("rq", "1", reason="again", actor=MAINT)
    second = c.claim("new-op", "1", worker="w1", actor=MAINT)
    assert not second.deduped and second.result["attempts"] == 2, "new op is a new attempt"


# -- rejection / requeue ---------------------------------------------------
def t_reject_requeue(tmp):
    c = Controller(new_codic(tmp))
    add(c, "1")
    c.claim("c1", "1", worker="w1", actor=MAINT)
    c.submit("s1", "1", worker="w1", lease_epoch=1, commit="c1", evidence="e", actor=MAINT)
    c.verdict("v1", "1", reviewer="r1", decision="reject",
              findings=["missing test"], review_of="c1", actor=MAINT)
    t = c.state().get("1")
    assert t.status == "proposed", t.projection()
    assert "missing test" in t.findings, t.findings
    assert any(isinstance(f, dict) and f.get("rejected_commit") == "c1"
               for f in t.findings), t.findings
    assert t.lease_epoch == 2, "reject must fence the rejected attempt"
    # the rejected worker cannot resubmit on the old epoch
    try:
        c.submit("s2", "1", worker="w1", lease_epoch=1, commit="c2", evidence="e", actor=MAINT)
        raise AssertionError("rejected worker resubmit should be refused")
    except Rejection:
        pass


# -- verdict bound to exact commit ----------------------------------------
def t_verdict_binding(tmp):
    c = Controller(new_codic(tmp))
    add(c, "1")
    c.claim("c1", "1", worker="w1", actor=MAINT)
    c.submit("s1", "1", worker="w1", lease_epoch=1, commit="abc", evidence="e", actor=MAINT)
    try:
        c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
                  review_of="different", actor=MAINT)
        raise AssertionError("verdict on wrong commit should be refused")
    except Rejection as e:
        assert "bound to" in str(e), str(e)


# -- deterministic replay + reducer uses recorded time --------------------
def t_deterministic_replay(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1"); add(c, "2", deps=["1"])
    full_cycle(c, "1")
    events = Journal(f.events_dir).read()
    s1 = model.replay(events)
    s2 = model.replay(events)
    assert _dump(s1) == _dump(s2), "replay must be deterministic"
    # reducer consumes recorded time, not the clock
    ev = make("ticket.add", op_id="x", actor=MAINT, ticket="9",
              payload={"contract": {"question": "q", "acceptance": "a", "files": [], "role": "r"},
                       "title": "t", "role": "r"}, at="2001-02-03T04:05:06Z", seq=1)
    st = model.replay([ev])
    assert st.get("9").created_at == "2001-02-03T04:05:06Z", "reducer must use recorded at"


def _dump(state: model.State) -> str:
    return json.dumps({"tickets": {k: t.projection() for k, t in state.tickets.items()},
                       "law": state.law_rev, "admission": state.admission,
                       "seq": state.seq, "ops": state.op_results}, sort_keys=True)


# -- restart recovery ------------------------------------------------------
def t_restart(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1"); full_cycle(c, "1")
    before = _dump(c.state())
    # a brand-new controller (simulating a process restart) reads the same truth
    after = _dump(Controller(f).state())
    assert before == after, "restart must reconstruct identical state from the journal"


# -- crash recovery: durable append exactly-once + gap detection ----------
def t_crash_recovery(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1")
    evs = c.journal.read()
    path = f.events_dir / f"{evs[0].seq:010d}.json"
    data = path.read_bytes()
    # re-committing the same seq must not overwrite (returns False)
    from codic import fs
    assert fs.durable_append(path, b"CORRUPT") is False, "committed event must not be overwritten"
    assert path.read_bytes() == data, "committed bytes must be unchanged"
    # an orphan temp file is invisible to replay
    (f.events_dir / ".0000000001.json.999.1.tmp").write_text("garbage")
    assert len(c.journal.read()) == 1, "orphan temp must be ignored"
    # a gap in the sequence fails closed
    (f.events_dir / "0000000003.json").write_text("{}\n")
    try:
        c.journal.read()
        raise AssertionError("journal gap should fail closed")
    except JournalError as e:
        assert "gap" in str(e), str(e)


# -- lease reconciliation (restart-safe, idempotent) ----------------------
def t_reconcile(tmp):
    f = new_codic(tmp)
    c = Controller(f, lease_ttl_secs=60)
    add(c, "1")
    c.claim("c1", "1", worker="w1", actor=MAINT)
    future = "2999-01-01T00:00:00Z"
    r1 = c.reconcile(now=future)
    assert r1["expired_leases"] == ["1"], r1
    assert c.state().get("1").status == "proposed"
    r2 = c.reconcile(now=future)   # idempotent: nothing new to expire
    assert r2["expired_leases"] == [], r2


# -- mechanical law fail-closed -------------------------------------------
def t_law_fail_closed(tmp):
    f = new_codic(tmp)
    (f.laws_dir / "max.md").write_text(
        "---\nid: MAX-001\nrevision: 1\nkind: mechanical\nenforcement: max_attempts 2\n---\n"
        "At most two attempts.\n")
    c = Controller(f)
    add(c, "1")
    full_cycle(c, "1", worker="w1")          # attempt 1 -> done via merge
    # max_attempts bounds UNSUCCESSFUL repairs, not lifetime dispatches
    add(c, "2")
    o = c.claim("a", "2", worker="w1", actor=MAINT)
    c.attempt_fail("b", "2", worker="w1", lease_epoch=o.result["lease_epoch"],
                   reason="x", actor=MAINT)          # repair 1
    o = c.claim("c", "2", worker="w1", actor=MAINT)
    c.attempt_fail("d", "2", worker="w1", lease_epoch=o.result["lease_epoch"],
                   reason="x", actor=MAINT)          # repair 2
    try:
        c.claim("e", "2", worker="w1", actor=MAINT)  # repairs=2 at cap -> refused
        raise AssertionError("claim over max_attempts should fail closed")
    except Rejection as e:
        assert "max_attempts" in str(e), str(e)
    # a maintainer requeue is NOT an unsuccessful repair: it never consumes the
    # repair budget, so a fresh ticket survives many requeues
    add(c, "3")
    for i in range(5):
        o = c.claim(f"c3-{i}", "3", worker="w1", actor=MAINT)
        c.requeue(f"r3-{i}", "3", reason="maintainer reprioritized", actor=MAINT)
    # an unsupported enforcement rule is refused at load
    (f.laws_dir / "bad.md").write_text(
        "---\nid: BAD-001\nrevision: 1\nkind: mechanical\nenforcement: quantum_tunage 5\n---\nx\n")
    try:
        laws.load(f.laws_dir)
        raise AssertionError("unknown enforcement rule must fail closed")
    except laws.LawError as e:
        assert "unsupported enforcement rule" in str(e), str(e)


# -- admission control -----------------------------------------------------
def t_admission(tmp):
    c = Controller(new_codic(tmp))
    add(c, "1")
    c.fleet_control("p", admission="paused", actor=MAINT)
    try:
        c.claim("c1", "1", worker="w1", actor=MAINT)
        raise AssertionError("claim while paused should be refused")
    except Rejection as e:
        assert "paused" in str(e), str(e)
    c.fleet_control("s", admission="running", actor=MAINT)
    assert c.claim("c2", "1", worker="w1", actor=MAINT).result["lease_epoch"] == 1


# -- projection drift detection -------------------------------------------
def t_projection_drift(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1")
    from codic import projections
    projections.render(f, c.state())
    f.board_path.write_text("I edited the generated board\n")
    drift = projections.verify(f, c.state())
    assert any("BOARD.md" in d for d in drift), drift


# -- event schema rejects the unknown -------------------------------------
def t_schema(tmp):
    try:
        make("ticket.unknown", op_id="x", actor=MAINT, ticket="1", payload={}, at="t")
        raise AssertionError("unknown event type must be rejected")
    except EventError:
        pass
    try:
        make("ticket.claim", op_id="x", actor=MAINT, ticket="1",
             payload={"worker": "w", "lease_epoch": 1, "contract_digest": "d",
                      "law_rev": 0, "surprise": 1}, at="t")
        raise AssertionError("unknown payload field must be rejected")
    except EventError:
        pass


# -- concurrent claims under the real lock (subprocesses) -----------------
def t_concurrent_claims(tmp):
    f = new_codic(tmp)
    Controller(f)  # ensure dirs
    subprocess.run([sys.executable, str(REPO / "bin/codic"), "--codic", str(f.root),
                    "ticket", "add", "1", "--title", "race", "--role", "implementer",
                    "--question", "Q?", "--accept", "true"], check=True,
                   capture_output=True)
    procs = [subprocess.Popen(
        [sys.executable, str(REPO / "bin/codic"), "--codic", str(f.root),
         "claim", "1", "--worker", f"w{i}"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(5)]
    results = [p.communicate() for p in procs]
    wins = sum(p.returncode == 0 for p in procs)
    assert wins == 1, f"exactly one claim must win, got {wins}: {[r[1] for r in results]}"
    leased = Controller(f).state().get("1").leased_to
    assert leased and leased.startswith("w"), leased


# -- end-to-end via the CLI (disposable project, no LLM) ------------------
def t_cli_end_to_end(tmp):
    f = new_codic(tmp)

    def codic(*args, expect=0):
        r = subprocess.run([sys.executable, str(REPO / "bin/codic"), "--codic", str(f.root), *args],
                           capture_output=True, text=True)
        assert r.returncode == expect, f"{args} -> {r.returncode}\n{r.stdout}\n{r.stderr}"
        return r

    codic("ticket", "add", "1", "--title", "base", "--role", "implementer",
          "--question", "Q1?", "--accept", "true")
    codic("ticket", "add", "2", "--title", "dep", "--role", "implementer",
          "--question", "Q2?", "--accept", "true", "--blocked-by", "1")
    # 2 is blocked; claim refuses
    codic("claim", "2", "--worker", "w1", expect=1)
    # drive 1 to done
    out = json.loads(codic("claim", "1", "--worker", "w1").stdout)
    ep = out["lease_epoch"]
    codic("submit", "1", "--worker", "w1", "--epoch", str(ep), "--commit", "c1", "--evidence", "e1")
    codic("verdict", "1", "accept", "--reviewer", "r1", "--commit", "c1")
    codic("approve", "1", "accept", "--approver", "a1", "--commit", "c1")
    # Integration is controller-only; there is no manual CLI merge.
    c = Controller(f)
    c.merge_start("ms-1", "1", actor=MAINT)
    c.merge_complete("mc-1", "1", merge_commit="merge-1", actor=MAINT)
    # now 2 is ready; claim it with a stable intent id
    out = json.loads(codic("claim", "2", "--worker", "w2", "--op-id", "n2").stdout)
    assert out["ticket"] == "2" and out["op"] == "committed", out
    # retrying the same intent id returns the prior result, no new transition,
    # even though the ticket is now implementing (dedupe precedes eligibility)
    dup = json.loads(codic("claim", "2", "--worker", "w2", "--op-id", "n2").stdout)
    assert dup["op"].startswith("duplicate") and dup["ticket"] == "2", dup
    st = json.loads(codic("status").stdout)
    assert st["counts"].get("implementing") == 1, st


def main() -> int:
    print("[M0] Codicil V2 transactional core")
    for name, fn in sorted(globals().items()):
        if name.startswith("t_") and callable(fn):
            check(name[2:].replace("_", " "), fn)
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
