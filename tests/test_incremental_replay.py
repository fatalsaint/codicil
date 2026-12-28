#!/usr/bin/env python3
"""Incremental replay cache equivalence (RC20 follow-on prototype).

Controller.state() advances a raw cached replay by applying only new
events, returns deep copies with #290 reconstruction projected on the
copy, and falls back to full validated replay whenever identity is
uncertain. _transact always full-replays under the lock and
invalidates on commit. Equivalence is proven per prefix against a
fresh full replay, including external appends, refused transactions,
returned-view mutation, capacity reload, and corrupt/gapped journals.

Run: python3 -B tests/test_incremental_replay.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic.model as model_mod  # noqa: E402
import codic_fleet  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.journal import JournalError  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.backend import MockBackend  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
FAILURES: list[str] = []

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.free]
family = "f"
provider = "p"
cost = "free"
agent_model = "local/pinned"
depends_on = ["llm"]
[roles.implementer]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
[harness]
device_resource = "gpu0"
lease_ttl_secs = 3600
[resources.llm]
capacity = 4
[resources.gpu0]
exclusive = true
window_scoped = true
drains = ["llm"]
recovery_deadline_secs = 30
[resources.gpu0.hooks]
pre_exec = ["true"]
restore = ["true"]
"""


class ReplayCounter:
    def __init__(self):
        self.n = 0
        self._orig = model_mod.replay

    def __enter__(self):
        counter = self

        def counting(events):
            counter.n += 1
            return counter._orig(events)
        model_mod.replay = counting
        return self

    def __exit__(self, *a):
        model_mod.replay = self._orig


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-inc-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  FAIL {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp: Path, tickets=100):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    codic_fleet.install(c)

    def mkadd(tid):
        return {"id": tid, "title": tid, "role": "implementer",
                "question": "Q?", "acceptance": "true",
                "files": [f"{tid}.py"], "deps": [], "priority": 0}
    for b in range(tickets // 100):
        c.propose(f"bulk-{b}",
                  adds=[mkadd(f"T{b*100+i:04d}") for i in range(100)],
                  amends=[], actor=MAINT)
    return f, c


def assert_parity(c, f):
    cached = c.state()
    fresh = Controller(f).state()
    assert cached.seq == fresh.seq, (cached.seq, fresh.seq)
    assert len(cached.tickets) == len(fresh.tickets)
    for tid, t in cached.tickets.items():
        ft = fresh.tickets[tid]
        assert (t.status, t.contract_digest, t.held) == \
            (ft.status, ft.contract_digest, ft.held), tid
    assert cached.resource_ledger.get("gpu0") == \
        fresh.resource_ledger.get("gpu0")
    assert cached.resource_ledger.get("llm") == \
        fresh.resource_ledger.get("llm")
    return cached


def t_prefix_equivalence(tmp):
    f, c = rig(tmp)
    assert_parity(c, f)
    cl = c.claim("cl-1", "T0000", worker="w-1", actor=IMPL, session="s-1")
    assert_parity(c, f)
    ep = cl.result["lease_epoch"]
    c.submit("su-1", "T0000", worker="w-1", lease_epoch=ep, commit="c1",
             evidence="ev", actor=IMPL)
    assert_parity(c, f)
    c.attempts_clear("clear-1", "T0001", actor=MAINT)
    assert_parity(c, f)
    c2 = Controller(f)
    codic_fleet.install(c2)
    c2.add_ticket("add-EXT", "EXT", title="t", role="implementer",
                  question="Q?", acceptance="true", files=["e.py"], deps=[],
                  actor=MAINT)
    assert_parity(c, f)


def t_unchanged_view_zero_full_replays(tmp):
    f, c = rig(tmp)
    c.state()  # warm
    with ReplayCounter() as counter:
        for _ in range(5):
            c.state()
        assert counter.n == 0, \
            f"unchanged view must not full-replay, got {counter.n}"
    c2 = Controller(f)
    codic_fleet.install(c2)
    c2.add_ticket("add-EXT2", "EXT2", title="t", role="implementer",
                  question="Q?", acceptance="true", files=["e2.py"], deps=[],
                  actor=MAINT)
    with ReplayCounter() as counter:
        st = c.state()
        assert "EXT2" in st.tickets
        assert counter.n == 0, \
            f"incremental advance must not full-replay, got {counter.n}"


def t_returned_mutation_isolated(tmp):
    from codic import resources as res_mod
    f, c = rig(tmp)
    st = c.state()
    st.tickets["T0000"].held = True
    st.tickets["T0000"].status = "done"
    st.tickets |= {"GHOST": st.tickets["T0000"]}
    res_mod.entry(st.resource_ledger, "gpu0")["phase"] = "quarantined"
    again = c.state()
    assert again.tickets["T0000"].held is False
    assert again.tickets["T0000"].status == "proposed"
    assert "GHOST" not in again.tickets
    assert again.resource_ledger.get("gpu0", {}).get("phase") != "quarantined"


def t_transact_invalidates_and_refused_keeps(tmp):
    f, c = rig(tmp)
    c.state()
    c.add_ticket("add-NEW-9", "NEW-9", title="t", role="implementer",
                 question="Q?", acceptance="true", files=["n9.py"], deps=[],
                 actor=MAINT)
    with ReplayCounter() as counter:
        st = c.state()
        assert "NEW-9" in st.tickets
        assert counter.n == 1, \
            f"post-commit rebuild must be exactly one replay, got {counter.n}"
    try:
        c.add_ticket("add-NEW-9-dup", "NEW-9", title="t", role="implementer",
                     question="Q?", acceptance="true", files=["n9.py"],
                     deps=[], actor=MAINT)
        raise AssertionError("duplicate must refuse")
    except Rejection:
        pass
    with ReplayCounter() as counter:
        c.state()
        assert counter.n == 0, "refused transact must leave the cache valid"


def t_corrupt_and_gap_fail_closed(tmp):
    f, c = rig(tmp, tickets=200)
    c.state()  # warm
    events = sorted((f.state / "events").glob("*.json"))[0]
    original = events.read_bytes()
    # truncation: size changes -> fingerprint mismatch -> validated replay raises
    events.write_text("{corrupt")
    try:
        try:
            c.state()
            raise AssertionError("truncated journal must fail closed on read")
        except JournalError:
            pass
        try:
            c.attempts_clear("clear-x", "T0000", actor=MAINT)
            raise AssertionError("truncated journal must fail closed on transact")
        except JournalError:
            pass
    finally:
        events.write_bytes(original)
    # same-size structural corruption: reads may serve the cached view
    # within the fingerprint bound, transact revalidation must raise.
    raw = bytearray(original)
    raw[raw.index(b"{")] ^= 1
    events.write_bytes(bytes(raw))
    try:
        try:
            c.attempts_clear("clear-y", "T0000", actor=MAINT)
            raise AssertionError("same-size corruption must fail closed on transact")
        except JournalError:
            pass
    finally:
        events.write_bytes(original)
    # gap: delete an early file -> count changes -> replay raises
    victim = sorted((f.state / "events").glob("*.json"))[0]
    saved = victim.read_bytes()
    victim.unlink()
    try:
        try:
            c.state()
            raise AssertionError("gapped journal must fail closed")
        except JournalError:
            pass
    finally:
        victim.write_bytes(saved)


def t_capacity_reload_then_reconstruction(tmp):
    f, c = rig(tmp)
    c.add_ticket("add-A", "A", title="a", role="implementer", question="Q?",
                 acceptance="true", files=["A.py"], deps=[],
                 requires_device=True, actor=MAINT)
    cl = c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="w-A")
    ep = cl.result["lease_epoch"]
    c.window_open("wo-A", "A", resource="gpu0", worker="w-A",
                  lease_epoch=ep, actor=IMPL)
    c.resource_resume("resume-llm", "llm", actor=MAINT)
    assert c.state().resource_ledger["llm"].get("drained"), \
        "reconstruction re-marks after resume (#290)"
    c.reload_config()
    with ReplayCounter() as counter:
        st = c.state()
        assert counter.n == 1, "reload must force one rebuild"
    assert st.resource_ledger["llm"].get("drained")


def t_idle_tick_replays_bounded(tmp):
    f, c = rig(tmp)
    c.fleet_control("pause-op", admission="paused", actor=MAINT)
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.tick()  # warm (transacts may journal)
    with ReplayCounter() as counter:
        r.tick()
        assert counter.n <= 1, \
            f"idle tick full replays must be <=1, got {counter.n}"


if __name__ == "__main__":
    for fn in [
        t_prefix_equivalence,
        t_unchanged_view_zero_full_replays,
        t_returned_mutation_isolated,
        t_transact_invalidates_and_refused_keeps,
        t_corrupt_and_gap_fail_closed,
        t_capacity_reload_then_reconstruction,
        t_idle_tick_replays_bounded,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
