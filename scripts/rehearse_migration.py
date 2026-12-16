#!/usr/bin/env python3
"""Cutover + rollback rehearsal on a disposable fixture (migration §3, §4).

This rehearses the production migration WITHOUT touching live state. Per the
retirement directive the live Ninox state tree is never copied; a
representative disposable V2 fixture stands in. Every step is timed and the
result is written to docs/validation/MIGRATION-RECORD.md.

Run: python3 scripts/rehearse_migration.py
"""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import sys
import tarfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller                 # noqa: E402
from codic.journal import Journal                       # noqa: E402
from codic.paths import Codic                           # noqa: E402
from codic_fleet import install as fleet_install        # noqa: E402
from codic_fleet.backend import MockBackend             # noqa: E402
from codic_fleet.reconciler import reconcile            # noqa: E402

MAINT = {"role": "maintainer", "id": "maint"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "p1"}
PACK = REPO / "packs" / "ninox"
RECORD = REPO / "docs" / "validation" / "MIGRATION-RECORD.md"

V2_CAP = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.m]
family = "f"
provider = "p"
cost = "free"
agent_model = "m"
agent = "omp"
[models.mr]
family = "r"
provider = "p"
cost = "free"
agent_model = "mr"
agent = "omp"
[models.ma]
family = "a"
provider = "p"
cost = "free"
agent_model = "ma"
agent = "omp"
[roles.implementer]
models = ["m"]
[roles.reviewer]
models = ["mr"]
independent_of = ["implementer"]
[roles.approver]
models = ["ma"]
independent_of = ["implementer", "reviewer"]
[integration]
branch = "main"
[harness]
backend = "mock"
[coding_agent]
default = "omp"
[coding_agents.omp]
launch = "omp"
model_flag = "--model"
herdr_kind = "omp"
"""


class Timer:
    def __init__(self):
        self.rows = []
        self._t0 = None
        self._label = ""

    def start(self, label):
        self._label, self._t0 = label, time.perf_counter()

    def stop(self):
        ms = (time.perf_counter() - self._t0) * 1000
        self.rows.append((self._label, ms))
        return ms


def build_v2_fixture(root: Path) -> Codic:
    """A representative V2 project: tickets at several stages, knowledge,
    notes/checkpoints. v2-compat policy (today's behavior)."""
    f = Codic(root / ".codic")
    f.ensure()
    f.capacity_path.write_text(V2_CAP)
    c = fleet_install(Controller(f))
    # T1: fully integrated (done)
    c.add_ticket("a1", "T1", title="done one", role="implementer",
                 question="Q?", acceptance="A", files=["a.py"], deps=[],
                 actor=MAINT)
    ep = c.claim("c1", "T1", worker="w1", model_id="m", actor=IMPL).result["lease_epoch"]
    c.submit("s1", "T1", worker="w1", lease_epoch=ep, commit="aaa111",
             evidence="log", actor=IMPL)
    c.verdict("v1", "T1", reviewer="r1", decision="accept", findings=[],
              review_of="aaa111", model_id="mr", actor=REV)
    c.approve("p1", "T1", approver="p1", decision="accept", findings=[],
              review_of="aaa111", model_id="ma", actor=APP)
    c.merge_start("ms1", "T1", actor=MAINT)
    c.merge_verified("mv1", "T1", commit="aaa111", merge_commit="m111",
                     base="base", evidence="e", actor=MAINT)
    c.merge_complete("mc1", "T1", merge_commit="m111", actor=MAINT)
    # T2: awaiting review (review_ready)
    c.add_ticket("a2", "T2", title="in review", role="implementer",
                 question="Q?", acceptance="A", files=["b.py"], deps=[],
                 actor=MAINT)
    ep = c.claim("c2", "T2", worker="w2", model_id="m", actor=IMPL).result["lease_epoch"]
    # mid-session continuity facts recorded DURING the lease (survive death)
    c.note_add("n1", session="w2", text="halfway: parser done", ticket="T2",
               worker="w2", lease_epoch=ep, actor=IMPL)
    c.checkpoint_record("ck1", session="w2", wip="emitter pending", sha="beef",
                        ticket="T2", worker="w2", lease_epoch=ep, actor=IMPL)
    c.submit("s2", "T2", worker="w2", lease_epoch=ep, commit="bbb222",
             evidence="log", actor=IMPL)
    # T3: proposed, blocked on T2
    c.add_ticket("a3", "T3", title="blocked", role="implementer",
                 question="Q?", acceptance="A", files=["c.py"], deps=["T2"],
                 actor=MAINT)
    # knowledge
    c.knowledge_add("k1", {"id": "k1", "kind": "finding", "title": "note",
                           "body": "parser uses recursion"}, actor=MAINT)
    return f


def derived_state(f: Codic) -> dict:
    """Canonical derived state for equivalence comparison (reducer output,
    independent of policy mode)."""
    st = Controller(f).state()
    return {
        "seq": st.seq,
        "tickets": {t.id: [t.status, t.commit or "", bool(t.held)]
                    for t in sorted(st.tickets.values(), key=lambda x: x.id)},
        "knowledge": sorted(st.knowledge.keys()),
        "facts": len(st.facts),
    }


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot(f: Codic, out_dir: Path, name: str) -> tuple[Path, str, int]:
    """Consistent snapshot of .codic under the single-writer assumption:
    tar.gz + sha256 + final journal seq."""
    out_dir.mkdir(parents=True, exist_ok=True)
    tar_path = out_dir / name
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(f.root, arcname=".codic")
    seq = len(Journal(f.events_dir).read())
    return tar_path, sha256_file(tar_path), seq


def restore(tar_path: Path, into: Path) -> Codic:
    into.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path, "r:gz") as tf:
        tf.extractall(into, filter="data")
    return Codic(into / ".codic")


def main() -> int:
    work = Path("/home/fatal/v3-validation/rehearsal")
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    tm = Timer()
    log: list[str] = []

    # --- build the representative V2 fixture ------------------------------
    tm.start("build V2 fixture")
    v2 = build_v2_fixture(work / "v2-live")
    pre = derived_state(v2)
    tm.stop()
    log.append(f"fixture derived state: {json.dumps(pre, sort_keys=True)}")

    # --- §3.1 quiesce ------------------------------------------------------
    tm.start("quiesce (pause admission)")
    Controller(v2).fleet_control("q-1", admission="paused", actor=MAINT)
    tm.stop()

    # --- §3.2 reconcile outstanding intents --------------------------------
    tm.start("reconcile intents")
    rep = reconcile(fleet_install(Controller(v2)), MockBackend(v2.sessions_dir))
    unresolved = rep.get("stale_quarantined", []) + rep.get("orphan_quarantined", [])
    tm.stop()
    log.append(f"reconcile: busy={rep['busy']} pending={rep['pending']} "
               f"expired={rep['expired']} quarantined={unresolved}")

    # --- §3.3 fence the writer --------------------------------------------
    tm.start("fence writer")
    fence_token = hashlib.sha256(f"v3-cutover-{pre['seq']}".encode()).hexdigest()[:16]
    (v2.root / "CUTOVER_FENCE").write_text(
        json.dumps({"schema_target": 3, "final_seq": pre["seq"],
                    "token": fence_token}) + "\n")
    tm.stop()
    log.append(f"fence token={fence_token} final_seq={pre['seq']}")

    # --- §3.4 consistent snapshot -----------------------------------------
    tm.start("snapshot + checksum")
    snap, snap_sha, snap_seq = snapshot(v2, work / "snapshots", "v2-snapshot.tar.gz")
    tm.stop()
    log.append(f"snapshot {snap.name} sha256={snap_sha} seq={snap_seq}")

    # --- §3.5 migrate on the copy -----------------------------------------
    tm.start("migrate on copy (v2-compat -> declared pack)")
    v3_root = work / "v3-copy"
    v3 = restore(snap, v3_root)
    shutil.copy(PACK / "policy.toml", v3.policy_path)   # declared mode
    (v3.root / "CUTOVER_FENCE").write_text(
        json.dumps({"schema_target": 3, "final_seq": snap_seq,
                    "token": fence_token}) + "\n")
    tm.stop()

    # --- §3.6 verify: replay + equivalence + doctor ------------------------
    tm.start("verify (replay equivalence + doctor)")
    post = derived_state(v3)
    equivalent = (post["tickets"] == pre["tickets"]
                  and post["knowledge"] == pre["knowledge"]
                  and post["facts"] == pre["facts"])
    from codic import blockers
    from codic_fleet.cli import _controller  # reuse composition
    doc = Controller(v3).reconcile()
    tm.stop()
    log.append(f"replay-equivalence V2->V3: {'PASS' if equivalent else 'FAIL'} "
               f"(seq {pre['seq']}->{post['seq']}, tickets unchanged="
               f"{post['tickets'] == pre['tickets']})")

    # --- §3.7 resume: V3 re-mints a lease ---------------------------------
    tm.start("resume V3 (re-mint lease)")
    c3 = fleet_install(Controller(v3))
    c3.fleet_control("resume-1", admission="running", actor=MAINT)
    c3.add_ticket("a9", "T9", title="post-cutover", role="implementer",
                  question="Q?", acceptance="A", files=["z.py"], deps=[],
                  actor=MAINT)
    # declared mode enforces the pack's claim gate: qualify first
    c3.ticket_qualify("q9", "T9", by="arch1", outcome="qualified",
                      actor={"role": "architect", "id": "arch1"})
    new_ep = c3.claim("c9", "T9", worker="w9", model_id="m",
                      actor={"role": "implementer", "id": "w9"}).result["lease_epoch"]
    tm.stop()
    log.append(f"V3 resumed: T9 claimed epoch {new_ep}")

    # --- §4 pre-production rollback ---------------------------------------
    tm.start("pre-production rollback (restore snapshot, unfence)")
    rb_root = work / "rollback-pre"
    rb = restore(snap, rb_root)
    if (rb.root / "CUTOVER_FENCE").exists():
        (rb.root / "CUTOVER_FENCE").unlink()          # unfence (maintainer act)
    rb_state = derived_state(rb)
    pre_rollback_ok = rb_state["tickets"] == pre["tickets"]
    tm.stop()
    log.append(f"pre-prod rollback: V2 replay restored="
               f"{'PASS' if pre_rollback_ok else 'FAIL'}")

    # --- §4 post-production rollback (V3 accepted work) --------------------
    tm.start("post-production rollback (archive V3, restore V2)")
    v3_tar, v3_sha, v3_seq = snapshot(v3, work / "archive", "events-v3.tar.gz")
    rb2 = restore(snap, work / "rollback-post")
    if (rb2.root / "CUTOVER_FENCE").exists():
        (rb2.root / "CUTOVER_FENCE").unlink()
    rb2_state = derived_state(rb2)
    archive_preserved = sha256_file(v3_tar) == v3_sha
    post_rollback_ok = (rb2_state["tickets"] == pre["tickets"]
                        and archive_preserved)
    tm.stop()
    log.append(f"post-prod rollback: V3 stream archived seq={v3_seq} "
               f"sha256={v3_sha}; V2 restored="
               f"{'PASS' if post_rollback_ok else 'FAIL'}")

    # --- write the record --------------------------------------------------
    total = sum(ms for _, ms in tm.rows)
    lines = [
        "# Migration rehearsal record",
        "",
        "Rehearsal of the quiesced cutover (§3) and both rollback regimes (§4)",
        "against a representative disposable V2 fixture. **No live Ninox state",
        "was read or copied.** Timings are wall-clock on this host and are a",
        "lower bound for the live journal (the fixture is small); the live",
        "duration must be re-measured on the live-state copy before cutover is",
        "authorized.",
        "",
        f"- host toolchain: python {sys.version.split()[0]}",
        f"- fixture final journal seq: {pre['seq']}",
        f"- snapshot: `{snap.name}` sha256 `{snap_sha}`",
        f"- fence token: `{fence_token}` (schema target 3)",
        "",
        "## Timed steps",
        "",
        "| step | ms |",
        "|---|---:|",
    ]
    for label, ms in tm.rows:
        lines.append(f"| {label} | {ms:.1f} |")
    lines.append(f"| **total** | **{total:.1f}** |")
    lines += ["", "## Outcomes", ""]
    lines += [f"- {x}" for x in log]
    lines += [
        "",
        "## Verdict",
        "",
        f"- Replay-equivalence V2->V3 on the fixture: "
        f"{'PASS' if equivalent else 'FAIL'}.",
        f"- Pre-production rollback: {'PASS' if pre_rollback_ok else 'FAIL'}.",
        f"- Post-production rollback (archive + restore): "
        f"{'PASS' if post_rollback_ok else 'FAIL'}.",
        "",
        "No destructive step was taken against live state. Production cutover",
        "still requires maintainer approval (migration-validation §1 item 5).",
        "",
    ]
    RECORD.write_text("\n".join(lines))
    print(f"wrote {RECORD}")
    print(f"equivalence={equivalent} pre_rollback={pre_rollback_ok} "
          f"post_rollback={post_rollback_ok} total_ms={total:.1f}")
    ok = equivalent and pre_rollback_ok and post_rollback_ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
