"""codic.runner — the lightweight autonomous runner (M1/M2).

A foreground, restart-safe supervisor loop. It is NOT a system daemon, network
service, or database: it is a process the maintainer starts (`codic run`) and
can stop at any time. Each tick takes the single-writer lock only for the
controller transactions it needs, then releases it, so CLI commands and workers
interleave under the same lock. There is exactly one controller implementation
shared by the CLI, the runner, and the workers.

A tick does:
  1. reconcile  — classify external sessions, expire dead leases, release slots
                  of dead review/approval workers, quarantine uncertain ownership.
  2. schedule   — claim dependency-ready tickets (ranked by how much they
                  unblock) and launch a worker for each. The claim reserves a
                  fungible pool slot + resources atomically and pins the model.
  3. dispatch   — launch an independent reviewer for each review_ready ticket,
                  reserving a slot and selecting a model of a different family.

Workers are separate processes that call the CLI; the runner never holds the
lock while they run. Killing and restarting the runner reconciles: usage is
recomputed from the durable reservation ledger, so it never double-launches or
leaks capacity, and never trusts a stray session.
"""
from __future__ import annotations

import errno
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from datetime import datetime, timedelta, timezone

from codic import blockers, contracts, eligibility, fs, laws, model, objectives as obj_mod, planning
from codic import resources as resources_mod
from . import attloop, cache_gc, handoff as handoff_mod, worktree
from . import backend as backend_mod
from .backend import BackendError
from codic.capacity import usage_from
from . import fleet_capacity as fc
from codic.controller import Controller, Rejection, _fmt, _parse
from codic.fs import now_utc, sha256_bytes
from .intents import Intents
from .merge import GitMergeBackend, MockMergeBackend
from .reconciler import reconcile, miss_bump, miss_clear
from .supervisor import Supervisor


def _plus(seconds: int) -> str:
    return _fmt(_parse(now_utc()) + timedelta(seconds=int(seconds)))


def _ticket_resources(t) -> list[str]:
    """Effective resource obligations of a ticket: the claim-pinned
    reservation plus anything the contract declares (#210). A post-claim
    amendment adds contract.resources without touching the denormalized
    t.resources copy, so any stage that launches work on the device must
    read the union - the window lane used to run lane-less exactly
    because only the claim copy was consulted."""
    out = [str(r) for r in (t.resources or [])]
    for r in (t.contract.get("resources") or []):
        if str(r) not in out:
            out.append(str(r))
    return out


def _submission_landed(t, kind: str) -> bool:
    """True when the authoritative journal transition for this stage exists:
    implementer `submit` (ticket left implementing forward), reviewer
    `verdict`, approver `approve`, integrator `accept`/cancel. Stage
    advancement in the ticket state machine IS the submission record; no
    side artifacts are consulted."""
    if t is None:
        return True   # ticket gone: nothing left to reconcile
    if kind == "worker":
        return t.status in ("review_ready", "approval_ready", "merge_ready",
                            "merging", "done")
    if kind == "review":
        return t.status != "review_ready"
    if kind == "approve":
        return t.status != "approval_ready"
    if kind == "acceptance":
        return t.status in ("done", "cancelled")
    if kind == "recover":
        # resolution_submit (-> review_ready) or integration_escalate
        # (-> proposed) is the integrator's submission
        return t.status != "integration_conflict"
    if kind == "scope":
        # ticket.scoped is the architect's submission, bound to the current
        # contract; a maintainer amendment moves the ticket out of scope.
        return (t.status != "proposed"
                or t.scoped_digest == contracts.digest(t.contract))
    return True

IMPL = {"role": "implementer", "id": "runner"}
REV = {"role": "reviewer", "id": "runner"}

# #266: automatic quarantine re-verification backoff, in seconds. A release
# hook that failed on transient contention used to keep a healthy device
# fenced until an operator ran the resume command. The runner re-runs the
# verified restoration on this schedule; after the budget is spent the
# human decision (open since quarantine) remains the only path.
_QUAR_VERIFY_BACKOFF = [60, 120, 300, 600, 1800]
APP = {"role": "approver", "id": "runner"}
MERGE = {"role": "controller", "id": "runner"}
RES = {"role": "supervisor", "id": "runner"}
INTEG = {"role": "integrator", "id": "runner"}
CONT = {"role": "controller", "id": "runner"}
ARCH = {"role": "architect", "id": "runner"}


def _differ_families(cap, role: str, t, delta_family: str = "") -> set[str]:
    """#231: the dispatch-time family exclusion must match the submit-time
    guard (`Controller._check_independence`): exclude the family of each
    party the ROLE's `independent_of` names, nothing else. The hardcoded
    implementer+reviewer union ignored `independent_of` and was
    unsatisfiable with two families (sol work -> qwen review -> no family
    left for the approver: T26 held at approval_ready). An empty
    independent_of excludes nothing, exactly like the submit-time guard.
    #243: a SUBSTANTIVE integration delta adds the DELTA author's family
    (caller-gated by `[pairing] scope`) to the parties the role must differ
    from, at both dispatch and - in the controller - submit time."""
    differ: set[str] = set()
    indep = cap.independent_of(role)
    if "implementer" in indep:
        if t.impl_family:
            differ.add(t.impl_family)
        elif t.impl_model:
            differ.add(fc.family(cap, t.impl_model))
        if delta_family:
            differ.add(delta_family)
    if role == "approver" and "reviewer" in indep and t.review.get("family"):
        differ.add(t.review["family"])
    return differ


# Detached integration child. The runner must not hold its tick on a long
# integration gate, so the same GitMergeBackend verification runs in a
# supervisor-owned process and writes a durable JSON result.
MERGE_CHILD = r"""
import dataclasses, json, sys
from pathlib import Path
from codic_fleet.merge import GitMergeBackend
repo, ticket, commit, target, gates, timeout, out = sys.argv[1:]
try:
    res = GitMergeBackend(Path(repo)).integrate_verified(
        ticket, commit, target, gates=json.loads(gates), timeout=int(timeout))
    data = dataclasses.asdict(res)
except Exception as e:
    data = {"ok": False, "merge_commit": None,
            "reason": f"integration job failed: {e}", "base": "",
            "head_changed": False, "evidence": str(e), "gates": []}
tmp = out + ".tmp"
Path(tmp).write_text(json.dumps(data, sort_keys=True))
Path(tmp).replace(out)
"""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def _tab_label(t, activity: str, note: str = "") -> str:
    """What a herdr tab strip says about its pane: ticket, activity, and
    either the review commit or the ticket title. Tabs are a narrow strip,
    so the label is bounded; herdr caps what it renders anyway."""
    title = re.sub(r"\s+", " ", str(getattr(t, "title", "") or "")).strip()
    s = f"{t.id} {activity}"
    if note:
        s += f" {note}"
    elif title:
        s += f": {title}"
    return s[:58]


def _slug(tid: str) -> str:
    """A Herdr-safe name fragment for a ticket id (names are [a-z][a-z0-9_-]*).
    Numeric ids are unchanged, so existing behaviour is preserved."""
    import re
    s = re.sub(r"[^a-z0-9_-]", "-", str(tid).lower()).strip("-")
    return (s or "t")[:20]


def implementation_base(t, target: str) -> str:
    """A repair attempt continues from the rejected commit so the reviewed
    implementation is present in the clone; a fresh attempt branches from the
    integration target."""
    if int(getattr(t, "repairs", 0) or 0) > 0 and getattr(t, "commit", ""):
        return t.commit
    return target


def read_scope_retries(f) -> dict:
    """Consecutive scope-launch failures per ticket, bound to the contract
    digest (#169, mirroring #158): digest change or `codic attempts clear`
    re-arms. Operational state, never journal truth."""
    try:
        return json.loads((Path(f.state) / "lifecycle"
                           / "scope_retries.json").read_text())
    except (OSError, ValueError):
        return {}


def clear_scope_retries(f, tid: str) -> bool:
    notes = read_scope_retries(f)
    had = str(tid) in notes
    if had:
        notes.pop(str(tid))
        fs.atomic_write(Path(f.state) / "lifecycle" / "scope_retries.json",
                        json.dumps(notes, sort_keys=True))
    return had


def clear_stage_guards(f, tid: str) -> int:
    """#271: re-arm every stage guard held against a ticket. Guards are
    keyed kind:ticket:evidence and otherwise only reopen on an evidence
    change; a deterministic launch halt (which never produces new
    evidence) needs the same operator verb that re-arms attempts."""
    path = Path(f.state) / "lifecycle" / "guards.json"
    try:
        guards = json.loads(path.read_text())
    except (OSError, ValueError):
        return 0
    kept = {k: v for k, v in guards.items() if k.split(":")[1:2] != [str(tid)]}
    if len(kept) != len(guards):
        fs.atomic_write(path, json.dumps(kept, sort_keys=True))
    return len(guards) - len(kept)


def read_corrections(f) -> dict:
    """Attempts that already spent their one protocol-correction turn (#159),
    keyed `ticket|e<lease_epoch>`. Operational state like orphans: bounded by
    construction, pruned as attempts resolve, never journal truth."""
    try:
        return json.loads((Path(f.state) / "lifecycle"
                           / "corrections.json").read_text())
    except (OSError, ValueError):
        return {}


def write_corrections(f, notes: dict) -> None:
    d = Path(f.state) / "lifecycle"
    d.mkdir(parents=True, exist_ok=True)
    fs.atomic_write(d / "corrections.json", json.dumps(notes, sort_keys=True))


def read_orphans(f) -> dict:
    """Runner notes for `implementing` tickets whose worker session lost its
    intent pointer (crash recovery, refused transition after intent removal).
    Operational state, not journal truth: blockers and status surface it; the
    journal never reads it."""
    try:
        return json.loads((Path(f.state) / "lifecycle" / "orphans.json").read_text())
    except (OSError, ValueError):
        return {}


def read_launch_failures(f) -> dict:
    """Per-ticket consecutive agent-launch failure notes (issue #140): a
    broken base commit or checkout failure must pause claims and raise a
    visible blocker instead of burning attempts in a claim/attempt-fail
    loop. Operational state, never journal input."""
    try:
        return json.loads((Path(f.state) / "lifecycle" / "launch.json").read_text())
    except (OSError, ValueError):
        return {}


def read_variant_probes(f) -> dict:
    """Per-session effective-variant probe notes (issue #160): a route named
    `m#high` must be verified, not trusted - the agent records the variant it
    actually ran. Operational state; the journal only ever sees the
    `model.degraded` event."""
    try:
        return json.loads((Path(f.state) / "lifecycle" / "probes.json").read_text())
    except (OSError, ValueError):
        return {}


def read_merge_infra(f) -> dict:
    """Per-ticket consecutive infrastructure failures during integration
    (issue #142 classification: infra is operational - retried, blocked
    after a streak - never an implementation failure)."""
    try:
        return json.loads((Path(f.state) / "lifecycle" / "mergeinfra.json").read_text())
    except (OSError, ValueError):
        return {}


class ContextIncomplete(Exception):
    """Mandatory context does not fit the assembled launch prompt. The
    launch must not proceed on a context-less prompt (context-reconstruction
    §6): callers surface this through their launch-failure path."""


def project_context_text(c) -> str:
    """Project-view reconstructed context for unticketed launches (the
    planner). Empty when the journal carries nothing applicable."""
    from codic import context as ctx_mod
    pol = c.policy
    try:
        objs = obj_mod.load(c.f.objectives_path)
    except Exception:  # noqa: BLE001
        objs = []
    bundle = ctx_mod.build_bundle(
        c.state(), view="project", budget=pol.context_project,
        notes_per_ticket=pol.context_notes_per_ticket, objectives=objs)
    if bundle["incomplete_context"] or not bundle["items"]:
        return ""
    lines = ["", "## PROJECT CONTEXT (reconstructed by codic context)"]
    lines += [item["text"] for item in bundle["items"]]
    if bundle["remainder_hint"]:
        lines.append(bundle["remainder_hint"])
    return "\n".join(lines)


class Runner:
    # Protocol failures (finished without submission after correction) at
    # the same evidence stop re-dispatch for a stage after this many.
    GUARD_CAP = 3
    # #177: a window drain-blocked longer than this opens a decision -
    # silent stalls against a leaked holder were the whole debugging cost.
    DRAIN_BLOCK_NOTICE_SECS = 60

    def __init__(self, c: Controller, backend, *, control: str = "", cwd: str = "",
                 max_workers: int = 3, bin_path: str = "", merge_backend=None,
                 supervisor=None):
        self.c = c
        # Fleet policy on the Core controller: monetary admission
        # (codic_fleet.spend) and execution admission (model selection,
        # provider/resource/concurrency admission, family, window drains —
        # codic_fleet.exec_admission). Core claim owns only the lease.
        from . import install as _install
        _install(self.c)
        # #291: background heartbeat thread (run() only; tick-only
        # embedders keep the tick-end write).
        self._hb_interval = 5.0
        self._hb_stop = threading.Event()
        self._hb_thread = None
        self.backend = backend
        self.intents = Intents(c.f.intents_dir)
        self.control = control
        self.cwd = cwd or str(c.f.root)
        self.max_workers = max_workers   # fallback global when no capacity file
        self.bin = bin_path or str(Path(__file__).resolve().parents[2] / "bin" / "codic")
        # The runner's OWN invocations of Fleet verbs (worker, evidence) go
        # through the Fleet surface, not the composed operator binary, so the
        # surface split is real and not nominal. CODIC_BIN for agents stays
        # the composed `codic` (agents call Core and Fleet verbs in one
        # binary); codic-fleet is used only where it exists.
        _fb = Path(self.bin).with_name("codic-fleet")
        self.fleet_bin = str(_fb) if _fb.exists() else self.bin
        self.merge = merge_backend or MockMergeBackend(c.f.sessions_dir / "refs")
        self.sup = supervisor or Supervisor(c.f.state / "supervisors")
        # #179: (rev, head) -> changed paths; a pair of shas is immutable,
        # so this cache is correct across ticks and bounded by the number
        # of distinct qualification revisions.
        self._qual_diff_cache: dict = {}
        self.target = c.capacity.integration_branch
        # Real vs simulated execution is decided by the backend, never guessed
        # per worker: herdr panes run real agents; the mock backend runs mocks.
        self.execution = "real" if getattr(backend, "name", "") == "herdr" else "mock"
        # Native Herdr agents (visible, named) when the backend provides them.
        self.agents = getattr(backend, "agents", None) if self.execution == "real" else None
        if self.execution == "real":
            # agent_worker prompt builders read these; bind them for in-process use.
            os.environ.setdefault("CODIC_ROOT", str(c.f.root))
            os.environ.setdefault("CODIC_BIN", str(self.bin))
        # #173: dispatch rejections per phase, one note per blocked ticket
        # (#221). A dispatch loop that swallows a Rejection silently froze
        # the fleet (zero progress, zero output); the blockers now ride the
        # tick report and the run log. Notes accumulate per phase: a single
        # phase-keyed slot let the last rejected ticket mask every earlier
        # one in the same tick, so an urgent rejection left zero trace.
        self._blocked: dict[str, list[str]] = {}
        # #185: consecutive ticks an approval_ready ticket waited because
        # no approver model was selectable; >1 opens a decision.
        self._appr_holds: dict[str, int] = {}

    def _blocked_note(self, phase: str, tid, exc: Exception) -> None:
        # #221: accumulate distinct notes per phase instead of overwriting.
        note = f"ticket {tid}: {exc}"
        notes = self._blocked.setdefault(phase, [])
        if note not in notes:
            notes.append(note)

    def _admission_paused(self) -> bool:
        """#217: re-read admission at the dispatch point (fresh journal
        replay), not only at claim or tick start: a pause committed earlier
        in the same tick must block every later dispatch phase. The
        controller's worker_start gate is the authoritative backstop; this
        is the visible early return. Pause means "no new reservations,
        current holders finish" - stage-chained launches (review->approve,
        approve->merge, conflict->integrator) included; finalize, settle and
        recovery of in-flight work are never gated here."""
        if self.c.state().admission == "running":
            self._blocked.pop("admission", None)
            return False
        self._blocked["admission"] = ["admission paused: no new launches, "
                                      "in-flight sessions finish"]
        return True

    def _approver_held(self, t, *, family_block: bool = False) -> None:
        """#185: an approval_ready ticket with no selectable approver model
        used to vanish into the `held` list with no journal trace - live
        case: ticket 64 starved 25 minutes because a stale window drain made
        the only eligible route's provider unusable. One tick is normal
        capacity jitter; more than one opens a decision. #231: when usable
        models exist but the strict-separation family exclusion killed the
        selection, say so - the capacity actions cannot fix a config."""
        n = self._appr_holds[t.id] = self._appr_holds.get(t.id, 0) + 1
        if n <= 1:
            return
        if family_block:
            reason = (f"held {n} consecutive ticks: no approver model family "
                      "can satisfy strict family separation against the "
                      "parties named by [roles.approver] independent_of")
            actions = ["add an approver model from a family outside the "
                       "parties [roles.approver] independent_of names",
                       "or relax the [roles.approver] independent_of list"]
        else:
            reason = (f"held {n} consecutive ticks: every "
                      "approver-capable route lacks capacity or its "
                      "provider resource is unusable (drained or quarantined)")
            actions = ["codic resource list",
                       "codic resource resume <resource>",
                       "free approver-model capacity"]
        try:
            self.c.decision_open(
                f"apprcap-{t.id}-{n}",
                {"id": f"approver-capacity:{t.id}", "kind": "capacity",
                 "severity": "warning",
                 "subject": (f"ticket {t.id}: approval held, no approver "
                             "model selectable"),
                 "reason": reason,
                 "tickets": [t.id],
                 "actions": actions},
                actor=APP)
        except Rejection:
            pass   # decision already open

    def _approver_available(self, t, c8: str) -> None:
        if self._appr_holds.pop(t.id, None) is None:
            return
        try:
            self.c.decision_resolve(
                f"apprcap-res-{t.id}-{c8}", f"approver-capacity:{t.id}",
                resolution="approver capacity available; approval dispatched",
                actor=APP)
        except Rejection:
            pass

    def tick(self, *, now: str | None = None) -> dict:
        try:
            self.c.reload_config()   # live config: applies to new work only
        except Exception:  # noqa: BLE001 - a bad edit keeps the last good config
            pass
        report = reconcile(self.c, self.backend, now=now, supervisor=self.sup)
        report["finalized"] = self._finalize_agents()
        report["acceptance"] = self._acceptance()
        # #277: under contention, pending assessment/integration work goes
        # before ADDITIONAL implementation claims (aging-bounded, see
        # _assess_first). Implements still run later in this same tick
        # with whatever slots remain.
        assess_first, claimable_ids, backlog_present = self._assess_first()
        if assess_first:
            self._blocked.pop("review", None)
            report["reviewed"] = self._dispatch_reviews()
            self._blocked.pop("approve", None)
            report["approved"] = self._dispatch_approvals()
            report["merged"] = self._merge()
        # A blocked note describes the CURRENT tick only: if the failure
        # shape changes (capacity opens, then the launch itself breaks) a
        # stale "capacity limit 0" note would mislead the operator. Each
        # phase starts clean and re-names itself only if it is rejected now.
        self._blocked.pop("implement", None)
        report["scheduled"] = self._schedule()
        report["acceptance_run"] = self._acceptance_execution()
        report["resources"] = self._resources()
        report["window_yields"] = self._window_yields()
        report["window_head_prompted"] = self._window_head_prompts()
        report["cache_gc"] = self._cache_gc()
        report["budgets"] = self._budgets()
        if not assess_first:
            self._blocked.pop("review", None)
            report["reviewed"] = self._dispatch_reviews()
            self._blocked.pop("approve", None)
            report["approved"] = self._dispatch_approvals()
            report["merged"] = self._merge()
        self._assess_defer_update(claimable_ids, backlog_present)
        self._blocked.pop("recover", None)
        report["recovered"] = self._recover()
        report["scoped"] = self._scope_tickets()
        report["planned"] = self._plan()
        report["decisions"] = self._sync_decisions()
        report["blocked"] = {ph: "\n".join(notes)
                             for ph, notes in self._blocked.items()}
        self._write_heartbeat()
        return report

    def _write_heartbeat(self) -> None:
        """#283: durable runner liveness ({pid, at, log}), written every
        tick so workers and operators can distinguish a healthy runner
        from a dead or hung one via `codic runner status` instead of
        out-of-band ps checks. Best-effort: a heartbeat failure must
        never break engineering."""
        import os as _os
        log = ""
        try:
            log = _os.readlink("/proc/self/fd/1")
        except OSError:
            log = ""
        rec = {"pid": _os.getpid(), "at": now_utc()}
        if log and not log.startswith("socket:"):
            rec["log"] = log
        try:
            from . import agent_worker as _aw
            _gate = _aw.gate_progress_snapshot()
        except Exception:  # noqa: BLE001 - progress is best-effort
            _gate = None
        if _gate:
            rec["gate"] = _gate
        try:
            p = self.c.f.runner_heartbeat_path
            p.parent.mkdir(parents=True, exist_ok=True)
            fs.atomic_write(p, json.dumps(rec, sort_keys=True))
            # #283: tick-only embedders (no run() loop) register a pidfile
            # too, so status works however the runner was started.
            pidp = self.c.f.runner_pid_path
            if not pidp.exists() or \
                    pidp.read_text().strip() != str(_os.getpid()):
                pidp.write_text(f"{_os.getpid()}\n")
        except OSError:
            pass

    def _start_heartbeat_thread(self) -> None:
        """#291: keep the durable heartbeat fresh while the main thread
        is blocked in a synchronous finalization gate. The thread only
        writes the heartbeat record (including live gate progress);
        it never touches controller state or transacts."""
        if self._hb_thread is not None and self._hb_thread.is_alive():
            return
        self._hb_stop.clear()

        def _loop():
            while not self._hb_stop.wait(self._hb_interval):
                self._write_heartbeat()
        self._hb_thread = threading.Thread(
            target=_loop, name="runner-heartbeat", daemon=True)
        self._hb_thread.start()

    def _stop_heartbeat_thread(self) -> None:
        self._hb_stop.set()
        if self._hb_thread is not None:
            self._hb_thread.join(timeout=2.0)
            self._hb_thread = None

    def run(self, *, interval: float = 1.0, max_ticks: int = 0) -> None:
        if self.agents is not None:
            # Resolve our workspace BEFORE the first reconcile. An unresolved
            # workspace must never become an unscoped sweep of the session.
            try:
                self.agents.ensure_workspace(str(self.c.f.repo))
            except Exception:  # noqa: BLE001
                pass
            # #271: crash-safety sweep - spooled prompts belong to live
            # sessions (retire clears them); stale files from a dead runner
            # would otherwise accumulate forever.
            sweep = getattr(self.agents, "sweep_spool", None)
            if sweep:
                sweep()
        # #283: every launch mode registers itself (boot already wrote the
        # pidfile for its detached child; foreground/direct launches now
        # write their own), so `codic runner status` never reports a
        # healthy direct runner as absent.
        try:
            self.c.f.runner_pid_path.write_text(f"{os.getpid()}\n")
        except OSError:
            pass
        self._write_heartbeat()
        self._start_heartbeat_thread()
        try:
            ticks = 0
            while True:
                blocked = self.tick().get("blocked") or {}
                if blocked != getattr(self, "_shown_blocked", {}):
                    # #173: log a blocker once when it appears (and once when the
                    # phase is clear again), never every tick. #221: a phase can
                    # carry several blocked tickets; print one line per note so no
                    # rejection is masked by a later one in the same phase.
                    self._shown_blocked = dict(blocked)
                    for ph, why in sorted(blocked.items()):
                        for line in str(why).split("\n"):
                            if line:
                                print(f"blocked [{ph}]: {line}")
                    if not blocked:
                        print("dispatch unblocked")
                ticks += 1
                if max_ticks and ticks >= max_ticks:
                    return
                time.sleep(interval)
        finally:
            self._stop_heartbeat_thread()
            try:
                if self.c.f.runner_pid_path.read_text().strip() == \
                        str(os.getpid()):
                    self.c.f.runner_pid_path.unlink(missing_ok=True)
            except OSError:
                pass

    # -- milestone/project acceptance gates --------------------------------
    def _spec_for(self, obj) -> str:
        raw = obj.spec or str(self.c.f.spec_path)
        p = Path(raw)
        if p.is_absolute():
            return str(p)
        for base in (self.c.f.repo, self.c.f.root):
            if (base / p).exists():
                return str(base / p)
        return str(self.c.f.repo / p)

    def _acceptance(self) -> list[str]:
        """Create at most one gate per objective boundary. The controller owns
        creation; a temporary integrator only judges the gate once scheduled."""
        state = self.c.state()
        declared = obj_mod.load(self.c.f.objectives_path)
        if not declared:
            return []
        report = {p["id"]: p for p in obj_mod.report(state, declared)}
        created: list[str] = []
        for obj in declared:
            prog = report.get(obj.id)
            if not prog or not prog.get("ready"):
                continue
            cand = obj_mod.gate_candidate(state, obj, prog)
            if cand is None:
                continue
            try:
                self.c.add_ticket(
                    f"gate-{cand['id']}", cand["id"],
                    title=f"Accept objective {obj.id}",
                    role=cand["role"],
                    question=(f"Does the integrated product satisfy objective "
                              f"{obj.id} ({obj.title or obj.id})?"),
                    acceptance=("Independent acceptance at one commit: the "
                                "configured commands pass and the integration "
                                "review finds no unaddressed cohesion gap."),
                    files=[], deps=cand["deps"], priority=None, actor=CONT,
                    resources=cand.get("resources") or [],
                    objective=obj.id, kind="acceptance",
                    gate_for=obj.id, scope_digest=cand["scope_digest"],
                    spec=self._spec_for(obj), commands=cand["commands"],
                    attempt=cand["attempt"],
                    acceptance_timeout=obj.acceptance_timeout)
                created.append(cand["id"])
            except Rejection:
                continue    # e.g. no integrator role; blockers surface it
        return created

    # -- acceptance execution: detached, resource-aware -----------------
    def _acceptance_script(self) -> str:
        return r"""import json, os, subprocess, sys
plan = json.load(open(sys.argv[1]))
lines = [f"# Acceptance evidence for {plan['ticket']}",
         f"objective: {plan['objective']}",
         f"commit: {plan['commit'] or '(no git HEAD)'}",
         f"timeout bound: {plan['timeout']}s "
         "(a killed command means it exceeded this bound, not that it failed)", ""]
ok = bool(plan["commands"])
for cmd in plan["commands"]:
    lines.append(f"$ {cmd}")
    try:
        cp = subprocess.run(["bash", "-lc", cmd], cwd=plan["cwd"],
                            capture_output=True, text=True,
                            timeout=float(plan["timeout"]))
        rc, out, err = cp.returncode, cp.stdout or "", cp.stderr or ""
    except subprocess.TimeoutExpired:
        rc, out, err = 124, "", f"timed out after {plan['timeout']}s"
    except OSError as e:
        rc, out, err = 127, "", f"cannot run command: {e}"
    ok = ok and rc == 0
    lines.append(f"exit: {rc}")
    if out:
        lines += ["stdout:", out[-20000:]]
    if err:
        lines += ["stderr:", err[-8000:]]
    lines.append("")
open(plan["evidence"], "w").write("\n".join(lines))
print("\n".join(lines))
sys.exit(0 if ok else 1)
"""

    def _prepare_acceptance(self, t, epoch: int, attempt: int, session: str,
                            drains=()) -> bool:
        """Prepare a detached acceptance command job in an isolated clone."""
        from . import worktree
        # #273: a gate whose objective scope moved after creation is
        # guaranteed to be rejected as stale by acceptance_decide. Do not
        # spend an exclusive device window and an integrator attempt on an
        # assessment that cannot stand: cancel the stale gate now. The
        # boundary machinery creates a fresh gate with the current digest
        # when the objective is again at an acceptance boundary.
        gate_for = str(t.contract.get("gate_for") or "")
        if gate_for:
            state = self.c.state()
            objs = obj_mod.discover(state, obj_mod.load(self.c.f.objectives_path))
            by_id = {o.id: o for o in objs}
            obj = by_id.get(gate_for)
            if obj is not None:
                cur = obj_mod.scope_digest(state, obj, by_id)
                if cur != str(t.contract.get("scope_digest") or ""):
                    try:
                        self.c.cancel(
                            f"gate-stale-{t.id}-{cur[:12]}", t.id,
                            reason=("objective scope changed before dispatch; "
                                    "stale gate cancelled without spending the "
                                    "assessment (#273)"),
                            actor=CONT)
                    except Rejection:
                        pass
                    return False
        try:
            worktree.remove(self.c.f.repo, t.id, epoch)
            base = self.target
            ref = subprocess.run(
                ["git", "-C", str(self.c.f.repo), "rev-parse", "--verify",
                 f"refs/heads/{base}"], capture_output=True, text=True)
            if ref.returncode != 0:
                base = "HEAD"
            clone = worktree.ensure(self.c.f.repo, t.id, epoch, base)
            cp = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"],
                                capture_output=True, text=True)
            head = cp.stdout.strip() if cp.returncode == 0 else ""
            adir = self.c.f.state / "acceptance"
            adir.mkdir(parents=True, exist_ok=True)
            slug = _slug(t.id)
            plan_path = adir / f"{slug}-e{epoch}.plan.json"
            script_path = adir / f"{slug}-e{epoch}.py"
            evidence_path = adir / f"{slug}-e{epoch}.md"
            # The acceptance gate must be able to finish the work its own
            # integration gate is allowed to finish (#144). The contract may
            # still pin a tighter bound explicitly.
            timeout = int(t.contract.get("acceptance_timeout")
                          or self.c.capacity.integration_timeout or 300)
            plan = {"ticket": t.id,
                    "objective": str(t.contract.get("gate_for", "")),
                    "commit": head,
                    "cwd": str(clone),
                    "commands": [str(c) for c in (t.contract.get("commands") or [])],
                    "timeout": timeout,
                    "evidence": str(evidence_path)}
            plan_path.write_text(json.dumps(plan, sort_keys=True))
            script_path.write_text(self._acceptance_script())
            env = {"clone": str(clone), "commit": head,
                   "evidence": str(evidence_path), "plan": str(plan_path),
                   "script": str(script_path), "worker": f"w-{slug}",
                   "epoch": str(epoch), "attempt": str(attempt),
                   "timeout": str(timeout),
                   "gate_for": str(t.contract.get("gate_for", "")),
                   "spec": str(t.contract.get("spec", "")),
                   "drains": list(drains),
                   "deadline": _plus(timeout + 60)}
            self.intents.record(f"acceptance-run-{t.id}-{epoch}",
                                kind="acceptance-run", ticket=t.id,
                                session=session, cmd=[], cwd=str(clone),
                                env=env, lease_epoch=epoch)
            return True
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return False

    def _acceptance_result_evidence(self, intent: dict, res: dict) -> str:
        path = str((intent.get("env") or {}).get("evidence") or "")
        try:
            return Path(path).read_text(errors="replace")
        except OSError:
            pass
        tid = str(intent.get("ticket") or "")
        env = intent.get("env") or {}
        lines = [f"# Acceptance evidence for {tid}",
                 f"objective: {env.get('gate_for', '')}",
                 f"commit: {env.get('commit', '')}", ""]
        wl = res.get("workload") or {}
        if wl:
            lines.append(f"$ acceptance commands (exit {wl.get('rc')})")
            for key in ("stdout", "stderr"):
                try:
                    text = Path(str(wl.get(key) or "")).read_text(errors="replace")
                except OSError:
                    text = ""
                if text:
                    lines += [f"{key}:", text[-20000:]]
        return "\n".join(lines)

    def _launch_acceptance_window(self, t, intent: dict, session: str) -> bool:
        from codic import resources as res_mod
        state = self.c.state()
        env = intent.get("env") or {}
        # #210: read the contract too - a post-claim amendment declared
        # the device on the contract while the claim copy stayed empty,
        # and the acceptance window ran lane-less.
        resources = _ticket_resources(t)
        drains = [str(d) for d in (env.get("drains") or [])]
        # #284: same supervisor gate exclusion as execution windows.
        excluded = self._drain_gate_exclusions(state, resources, t.id)
        ok, _why = res_mod.drains_clear(state.resource_ledger, drains,
                                        exclude_tickets=excluded)
        if not ok:
            self._drain_block_note(t.id, _why)
            return False
        self._drain_block_note(t.id, "")
        for r in resources:
            e = state.resource_ledger.get(r, {})
            phase = e.get("phase", "free")
            if phase == "free":
                try:
                    self.c.resource_acquire(
                        f"racq-{r}-{session}", r, session=session,
                        deadline=_plus(self.c.capacity.resource_recovery_deadline(r)),
                        actor=RES)
                except Rejection:
                    return False
            elif not (phase == "acquiring" and e.get("sup") == session):
                return False
        pre, restore, health = [], [], []
        for r in resources:
            h = self.c.capacity.resource_hooks(r)
            pre += list(h.get("pre_exec") or [])
            restore += list(h.get("restore") or [])
            health += list(h.get("health") or [])
        workload = (f"{shlex.quote(sys.executable)} {shlex.quote(env['script'])} "
                    f"{shlex.quote(env['plan'])}")
        timeout = int(env.get("timeout") or 300)
        # #248: the acceptance window is the fleet's main device consumer;
        # its hooks and workload run with a signed handoff for the
        # acceptance ticket. The payload names ONE resource: the device
        # lane when the window holds it, else the first resource.
        henv: dict[str, str] = {}
        if resources:
            dev = self.c.capacity.device_resource
            named = dev if dev in resources else sorted(resources)[0]
            henv = handoff_mod.env_for(handoff_mod.ensure_key(self.c.f),
                                       self.c.state(), ticket=t.id,
                                       resource=named)
        self.sup.launch_window(session, pre=pre, workload=workload,
                               restore=restore, health=health,
                               timeout=timeout, env=henv)
        return True

    def _launch_acceptance_agent(self, t, intent: dict, by_session: dict) -> bool:
        env = intent.get("env") or {}
        epoch = int(intent.get("lease_epoch") or t.lease_epoch)
        if t.acceptance_epoch != epoch or not t.evidence:
            return False
        if any(i.get("kind") == "acceptance" and str(i.get("ticket")) == t.id
               for i in by_session.values()):
            return False
        attempt = int(env.get("attempt") or (t.attempts + 1))
        agent = f"gateagent-{_slug(t.id)}-a{attempt}"[:32]
        model = t.model
        if self.c.capacity.enabled and model is None:
            model = fc.select_model(self.c.capacity, 
                t.role, usage_from(self.c.state()), set(),
                ledger=self.c.state().resource_ledger)
        if self.c.capacity.enabled and model is None:
            return False
        if self._stage_guarded("acceptance", t):
            return False
        try:
            self.c.worker_start(f"wstart-{agent}-{uuid.uuid4().hex[:8]}",
                                agent, role=t.role,
                                ticket=t.id, kind="acceptance", model=model,
                                resources=[], actor=INTEG)
        except Rejection:
            return False
        evidence = ""
        try:
            evidence = Path(str(env.get("evidence") or "")).read_text(errors="replace")
        except OSError:
            pass
        spec_path = str(t.contract.get("spec", ""))
        try:
            spec_text = Path(spec_path).read_text(errors="replace")
        except OSError:
            spec_text = ""
        if self.execution == "real" and self.agents is not None:
            from . import agent_worker
            if not model:
                self.c.worker_end(f"wend-{agent}-{uuid.uuid4().hex[:8]}",
                                  agent, actor=INTEG)
                return False
            kind = fc.agent_kind(self.c.capacity, model)
            try:
                clone = str(env.get("clone") or "")
                self._write_agent_model(clone, model)
                self.agents.start(agent, kind, clone,
                                  args=agent_worker.native_agent_args(self.c.capacity, model),
                                  label=_tab_label(t, "acceptance"))
                base_prompt = agent_worker.acceptance_prompt(
                    t.id, t.projection(), spec_text, evidence, t.gate_ok,
                    self._laws_text(),
                    submit_cmd=self._submission_command(
                        "acceptance", t, name=agent, epoch=epoch, env=env))
                self.agents.prompt(agent, base_prompt
                    + self._context_section(t, base_prompt)
                    + self._role_skill_text("integrator"))
                if fc.coding_agent(self.c.capacity, kind).get("submit_enter"):
                    self.agents.press_enter(agent)
            except Exception as e:  # noqa: BLE001
                try:
                    self.c.worker_end(
                        f"wend-{agent}-{uuid.uuid4().hex[:8]}", agent,
                        actor=INTEG)
                except Rejection:
                    pass
                self._launch_halt("acceptance", t, e)   # #271
                return False
            self.intents.record(f"launch-{t.id}-{attempt}", kind="acceptance",
                                ticket=t.id, session=agent, cmd=[],
                                cwd=str(env.get("clone") or ""),
                                env={"model": model, "commit": env.get("commit", ""),
                                     "worker": env.get("worker", f"w-{_slug(t.id)}"),
                                     "evidence": env.get("evidence", ""),
                                     "spec": spec_path, "ok": "1" if t.gate_ok else "0",
                                     "gate_for": env.get("gate_for", "")},
                                lease_epoch=epoch)
            return True
        env2 = self._env(
            t.id, ticket_extra={
                "CODIC_EPOCH": str(epoch), "CODIC_WORKER": env.get("worker", ""),
                "CODIC_ACCEPTANCE": "1",
                "CODIC_ACCEPTANCE_EVIDENCE": env.get("evidence", ""),
                "CODIC_ACCEPTANCE_OK": "1" if t.gate_ok else "0",
                "CODIC_GATE_FOR": env.get("gate_for", ""),
                "CODIC_SPEC": spec_path, "CODIC_COMMIT": env.get("commit", "")},
            model=model)
        cmd = [sys.executable, self.fleet_bin, "worker"]
        self.intents.record(f"launch-{t.id}-{attempt}", kind="acceptance",
                            ticket=t.id, session=agent, cmd=cmd,
                            cwd=str(env.get("clone") or ""), env=env2,
                            lease_epoch=epoch)
        return self._launch(agent, cmd, env2)

    def _acceptance_execution(self) -> list[str]:
        """Launch and finish detached acceptance command jobs."""
        from codic import resources as res_mod
        state = self.c.state()
        acts: list[str] = []
        by_session = self.intents.by_session()
        for session, intent in sorted(by_session.items()):
            if intent.get("kind") != "acceptance-run":
                continue
            tid = str(intent.get("ticket") or "")
            t = state.get(tid)
            if t is None or t.status != "implementing":
                continue
            epoch = int(intent.get("lease_epoch") or t.lease_epoch)
            if t.acceptance_epoch == epoch and t.evidence:
                self.sup.clear(session)
                self._launch_acceptance_agent(t, intent, by_session)
                continue
            res = self.sup.result(session)
            if res is None:
                if self.sup.live(session):
                    continue
                if self._launch_acceptance_window(t, intent, session):
                    acts.append(f"run:{t.id}")
                continue
            evidence = self._acceptance_result_evidence(intent, res)
            ok = bool(res.get("ok") and res.get("restored"))
            try:
                self.c.acceptance_evidence(
                    f"aev-{t.id}-{epoch}", t.id,
                    worker=str((intent.get("env") or {}).get("worker") or f"w-{_slug(t.id)}"),
                    lease_epoch=epoch,
                    commit=str((intent.get("env") or {}).get("commit") or ""),
                    evidence=evidence, ok=ok, actor=INTEG,
                    restored=bool(res.get("restored")),
                    drains=(intent.get("env") or {}).get("drains") or [])
            except Rejection:
                continue
            self.sup.clear(session)
            acts.append(f"evidence:{t.id}")
            state = self.c.state()
            t = state.get(tid)
            if t is not None:
                self._launch_acceptance_agent(t, intent, by_session)
        return acts

    # -- schedule: claim + launch implementers ----------------------------
    def _producer_divergence(self, t) -> tuple[str, list[str]] | None:
        """#175 case 4: a repair ticket citing a producer commit (the
        rejected commit whose findings it must fix) must have a contract
        scope that covers what that commit actually touched. When it does
        not, every attempt is doomed to a write-scope violation while doing
        the correct repair - attempts burned on an illegal contract. Verify
        against ground truth BEFORE dispatch (the scope analogue of
        effective-variant verification); the divergence is a visible block,
        not a spent attempt."""
        if t.contract.get("evidence_only"):
            # #242: a verification-only contract submits zero tree changes,
            # so the producer pointer (after any rejection: whatever commit
            # happened to be main's tip) can never "diverge" from a scope it
            # does not touch - the write-scope violation this gate prevents
            # is unreachable for this shape. Without this the designed
            # re-verification lifecycle dead-locks behind a meaningless
            # "amend the file list" note after every rejection.
            return None
        producer = ""
        for x in (t.findings or []):
            if isinstance(x, dict) and x.get("rejected_commit"):
                producer = str(x["rejected_commit"])
        if not producer:
            return None
        try:
            r = subprocess.run(
                ["git", "-C", str(self.c.f.repo), "show", "--name-only",
                 "--format=", producer],
                capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0:
            return None    # unknown/unreachable sha: not ours to judge
        touched = [ln.strip() for ln in r.stdout.splitlines()
                   if ln.strip() and not worktree.is_session_residue(
                       ln.strip())]
        scope = model.effective_scope(t)
        missing = [f for f in touched
                   if not any(planning.patterns_overlap(f, h) for h in scope)]
        return (producer, missing) if missing else None

    def _pre_claim_check(self, t) -> str:
        """#186: a device ticket whose workload needs a prepared precondition
        (an active run pointer, a loaded model) used to churn: claim, drain,
        pre-exec fail, restore, requeue - every few seconds, burning the
        exclusive device and the attempt counter (T45 a357-a366 in ~90 s).
        A resource may declare a cheap `pre_claim` hook; the runner runs it
        BEFORE claiming and leaves the ticket proposed, with a blocked note,
        when it fails: no claim, no drain, no attempt spent."""
        cap = self.c.capacity
        for r in [str(x) for x in (t.contract.get("resources") or [])]:
            for hook in cap.resource_hooks(r).get("pre_claim") or []:
                try:
                    p = subprocess.run(str(hook), shell=True, cwd=self.cwd,
                                       capture_output=True, text=True,
                                       timeout=20)
                except subprocess.TimeoutExpired:
                    return f"resource {r} pre-claim check timed out: {hook}"
                if p.returncode:
                    err = (p.stderr or p.stdout or "").strip().splitlines()
                    tail = str(err[-1])[:200] if err else f"rc={p.returncode}"
                    return f"resource {r} precondition unmet: {tail}"
        return ""

    def _drain_block_note(self, tid, why: str) -> None:
        """#177: a window whose drain dependency never clears must say so.
        First blocked tick records when it started; beyond the threshold a
        decision opens (dedup-safe while open) naming the resource and its
        holders. Clearing the block clears the note."""
        path = Path(self.c.f.state) / "lifecycle" / "drain_blocks.json"
        try:
            notes = json.loads(path.read_text())
        except (OSError, ValueError):
            notes = {}
        key = str(tid)
        if not why:
            if notes.pop(key, None) is not None:
                fs.atomic_write(path, json.dumps(notes, sort_keys=True))
            try:
                self.c.decision_resolve(f"drainblock-res-{key}",
                                        f"drain-block:{key}",
                                        resolution="the drain block cleared",
                                        actor=RES)
            except Rejection:
                pass   # no decision was open
            return
        rec = notes.get(key) or {}
        first = rec.get("first_seen", "")
        if not first:
            notes[key] = {"first_seen": _fmt(_parse(now_utc())), "why": why}
            fs.atomic_write(path, json.dumps(notes, sort_keys=True))
            return
        age = (_parse(now_utc()) - _parse(first)).total_seconds()
        if age >= self.DRAIN_BLOCK_NOTICE_SECS:
            try:
                self.c.decision_open(
                    f"drainblock-{key}-{int(age // 600)}",
                    {"id": f"drain-block:{key}", "kind": "resource",
                     "severity": "warning",
                     "subject": (f"ticket {key} window drain-blocked for "
                                 f"{int(age)}s"),
                     "reason": why, "tickets": [key]},
                    actor=RES)
            except Rejection:
                pass   # decision already open for this ticket

    def _qual_bypass_record(self, t) -> None:
        """#181: record the bounded escape once per contract digest."""
        d12 = contracts.digest(t.contract)[:12]
        try:
            out = self.c.qual_bypass(
                f"qb-{t.id}-{d12}", t.id, by="runner",
                reason=(f"qualification stage failed {self.GUARD_CAP} "
                        "consecutive times on this contract (launch or "
                        "protocol); admission proceeds unqualified - fix "
                        "the architect route or amend the ticket"),
                count=self.GUARD_CAP, actor=ARCH)
            if not out.deduped:
                print(f"qualification bypassed for ticket {t.id} ({d12}): "
                      "admission proceeds unqualified; see ticket.qual_bypass",
                      file=sys.stderr)
        except Rejection:
            pass   # already bypassed for this digest

    def _finalize_worker_outcome(self, name: str, intent: dict, t, tid: str,
                                 epoch: int, worker: str, res) -> bool:
        """#208: lifecycle removal must be atomic with a journalled outcome.
        finalize_implement ran (its side effects already stripped the
        launcher/evidence files); the attempt may only retire once a submit
        or attempt-fail stands in the journal. A submit Rejection - the
        verdict-dedup refusal hit impl-t01-a3 - used to vanish with the
        attempt: ticket stranded implementing on a dead lease, no event, no
        evidence, silent log. Transient refusals (lease moved under us)
        retry next tick; a persistent refusal becomes attempt-fail(infra)
        carrying the rejection text, plus worker.end, so the next attempt
        gets the reason and the ticket moves on."""
        rc, err = res
        if rc == 0:
            return True
        if t is None:
            return True   # ticket gone: nothing to journal onto
        cur = self.c.state().get(tid)   # fresh projection: the CLI may have landed
        if cur is None or cur.status != "implementing" \
                or cur.lease_epoch != epoch:
            return True    # the transition landed after all, or superseded
        if err.startswith("journal error"):
            # the only genuinely transient shape: the journal was busy or
            # mid-write - keep the intent, try again next tick
            print(f"finalize retry for ticket {tid} ({name}): {err[:200]}",
                  file=sys.stderr)
            return False
        if resources_mod.ticket_open_window(
                self.c.state().resource_ledger, tid):
            # #287: submit cannot succeed while the ticket's own window
            # is open (#267 gate). Defer instead of infra attempt-fail:
            # keep attempt/session/window, throttle the retry by
            # restarting the idle clock, and prompt once per window.
            # A duplicate attempt must never start beside a payload
            # that may still hold the device.
            lc = self._lc_read(name)
            lc["idle_since"] = _fmt(_parse(now_utc()))
            lc.pop("nudged_at", None)
            self._lc_write(name, lc)
            self._prompt_own_window_once(cur, name)
            return False
        reason = ("infra: finalize submission refused: "
                  + err.removeprefix("refused: ")[:1500])
        try:
            self.c.attempt_fail(f"af-fin-{tid}-{epoch}", tid, worker=worker,
                                lease_epoch=epoch, reason=reason, actor=CONT)
        except Rejection as exc:
            # the fence itself refuses (quarantined/held): keep the intent
            # and surface - never delete the only pointer (the #135 rule)
            print(f"finalize outcome refused for ticket {tid} ({name}): "
                  f"{exc}", file=sys.stderr)
            self._orphan_note(t, name, f"finalize outcome refused: {exc}")
            return False
        print(f"finalize failed for ticket {tid} ({name}): {err[:200]}",
              file=sys.stderr)
        try:
            self.c.worker_end(f"wend-{name}-{uuid.uuid4().hex[:8]}", name,
                              actor=CONT)
        except Rejection:
            pass
        return True

    def _finalize_refusal_note(self, t, clone, rc) -> str:
        """#181: an orphan finalize refused because the clone HEAD is the
        already-rejected commit means the agent produced no changes on top
        of the rejection - say that, not the opaque rc-1 the submit guard
        produces ('resubmits already-rejected revision')."""
        head = ""
        try:
            r = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"],
                               capture_output=True, text=True, timeout=10)
            head = r.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        if head and head in model.rejected_revisions(t):
            return ("agent produced no changes: the worktree HEAD is the "
                    f"already-rejected commit {head[:12]} - fix the findings "
                    "with real changes, or attempt-fail with the blocker")
        return (f"finalize refused (rc {rc}); committed work may sit in the "
                "attempt worktree")

    def _scope_revalidation(self, t) -> bool:
        """#199: the source-moved revalidation candidate, exactly the
        dispatch branch in _scope_tickets. The contract digest does NOT
        move when only HEAD moves, so the scope landed predicate stays
        true while revalidation is pending: retiring that pane on the
        next tick re-dispatches it forever - the revision never updates
        while its session never survives a tick."""
        if not self.c.capacity.qualification_enforced:
            return False
        if self.c.policy.precond_mode == "declared":
            return False   # #275 audit: no qualification is required in
                           # declared mode, so none can need revalidation
        q = t.qualification or {}
        if not q or q.get("digest") != contracts.digest(t.contract):
            return False
        # #202: the other revalidation branch - a blocked outcome whose
        # blocking condition has verifiably cleared (deps merged,
        # reservation free). The contract never changed either, so
        # without this the pane retired next tick exactly like #199.
        if planning.qual_requalify(self.c.state(), t):
            return True
        head = self._head()
        rev = str(q.get("revision", ""))
        return bool(planning.qualification_block(t) == "" and rev and head
                    and rev != head and self._qual_source_moved(rev, head, t))

    def _qual_source_moved(self, rev: str, head: str, t) -> bool:
        """#179: did the source move through files this ticket's scope
        touches between qualification and now? Unrelated commits must NOT
        force requalification; interface-relevant ones must. Unverifiable
        (unknown rev, git failure) counts as moved: revalidate."""
        key = (rev, head)
        cache = self._qual_diff_cache
        if key not in cache:
            try:
                r = subprocess.run(
                    ["git", "-C", str(self.c.f.repo), "diff", "--name-only",
                     f"{rev}..{head}"],
                    capture_output=True, text=True, timeout=15)
                cache[key] = None if r.returncode != 0 else [
                    ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
            except (OSError, subprocess.SubprocessError):
                cache[key] = None
        changed = cache[key]
        if changed is None:
            return True
        return any(planning.patterns_overlap(c, h)
                   for c in changed for h in model.effective_scope(t))

    def _delta_family(self, t) -> str:
        """#243: the DELTA author's family when the project's pairing policy
        covers integration deltas and a resolution recorded an authoring
        model; '' otherwise (knob off or no recorded authorship). Applies to
        mechanical deltas too: they keep the prior verdict, but their author
        may not review or bless them."""
        if not self.c.policy.pairing_covers_deltas:
            return ""
        integ = t.integration or {}
        if integ.get("resolved") and integ.get("delta_family"):
            return str(integ["delta_family"])
        return ""

    def _scope_hold(self, t, state) -> str:
        """#259: why this ticket's CLAIM would be refused by scope
        arbitration, or ''. Pre-dispatch so the blocked ticket surfaces
        its holder instead of spending a claim round each tick, and other
        eligible tickets still get slots (no starvation). Only ACTIVE
        reservations block: an unclaimed proposed peer does not.

        #275: the gate mirrors the controller's rule, never a stricter one
        of its own. In declared mode (policy.precond_mode = "declared")
        Controller.claim exempts declared-file overlap (`and not
        declared`): declared lists are coordination metadata there, and
        integration resolves real collisions. Parking such tickets
        pre-dispatch would silently re-introduce the fence the policy
        removed and serialize assignments the controller admits."""
        if self.c.policy.precond_mode == "declared":
            return ""
        conflict = planning.reservation_conflict(
            state, model.effective_scope(t), exclude=t.id, active_only=True)
        if not conflict:
            return ""
        oid, pairs = conflict
        detail = ", ".join(f"{r!r} ~ {h!r}" for r, h in pairs[:4])
        return (f"write scope held by ticket {oid}"
                f"{planning.holder_note(state, oid)}: {detail}; claim-time "
                "arbitration keeps it there until that ticket releases "
                "(#259)")

    def _qual_block(self, t, state) -> str:
        """#179: why this ticket must not be dispatched yet, or ''. The
        deterministic digest/override/outcome check plus the runner-only
        source-revision freshness check (the controller owns no git).

        #275 audit: mirrors Controller.claim, which exempts declared mode
        from the qualification requirement (`and not declared`). In
        declared mode qualification is retired methodology (policy
        authority §4); blocking dispatch on a missing qualification would
        mechanically re-enforce it through the dispatch path the claim
        path no longer uses."""
        if not self.c.capacity.qualification_enforced:
            return ""
        if self.c.policy.precond_mode == "declared":
            return ""
        if planning.skips_qualification(t):
            # #240 (issue #239): mechanical gate kinds never have - and can
            # never be issued - a qualification; ticket_qualify refuses them.
            return ""
        why = planning.qualification_block(t)
        if why:
            return why
        q = t.qualification or {}
        rev = str(q.get("revision", ""))
        head = self._head()
        if rev and head and rev != head and self._qual_source_moved(rev, head, t):
            return (f"source moved since qualification ({rev[:12]} -> "
                    f"{head[:12]}) through files in this ticket's scope: "
                    "revalidation required (#179)")
        return ""

    def _schedule(self) -> list[str]:
        if self.execution == "real" and self.agents is not None:
            return self._schedule_native()
        state = self.c.state()
        if state.admission != "running":
            return []
        cap = self.c.capacity
        ready = eligibility.claimable(state)
        ready = [t for t in ready if attloop.blocked(t) is None]
        if not cap.enabled:
            implementing = sum(1 for r in state.reservations.values()
                               if r.get("kind") == "implement")
            ready = ready[:max(0, self.max_workers - implementing)]
        launched = []
        for t in ready:
            attempt = t.attempts + 1
            slug = _slug(t.id)
            is_window = str(t.contract.get("kind", "")) == "validation"
            is_acceptance = str(t.contract.get("kind", "")) == "acceptance"
            session = (f"win-{slug}-a{attempt}" if is_window
                       else (f"gate-{slug}-a{attempt}" if is_acceptance
                             else f"w-{slug}-a{attempt}"))
            div = self._producer_divergence(t)
            if div:
                self._blocked_note("implement", t.id, Rejection(
                    f"contract scope diverges from producer commit "
                    f"{div[0][:12]}: it touches {', '.join(div[1][:6])}; "
                    "amend the file list before dispatch (#175), or drop a "
                    "stale pointer with 'codic ticket amend <id> "
                    "--clear-producer' (#232)"))
                continue
            qb = self._qual_block(t, state)
            if qb:
                self._blocked_note("implement", t.id, Rejection(qb))
                continue
            hold = self._scope_hold(t, state)
            if hold:
                self._blocked_note("implement", t.id, Rejection(hold))
                continue
            if is_window:
                # #178: consecutive window failures back off; the note is
                # written by the reconciler when it records window_fail.
                wf = self._lc_read("window_fails").get(str(t.id)) or {}
                nb = str(wf.get("not_before", ""))
                if nb and _parse(nb) > _parse(now_utc()):
                    self._blocked_note("implement", t.id, Rejection(
                        f"window backoff: {wf.get('count', '?')} consecutive "
                        f"window failures (last phase "
                        f"{wf.get('phase', '?')}); retry after {nb} (#178)"))
                    continue
                pc = self._pre_claim_check(t)
                if pc:
                    self._blocked_note("implement", t.id, Rejection(
                        f"{pc}; prepare the precondition, then the ticket "
                        "dispatches on its own (#186)"))
                    continue
            ctx_hold = self._context_hold(t)
            if ctx_hold:
                self._blocked_note("implement", t.id, Rejection(ctx_hold))
                continue
            try:
                out = self.c.claim(f"claim-{t.id}-a{attempt}", t.id, worker=f"w-{slug}",
                                   actor=IMPL, session=session)
            except Rejection as exc:
                self._blocked_note("implement", t.id, exc)
                continue   # capacity/eligibility/law: try the next ticket
            if out.deduped:
                continue
            if is_acceptance:
                epoch = int(out.result.get("lease_epoch") or t.lease_epoch)
                if self._prepare_acceptance(t, epoch, attempt, session,
                                            out.result.get("drains") or []):
                    launched.append(t.id)
                else:
                    try:
                        self.c.attempt_fail(f"af-{t.id}-{attempt}", t.id,
                                            worker=f"w-{slug}", lease_epoch=epoch,
                                            reason="acceptance preparation failed",
                                            actor=IMPL)
                    except Rejection:
                        pass
                continue
            if is_window:
                self.intents.record(
                    f"window-{t.id}-{attempt}", kind="window", ticket=t.id,
                    session=session, cmd=[], cwd=str(self.c.f.repo),
                    env={"worker": f"w-{slug}", "commit": self._head(),
                         "epoch": str(out.result["lease_epoch"]),
                         "workload": out.result.get("workload", ""),
                         "workload_timeout": out.result.get("workload_timeout", 0),
                         "drains": out.result.get("drains", [])},
                    lease_epoch=out.result["lease_epoch"])
                launched.append(t.id)
                continue
            env = self._env(t.id, ticket_extra={"CODIC_EPOCH": str(out.result["lease_epoch"]),
                                                "CODIC_WORKER": f"w-{slug}"},
                            model=out.result.get("model"))
            cmd = [sys.executable, self.fleet_bin, "worker"]
            self.intents.record(f"launch-{t.id}-{attempt}", kind="worker", ticket=t.id,
                                session=session, cmd=cmd, cwd=self.cwd, env=env,
                                lease_epoch=out.result["lease_epoch"])
            # If the ticket needs a resource with pre-execution hooks, the
            # worker waits until that resource is ready (driven by _resources);
            # otherwise launch immediately. #277: a provider drained since
            # admission defers the same way - the pending marker makes
            # _resources relaunch once the provider is usable again.
            res = out.result.get("resources") or []
            needs_pre = any(self.c.capacity.resource_hooks(r).get("pre_exec") for r in res)
            if needs_pre or self._model_drained(out.result.get("model") or ""):
                penv = dict(env)
                penv["pending_resource"] = "1"
                self.intents.remove(f"launch-{t.id}-{attempt}")
                self.intents.record(f"launch-{t.id}-{attempt}", kind="worker",
                                    ticket=t.id, session=session, cmd=cmd,
                                    cwd=self.cwd, env=penv,
                                    lease_epoch=out.result["lease_epoch"])
                continue
            if self._launch(session, cmd, env):
                launched.append(t.id)
        return launched

    # -- native Herdr agents (visible, named) ----------------------------
    def _laws_text(self) -> str:
        d = self.c.f.laws_dir
        if not d.exists():
            return ""
        return "\n\n".join(p.read_text() for p in sorted(d.glob("*.md")))

    def _worker_resources(self, role: str, model: str | None) -> list[str]:
        cap = self.c.capacity
        out = list(cap.role_resources(role))
        if model:
            for r in fc.model_resources(cap, model):
                if r not in out:
                    out.append(r)
        return out

    def _evidence_text(self, t) -> str:
        if not t.evidence:
            return ""
        try:
            return (self.c.f.evidence_dir / t.evidence).read_text(errors="replace")
        except OSError:
            return ""

    def _head(self) -> str:
        cp = subprocess.run(["git", "-C", str(self.c.f.repo), "rev-parse", "HEAD"],
                            capture_output=True, text=True)
        return cp.stdout.strip() if cp.returncode == 0 else ""

    def _write_agent_model(self, cwd, model: str) -> None:
        """Give the interactive agent its role model via a per-clone config,
        removed before the controller commits. Shared with the boot planner
        (#194); fails closed on an unbound agent_model (#169, #192)."""
        from . import agent_worker
        agent_worker.write_agent_model(self.c.capacity, cwd, model)

    def _reconcile_scope_sessions(self, scope_tag: str) -> None:
        """Close leftover panes whose project was this scope clone.

        A pane outliving its clone falls back to the operator's global
        (possibly metered) model config (#169, #192), so orphaned scope
        panes are closed BEFORE the directory is deleted, never after.
        Panes are found by cwd prefix because a pane whose agent herdr
        cannot classify, or whose project is already gone, carries no
        reliable agent name."""
        if self.agents is None:
            return
        scope_dir = str(worktree.review_path(self.c.f.repo, scope_tag))
        for name, rec in (self.agents.list() or {}).items():
            if str(rec.get("cwd") or "").startswith(scope_dir):
                try:
                    self.agents.stop(name)
                except Exception:  # noqa: BLE001 - best-effort sweep
                    pass
        for pane in self.agents.panes_with_cwd(scope_dir):
            try:
                self.agents.close_pane(pane)
            except Exception:  # noqa: BLE001 - best-effort sweep
                pass

    def _schedule_native(self) -> list[str]:
        from . import agent_worker, worktree
        state = self.c.state()
        if state.admission != "running":
            return []
        cap = self.c.capacity
        launched: list[str] = []
        failures = read_launch_failures(self.c.f)
        from codic.model import LAUNCH_LIMIT   # `model` is reassigned per ticket below
        for t in eligibility.claimable(state):
            if attloop.blocked(t):
                # #158: repeated non-substantive failures on this exact
                # contract; claims stay paused until amend (new digest) or
                # `codic attempts clear`, with a decision naming the reason.
                continue
            if int((failures.get(t.id) or {}).get("count") or 0) >= LAUNCH_LIMIT:
                # The environment cannot start an agent for this ticket;
                # further claims would only burn attempts. The blocker names
                # the cause and the clear command.
                continue
            attempt = t.attempts + 1
            slug = _slug(t.id)
            is_window = str(t.contract.get("kind", "")) == "validation"
            is_acceptance = str(t.contract.get("kind", "")) == "acceptance"
            session = (f"win-{slug}-a{attempt}" if is_window
                       else (f"gate-{slug}-a{attempt}" if is_acceptance
                             else f"impl-{slug}-a{attempt}"))[:32]
            div = self._producer_divergence(t)
            if div:
                self._blocked_note("implement", t.id, Rejection(
                    f"contract scope diverges from producer commit "
                    f"{div[0][:12]}: it touches {', '.join(div[1][:6])}; "
                    "amend the file list before dispatch (#175), or drop a "
                    "stale pointer with 'codic ticket amend <id> "
                    "--clear-producer' (#232)"))
                continue
            qb = self._qual_block(t, state)
            if qb:
                self._blocked_note("implement", t.id, Rejection(qb))
                continue
            hold = self._scope_hold(t, state)
            if hold:
                self._blocked_note("implement", t.id, Rejection(hold))
                continue
            if is_window:
                # #178: consecutive window failures back off; the note is
                # written by the reconciler when it records window_fail.
                wf = self._lc_read("window_fails").get(str(t.id)) or {}
                nb = str(wf.get("not_before", ""))
                if nb and _parse(nb) > _parse(now_utc()):
                    self._blocked_note("implement", t.id, Rejection(
                        f"window backoff: {wf.get('count', '?')} consecutive "
                        f"window failures (last phase "
                        f"{wf.get('phase', '?')}); retry after {nb} (#178)"))
                    continue
                pc = self._pre_claim_check(t)
                if pc:
                    self._blocked_note("implement", t.id, Rejection(
                        f"{pc}; prepare the precondition, then the ticket "
                        "dispatches on its own (#186)"))
                    continue
            ctx_hold = self._context_hold(t)
            if ctx_hold:
                self._blocked_note("implement", t.id, Rejection(ctx_hold))
                continue
            try:
                out = self.c.claim(f"claim-{t.id}-a{attempt}", t.id, worker=f"w-{slug}",
                                   actor=IMPL, session=session)
            except Rejection as exc:
                self._blocked_note("implement", t.id, exc)
                continue
            if out.deduped:
                continue
            epoch = out.result["lease_epoch"]
            if is_acceptance:
                if self._prepare_acceptance(t, epoch, attempt, session,
                                            out.result.get("drains") or []):
                    self._launch_ok(t.id)
                    launched.append(t.id)
                else:
                    try:
                        self.c.attempt_fail(f"af-{t.id}-{attempt}", t.id,
                                            worker=f"w-{slug}", lease_epoch=epoch,
                                            reason="acceptance preparation failed",
                                            actor=IMPL)
                    except Rejection:
                        pass
                    self._launch_failed(t.id, "acceptance preparation failed")
                continue
            if is_window:
                # A validation window has no agent: the detached supervisor runs
                # the contract's workload under the resource lifecycle.
                self.intents.record(
                    f"window-{t.id}-{attempt}", kind="window", ticket=t.id,
                    session=session, cmd=[], cwd=str(self.c.f.repo),
                    env={"worker": f"w-{slug}", "commit": self._head(),
                         "epoch": str(epoch),
                         "workload": out.result.get("workload", ""),
                         "workload_timeout": out.result.get("workload_timeout", 0),
                         "drains": out.result.get("drains", [])},
                    lease_epoch=epoch)
                launched.append(t.id)
                continue
            agent = session
            launcher_model = out.result.get("model")
            if not launcher_model:
                try:
                    self.c.attempt_fail(
                        f"af-{t.id}-{attempt}", t.id, worker=f"w-{slug}",
                        lease_epoch=epoch,
                        reason="agent launch: no model selected for a real agent",
                        actor=IMPL)
                except Rejection:
                    pass
                self._launch_failed(t.id, "no model selected for a real agent")
                continue
            # #210: a device ticket must not start its pane before the
            # lane's pre-exec hooks have brought the device up (the live
            # failure: the pane stopped and restored the serving container
            # itself, outside the ledger). Claim reserves the resource;
            # the hooks run under their supervisor; this pass defers the
            # pane, and _resources starts it once the lane reports ready.
            res = out.result.get("resources") or []
            if (any(cap.resource_hooks(r).get("pre_exec") for r in res)
                    or self._model_drained(launcher_model)) \
                    and not self._lane_ready(res):
                self.intents.record(
                    f"launch-{t.id}-{attempt}", kind="worker", ticket=t.id,
                    session=session, cmd=[],
                    cwd=str(worktree.path_for(self.c.f.repo, t.id, epoch)),
                    env={"model": launcher_model, "commit": "",
                         "worker": f"w-{slug}",
                         "base": implementation_base(t, self.target),
                         "attempt": str(attempt),
                         "pending_resource": "1"},
                    lease_epoch=epoch)
                self._launch_ok(t.id)
                launched.append(t.id)
                continue
            if self._start_implement_agent(t, epoch, attempt, agent,
                                           launcher_model, f"w-{slug}"):
                launched.append(t.id)
        return launched

    def _context_reserve(self) -> int:
        # Fleet-side prompt accounting: the Core char estimator is not a
        # tokenizer bound, so Fleet keeps a reserve for role instructions,
        # tool definitions, and reserved execution context.
        try:
            return int(self.c.capacity.harness.get(
                "context_reserve_tokens", 1500) or 0)
        except Exception:  # noqa: BLE001
            return 1500

    def _context_bundle(self, t, prompt_tokens: int = 0):
        from codic import context as ctx_mod
        pol = self.c.policy
        budget = pol.context_ticket - prompt_tokens - self._context_reserve()
        objs = []
        try:
            from codic import objectives as obj_mod
            objs = obj_mod.load(self.c.f.objectives_path)
        except Exception:  # noqa: BLE001
            pass
        return ctx_mod.build_bundle(
            self.c.state(), view="ticket", ticket=t.id, budget=max(budget, 0),
            notes_per_ticket=pol.context_notes_per_ticket, objectives=objs)

    def _context_hold(self, t) -> str:
        """Fleet rule (context-reconstruction §6): never launch an agent
        whose mandatory context does not fit the launch budget. The budget
        is validated against the FULL assembled prompt, not just the
        knowledge bundle: the variable prompt parts (contract projection,
        laws, guidance) are estimated here, the fixed template and command
        blocks fall under the prompt-assembly reserve. Returns a hold reason
        or ''. The remedy is always to raise the budget or narrow the view,
        never to launch blind; there is no silent fallback to a legacy
        prompt."""
        try:
            from codic import context as ctx_mod
            proxy = (json.dumps(t.projection(), sort_keys=True)
                     + self._laws_text() + self._guidance_text(t))
            bundle = self._context_bundle(
                t, prompt_tokens=ctx_mod.est_tokens(proxy))
        except Exception as e:  # noqa: BLE001 - fail closed
            return f"context reconstruction failed: {e}"
        if bundle["incomplete_context"]:
            omitted = [m["id"] for m in bundle["mandatory_omitted"]]
            return (f"mandatory context does not fit the launch budget "
                    f"(budget {bundle['budget']}, mandatory "
                    f"{bundle['mandatory_tokens']}, omitted {omitted}); "
                    "raise [context] ticket or free launch headroom")
        return ""

    def _context_section(self, t, prompt: str) -> str:
        """Reconstructed context appended to the launch prompt, sized to the
        budget left by the ACTUAL assembled prompt. Applicable authoritative
        constraints, knowledge, and continuation state survive every launch
        and every session replacement this way. If mandatory context does not
        fit (drift past the pre-claim hold gate), this raises: the launch
        fails visibly through the caller's launch-failure path. There is no
        silent fallback to a context-less prompt."""
        from codic import context as ctx_mod
        bundle = self._context_bundle(
            t, prompt_tokens=ctx_mod.est_tokens(prompt))
        if bundle["incomplete_context"]:
            omitted = [m["id"] for m in bundle["mandatory_omitted"]]
            raise ContextIncomplete(
                f"mandatory context does not fit the assembled prompt "
                f"(budget {bundle['budget']}, mandatory "
                f"{bundle['mandatory_tokens']}, omitted {omitted})")
        if not bundle["items"]:
            return ""
        lines = ["", "", "## PROJECT CONTEXT (reconstructed by codic context;"
                 " authoritative, survives session replacement)"]
        for item in bundle["items"]:
            lines.append(item["text"])
        if bundle["remainder_hint"]:
            lines.append(bundle["remainder_hint"])
        return "\n".join(lines)

    def _diff_fitted_prompt(self, t, build, diff: str) -> str:
        """#264: assemble a diff-bearing launch prompt plus its context
        section. The diff and the mandatory knowledge bundle share one
        ticket allowance: a large submission starves the bundle and every
        review/approve launch dies on ContextIncomplete until the stage
        guard caps. When the full diff starves mandatory context, rebuild
        with a stat-only projection - the agent's worktree has the full
        commit checked out, so the diff is one command away. If even the
        elided launch cannot fit, raise with the diff size named: the
        blocker then states the cause instead of making the operator guess."""
        from codic import context as ctx_mod
        base = build(diff)
        try:
            return base + self._context_section(t, base)
        except ContextIncomplete:
            if not diff:
                raise   # nothing to elide: the hold gate's remedy applies
        est = ctx_mod.est_tokens(diff)
        stat = subprocess.run(
            ["git", "-C", str(self.c.f.repo), "show", "--stat", t.commit],
            capture_output=True, text=True).stdout
        elided = (stat + "\nFull diff elided: ~" + str(est) + " tokens of "
                  "diff would starve the mandatory context budget. The full "
                  "commit is checked out in this worktree; read it with "
                  "`git show HEAD`.\n")
        base = build(elided)
        try:
            return base + self._context_section(t, base)
        except ContextIncomplete as exc:
            raise ContextIncomplete(
                f"{exc}; diff ~{est} tokens does not fit even elided - "
                "raise [context] ticket or shrink the submission") from None

    def _role_skill_text(self, role: str) -> str:
        """Policy-pack role discipline (policies/skills/<role>.md in the
        project repo, ADR 0001 §2). Fleet-selected: a project ships a file
        and it rides every launch of that role; no file, no text. Core never
        reads these."""
        try:
            p = Path(self.c.f.repo) / "policies" / "skills" / f"{role}.md"
            if p.exists():
                return ("\n\n## ROLE DISCIPLINE (project policy pack)\n"
                        + p.read_text(errors="replace"))
        except OSError:
            pass
        return ""

    def _window_guidance(self, t, worker: str, epoch: int) -> str:
        """#267/#268: when the fleet's device lane is execution-scoped, a
        device-obligated agent must be told the platform verbs that own the
        lane. Without this the agent runs its device workload unmanaged: the
        ledger never sees it, the restore hooks never run for it, and another
        holder can be admitted onto the same device concurrently. Generic by
        construction: it names only the configured lane, the platform CLI,
        and the ticket's own lease identity - no project or device-type
        assumptions. Projects may add methodology on top; this is the
        safety floor that makes `window_scoped = true` safe to enable."""
        cap = self.c.capacity
        dev = cap.device_resource
        if not dev or not cap.resource_window_scoped(dev):
            return ""
        if not t.contract.get("requires_device"):
            return ""
        pre = f"{sys.executable} {self.bin} --codic {self.c.f.root} window"
        return (
            "\n\n## DEVICE WINDOW (execution-scoped lane)\n"
            f"The device lane `{dev}` is NOT reserved with your claim. You "
            "must acquire it for each device workload and release it when "
            "that workload finishes.\n"
            f"1. Acquire (blocks until the lane is ready): `{pre} open "
            f"{t.id} --resource {dev} --worker {worker} --epoch {epoch} "
            f"--wait {cap.resource_window_wait_timeout(dev)}`\n"
            "2. Run the device workload only after step 1 exits 0.\n"
            f"3. Release: `{pre} close {t.id} --resource {dev} --worker "
            f"{worker} --epoch {epoch}`\n"
            f"Waiting takes a durable FIFO place: `--wait` enqueues before "
            f"polling, so your turn is journal order, not poll speed. If "
            f"you abandon a wait, cancel it: `{pre} cancel {t.id} "
            f"--resource {dev} --worker {worker} --epoch {epoch}`. The "
            f"runner may send a cooperative yield advisory when your "
            f"window's drains block assessment work - close at your next "
            f"safe workload boundary if you can; it is advisory, never a "
            f"forced preemption.\n"
            f"Inspect what you hold with `{pre} status {t.id}`. Never run "
            "device work without an open window, and close the window "
            "before submitting: submission is refused while a window is "
            "open.\n"
            f"While waiting, keep your lease alive yourself: "
            f"`{sys.executable} {self.bin} --codic {self.c.f.root} "
            f"heartbeat {t.id} --worker {worker} --epoch {epoch}`. "
            "Check runner liveness with "
            f"`{sys.executable} {self.bin} --codic {self.c.f.root} "
            "runner status` (`responsive`/`last_tick`): a suspected "
            "runner outage is NOT a reason to cancel your wait or fail "
            "your attempt. Do not cancel the durable wait or fail on "
            "suspected runner death; escalate instead: "
            f"`{sys.executable} {self.bin} --codic {self.c.f.root} "
            f"escalate {t.id} --worker {worker} --epoch {epoch} "
            "--reason '<what you observed>'`. Your queue place and "
            "lease survive a runner restart while you heartbeat; "
            "re-running `window open --wait` reattaches to the same "
            "place. If you end your turn while queued, the runner "
            "prompts you once when you reach the head and the lane is "
            "free.")

    def _identity_block(self, t, session: str, worker: str, epoch: int) -> str:
        """Launch-issued actor identity token (policy-authority.md). The
        agent acts through this signed token instead of self-asserted
        --by/--role values; it is bound to this ticket attempt and expires.
        Fleet is the only issuer, so a launched implementer cannot claim a
        reviewer or maintainer identity it was never issued."""
        from codic import identity
        try:
            tok = identity.issue(self.c.f, actor_id=worker,
                                 role="implementer", ticket=t.id,
                                 epoch=epoch, session=session)
        except Exception as e:  # noqa: BLE001 - loud, never silent
            print(f"launch token could not be issued for {t.id}: {e!r}",
                  file=sys.stderr)
            return ""
        return ("\n\n## ACTOR IDENTITY (launch-issued; do not self-assert)\n"
                "Your identity for `codic` verbs is this signed token. Pass "
                "`--token <TOKEN>` instead of `--by`/`--role` on fact, "
                "override, and complete verbs; a self-asserted identity is "
                "weaker and may be refused.\n"
                f"- token: `{tok}`\n"
                f"- bound to: ticket {t.id}, attempt {epoch}, session "
                f"{session}, expires in 24h")

    def _model_drained(self, model: str) -> str:
        """#277: the resource a model's current ledger state names as
        drained at THIS moment (fresh read), or ''. Admission-time
        observations go stale the instant a window opens; every launch
        path re-checks immediately before starting an agent so a stale
        selection cannot authorize a launch against a stopped provider."""
        if not model:
            return ""
        led = self.c.state().resource_ledger
        for r in fc.model_resources(self.c.capacity, model):
            if (led.get(r) or {}).get("drained"):
                return r
        return ""

    def _lane_ready(self, res: list[str]) -> bool:
        """#210: a resource with pre-exec hooks is only workable once the
        hooks ran for its holders (phase ready); `free` means nobody has
        brought it up yet. A hookless resource is workable whenever it is
        not mid-acquisition/draining/quarantined. #277: a drained
        resource is never workable - deferred launches re-check here, so
        a stale admission observation cannot start an agent against a
        provider a window has since drained."""
        led = self.c.state().resource_ledger
        for r in res:
            if (led.get(r) or {}).get("drained"):
                return False
            ph = led.get(r, {}).get("phase", "free")
            if self.c.capacity.resource_hooks(r).get("pre_exec"):
                if ph != "ready":
                    return False
            elif ph not in ("ready", "free"):
                return False
        return True

    def _start_implement_agent(self, t, epoch: int, attempt: int,
                               session: str, launcher_model: str,
                               worker: str) -> bool:
        """Prepare the attempt worktree and launch the implementer pane.
        Shared by immediate dispatch and the device-deferred start in
        _resources (#210); the launch intent is re-recorded without the
        pending marker so lifecycle reconciliation owns the pane from here."""
        from . import agent_worker, worktree
        cap = self.c.capacity
        try:
            # Fresh project directory per launch: opencode pins a project
            # to the model chosen on first use, so a reused clone keeps a
            # stale (often global) model even after opencode.json changes.
            worktree.remove(self.c.f.repo, t.id, epoch)
            base = implementation_base(t, self.target)
            clone = worktree.ensure(self.c.f.repo, t.id, epoch, base)
            self._write_agent_model(clone, launcher_model)
            kind = fc.agent_kind(cap, launcher_model)
            # #277 race re-check: the provider may have drained while the
            # clone was prepared (admission observed it up at claim). Do
            # not start an agent against a stopped provider: leave a
            # pending intent for the deferred pass, no attempt burned.
            drained_r = self._model_drained(launcher_model)
            if drained_r:
                self.intents.record(
                    f"launch-{t.id}-{attempt}", kind="worker", ticket=t.id,
                    session=session, cmd=[], cwd=str(clone),
                    env={"model": launcher_model, "commit": "",
                         "worker": worker, "base": base,
                         "attempt": str(attempt),
                         "pending_resource": "1"},
                    lease_epoch=epoch)
                return False
            self.agents.start(session, kind, str(clone),
                              args=agent_worker.native_agent_args(cap,
                                                                  launcher_model),
                              label=_tab_label(t, "implement"))
            base_prompt = agent_worker.implement_prompt(
                t.id, t.projection(), self._laws_text(),
                gates=list(cap.integration_gates),
                guidance=self._guidance_text(t),
                attempt_fail_cmd=self._submission_command(
                    "worker", t, name=worker, epoch=epoch),
                scope_cmd=(f"{sys.executable} {self.bin} --codic "
                           f"{self.c.f.root} scope request {t.id} "
                           f"--worker {worker} --epoch {epoch} "
                           f"--add <path> --op-id scope-{t.id}-<n>"),
                attach_cmd=(f"{sys.executable} {self.bin} --codic "
                            f"{self.c.f.root} evidence attach {t.id} "
                            f"--epoch {epoch} --cmd \"<exact command>\" "
                            f"(run from this checkout)"))
            self.agents.prompt(session, base_prompt
                + self._window_guidance(t, worker, epoch)
                + self._context_section(t, base_prompt)
                + self._role_skill_text("implementer")
                + self._identity_block(t, session, worker, epoch))
            if fc.coding_agent(cap, kind).get("submit_enter"):
                self.agents.press_enter(session)
        except Exception as e:  # noqa: BLE001
            try:
                self.c.attempt_fail(f"af-{t.id}-{attempt}", t.id, worker=worker,
                                    lease_epoch=epoch, reason=f"agent launch: {e}",
                                    actor=IMPL)
            except Rejection:
                pass
            self._launch_failed(t.id, f"agent launch: {e}")
            self._launch_halt("worker", t, e)   # #271: visible on determinism
            return False
        op = f"launch-{t.id}-{attempt}"
        self.intents.remove(op)   # clears any pending_resource marker
        self.intents.record(op, kind="worker", ticket=t.id,
                            session=session, cmd=[], cwd=str(clone),
                            env={"model": launcher_model, "commit": "",
                                 "worker": worker, "base": base},
                            lease_epoch=epoch)
        self._launch_ok(t.id)
        return True

    def _dispatch_reviews_native(self) -> list[str]:
        from . import agent_worker, worktree
        if self._admission_paused():
            return []
        state = self.c.state()
        cap = self.c.capacity
        launched: list[str] = []
        candidates = [t for t in state.tickets.values()
                      if t.status == "review_ready" and t.commit and not t.held]
        for t in eligibility.priority_order(state, candidates):
            if self._replay_if_exhausted("review", t):
                continue
            c8 = t.commit[:8]
            agent = f"rev-{_slug(t.id)}-{_slug(c8)[:6]}"[:32]
            if self.agents.live(agent):
                continue
            if self._stage_guarded("review", t):
                continue
            # The reviewer must be independent of the IMPLEMENTER: that is
            # recorded on the ticket as impl_family/impl_model at claim. The
            # ticket's `model` field is the reviewer claim (empty before the
            # verdict); keying the exclusion on it dispatched same-family
            # reviewers whose every verdict the controller then refused (#152).
            differ = set()
            if (cap.enabled and cap.strict_family_separation
                    and str(t.contract.get("kind", "")) != "validation"):
                differ = _differ_families(cap, "reviewer", t,
                             self._delta_family(t))  # #231/#243
            model = fc.select_model(cap, 
                "reviewer", usage_from(state), differ,
                ledger=state.resource_ledger,
                restrict=eligibility.profile_models(cap, t, "reviewer"),
            ) if cap.enabled else None
            if cap.enabled and model is None:
                self._blocked_note(
                    "review", t.id,
                    Rejection("no independent reviewer-capable model has "
                              "capacity; holding the review"))
                continue   # hold: no independent reviewer capacity
            try:
                self.c.worker_start(
                    f"wstart-{agent}-{uuid.uuid4().hex[:8]}", agent,
                    role="reviewer",
                    ticket=t.id, kind="review", model=model,
                    resources=self._worker_resources("reviewer", model),
                    actor=REV)
            except Rejection as exc:
                self._blocked_note("review", t.id, exc)
                continue
            clone = worktree.path_for(self.c.f.repo, t.id, t.lease_epoch)
            cwd = clone if (clone / ".git").exists() else self.c.f.repo
            try:
                worktree.cleanup(worktree.review_path(self.c.f.repo, agent))
                reviewdir = worktree.checkout_at(self.c.f.repo, agent, t.commit)
            except Exception:  # noqa: BLE001
                reviewdir = cwd
            try:
                self._write_agent_model(reviewdir, model)
            except Exception as e:  # noqa: BLE001 - #192: no pin, no launch
                worktree.cleanup(worktree.review_path(self.c.f.repo, agent))
                try:
                    self.c.worker_end(
                        f"wend-{agent}-{uuid.uuid4().hex[:8]}", agent,
                        actor=REV)
                except Rejection:
                    pass
                if self._launch_halt("review", t, e):
                    continue   # #271: bounded and decided, no identical retry
                self._blocked_note("review", t.id, Rejection(str(e)))
                continue
            # #277: provider may have drained during clone preparation.
            # Never start the pane against a stopped provider: release
            # the reservation and hold the review for a later tick.
            drained_r = self._model_drained(model or "")
            if drained_r:
                worktree.cleanup(worktree.review_path(self.c.f.repo, agent))
                try:
                    self.c.worker_end(
                        f"wend-{agent}-{uuid.uuid4().hex[:8]}", agent,
                        actor=REV)
                except Rejection:
                    pass
                self._blocked_note(
                    "review", t.id,
                    Rejection(f"model provider resource {drained_r!r} drained "
                              "before launch; holding the review (#277)"))
                continue
            diff = ("" if str(t.contract.get("kind", "")) == "validation" else
                    subprocess.run(["git", "-C", str(self.c.f.repo), "show", t.commit],
                                   capture_output=True, text=True).stdout)
            try:
                self.agents.start(agent, fc.agent_kind(cap, model), str(reviewdir),
                                  args=agent_worker.native_agent_args(cap, model),
                                  label=_tab_label(t, "review",
                                                   note=f"@{t.commit[:8]}"))
                prompt_fn = (agent_worker.resolution_review_prompt
                             if (t.integration or {}).get("resolved")
                             else agent_worker.review_prompt)
                sub_cmd = self._submission_command(
                    "review", t, name=agent, epoch=t.lease_epoch,
                    env={"model": model})
                ev, laws_txt = self._evidence_text(t), self._laws_text()

                def build(d: str, _fn=prompt_fn) -> str:
                    return _fn(t.id, t.projection(), t.commit, d, laws_txt,
                               evidence=ev, submit_cmd=sub_cmd)
                self.agents.prompt(agent,
                    self._diff_fitted_prompt(t, build, diff)
                    + self._role_skill_text("reviewer"))
                if fc.coding_agent(cap, fc.agent_kind(cap, model)).get("submit_enter"):
                    self.agents.press_enter(agent)
            except Exception as e:  # noqa: BLE001
                # #203: never silent - a swallowed launch error looked
                # like an idle tick while the stage re-dispatched
                print(f"review launch failed for ticket {t.id} ({agent}): "
                      f"{e!r}", file=sys.stderr)
                # only ever the agent's own review worktree: reviewdir may
                # have fallen back to cwd (the operator's checkout), and
                # deleting THAT destroys the repo (#192 test caught it)
                worktree.cleanup(worktree.review_path(self.c.f.repo, agent))
                try:
                    self.c.worker_end(
                        f"wend-{agent}-{uuid.uuid4().hex[:8]}", agent,
                        actor=REV)
                except Rejection:
                    pass
                continue
            self.intents.record(f"review-{t.id}-{c8}", kind="review", ticket=t.id,
                                session=agent, cmd=[], cwd=str(reviewdir),
                                env={"model": model, "commit": t.commit},
                                lease_epoch=t.lease_epoch)
            launched.append(t.id)
        return launched

    def _dispatch_approvals_native(self) -> list[str]:
        from . import agent_worker, worktree
        if self._admission_paused():
            return []
        state = self.c.state()
        cap = self.c.capacity
        launched: list[str] = []
        candidates = [t for t in state.tickets.values()
                      if t.status == "approval_ready" and t.commit and not t.held]
        for t in eligibility.priority_order(state, candidates):
            if self._replay_if_exhausted("approve", t):
                continue
            c8 = t.commit[:8]
            agent = f"appr-{_slug(t.id)}-{_slug(c8)[:6]}"[:32]
            if self.agents.live(agent):
                continue
            if self._stage_guarded("approve", t):
                continue
            differ = set()
            if (cap.enabled and cap.strict_family_separation
                    and str(t.contract.get("kind", "")) != "validation"):
                differ = _differ_families(cap, "approver", t,
                             self._delta_family(t))  # #231/#243
            model = fc.select_model(cap, 
                "approver", usage_from(state), differ,
                ledger=state.resource_ledger,
                restrict=eligibility.profile_models(cap, t, "approver"),
            ) if cap.enabled else None
            if cap.enabled and model is None:
                probe = fc.select_model(cap,           # #231: capacity or family?
                    "approver", usage_from(state), set(),
                    ledger=state.resource_ledger,
                    restrict=eligibility.profile_models(cap, t, "approver"))
                fam_block = bool(differ) and probe is not None
                self._blocked_note(
                    "approve", t.id,
                    Rejection("strict family separation leaves no approver "
                              f"family outside {sorted(differ)}"
                              if fam_block else
                              "no approver-capable model has capacity; "
                              "holding the approval"))
                self._approver_held(t, family_block=fam_block)
                continue
            try:
                self.c.worker_start(
                    f"wstart-{agent}-{uuid.uuid4().hex[:8]}", agent,
                    role="approver",
                    ticket=t.id, kind="approve", model=model,
                    resources=self._worker_resources("approver", model),
                    actor=APP)
            except Rejection as exc:
                self._blocked_note("approve", t.id, exc)
                continue
            clone = worktree.path_for(self.c.f.repo, t.id, t.lease_epoch)
            cwd = clone if (clone / ".git").exists() else self.c.f.repo
            try:
                worktree.cleanup(worktree.review_path(self.c.f.repo, agent))
                reviewdir = worktree.checkout_at(self.c.f.repo, agent, t.commit)
            except Exception:  # noqa: BLE001
                reviewdir = cwd
            try:
                self._write_agent_model(reviewdir, model)
            except Exception as e:  # noqa: BLE001 - #192: no pin, no launch
                worktree.cleanup(worktree.review_path(self.c.f.repo, agent))
                try:
                    self.c.worker_end(
                        f"wend-{agent}-{uuid.uuid4().hex[:8]}", agent,
                        actor=APP)
                except Rejection:
                    pass
                self._blocked_note("approve", t.id, Rejection(str(e)))
                continue
            # #277: provider may have drained during clone preparation
            # (see _dispatch_reviews_native).
            drained_r = self._model_drained(model or "")
            if drained_r:
                worktree.cleanup(worktree.review_path(self.c.f.repo, agent))
                try:
                    self.c.worker_end(
                        f"wend-{agent}-{uuid.uuid4().hex[:8]}", agent,
                        actor=APP)
                except Rejection:
                    pass
                self._blocked_note(
                    "approve", t.id,
                    Rejection(f"model provider resource {drained_r!r} drained "
                              "before launch; holding the approval (#277)"))
                continue
            diff = ("" if str(t.contract.get("kind", "")) == "validation" else
                    subprocess.run(["git", "-C", str(self.c.f.repo), "show", t.commit],
                                   capture_output=True, text=True).stdout)
            try:
                self.agents.start(agent, fc.agent_kind(cap, model), str(reviewdir),
                                  args=agent_worker.native_agent_args(cap, model),
                                  label=_tab_label(t, "approve",
                                                   note=f"@{t.commit[:8]}"))
                sub_cmd = self._submission_command(
                    "approve", t, name=agent, epoch=t.lease_epoch,
                    env={"model": model})
                ev, laws_txt = self._evidence_text(t), self._laws_text()

                def build(d: str) -> str:
                    return agent_worker.approve_prompt(
                        t.id, t.projection(), t.commit, d, laws_txt,
                        evidence=ev, submit_cmd=sub_cmd)
                self.agents.prompt(agent,
                    self._diff_fitted_prompt(t, build, diff)
                    + self._role_skill_text("approver"))
                if fc.coding_agent(cap, fc.agent_kind(cap, model)).get("submit_enter"):
                    self.agents.press_enter(agent)
            except Exception as e:  # noqa: BLE001
                # #203: never silent - a swallowed launch error looked
                # like an idle tick while the stage re-dispatched
                print(f"approve launch failed for ticket {t.id} ({agent}): "
                      f"{e!r}", file=sys.stderr)
                # only ever the agent's own review worktree: reviewdir may
                # have fallen back to cwd (the operator's checkout), and
                # deleting THAT destroys the repo (#192 test caught it)
                worktree.cleanup(worktree.review_path(self.c.f.repo, agent))
                try:
                    self.c.worker_end(
                        f"wend-{agent}-{uuid.uuid4().hex[:8]}", agent,
                        actor=APP)
                except Rejection:
                    pass
                self._launch_halt("approve", t, e)   # #271: bounded + decided
                continue
            self.intents.record(f"approve-{t.id}-{c8}", kind="approve", ticket=t.id,
                                session=agent, cmd=[], cwd=str(reviewdir),
                                env={"model": model, "commit": t.commit},
                                lease_epoch=t.lease_epoch)
            self._approver_available(t, c8)
            launched.append(t.id)
        return launched

    _PROBE_TRIES = 5

    def _probe_variants(self) -> None:
        """Verify the effective model variant of each live native session
        (issue #160). `[coding_agents.<kind>].variant_probe` is a command
        template - placeholders {name} {cwd} {repo} {model} {requested} -
        that prints the variant the agent actually recorded for its session,
        or nothing/`unknown` while no assistant message exists yet. One
        verdict per session; a mismatch journals `model.degraded` so status
        and agents show the run degraded. A missing probe, a broken template
        or a probe that never answers is retried a bounded number of times
        and dropped: the harness never blocks engineering on its own
        instrumentation, and never guesses."""
        cap = self.c.capacity
        notes = read_variant_probes(self.c.f)
        changed = False
        for name, intent in list(self.intents.by_session().items()):
            if intent.get("kind") not in ("worker", "review", "approve",
                                          "acceptance", "recover", "scope"):
                continue
            if str((intent.get("env") or {}).get("pending_resource") or "") == "1":
                continue   # #210: clone not prepared yet; probe at real start
            note = notes.get(name) or {}
            if note.get("done"):
                continue
            lm = str((intent.get("env") or {}).get("model") or "")
            spec = fc.agent_model(cap, lm) or ""
            model_, _, variant = spec.partition("#")
            tmpl = str(fc.coding_agent(cap, fc.agent_kind(cap, lm)).get(
                "variant_probe") or "")
            if not tmpl or not model_:
                notes[name] = {"done": True}
                changed = True
                continue
            tries = int(note.get("tries") or 0)
            if tries >= self._PROBE_TRIES:
                notes[name] = {"done": True, "gave_up": True}
                changed = True
                continue
            try:
                cmd = tmpl.format(name=name, cwd=str(intent.get("cwd") or ""),
                                  repo=str(self.c.f.repo), model=model_,
                                  requested=variant)
            except (KeyError, IndexError, ValueError):
                notes[name] = {"done": True, "bad_template": True}
                changed = True
                continue
            effective = ""
            try:
                cp = subprocess.run(cmd, shell=True, capture_output=True,
                                    text=True, timeout=15)
                lines = (cp.stdout or "").strip().splitlines()
                if cp.returncode == 0 and lines:
                    effective = lines[-1].strip()
            except (OSError, subprocess.SubprocessError):
                pass
            if not effective or effective == "unknown":
                if tries + 1 >= self._PROBE_TRIES:
                    notes[name] = {"done": True, "gave_up": True}
                else:
                    notes[name] = {"tries": tries + 1}
                changed = True
                continue
            notes[name] = {"done": True, "effective": effective}
            changed = True
            # #292: a probe reply naming a full provider/model is
            # authoritative for identity: mismatch stops and fences
            # the attempt instead of letting work continue on the
            # wrong (possibly paid) model. Variant-only replies keep
            # the #160 degraded-only behavior.
            eff_name, eff_sep, eff_variant = effective.partition("#")
            model_mismatch = "/" in eff_name and eff_name != model_
            variant_mismatch = (
                not model_mismatch and bool(variant)
                and (eff_variant if eff_sep else effective) != variant
                and (eff_sep or "/" not in effective))
            if model_mismatch or variant_mismatch:
                tid = str(intent.get("ticket") or "")
                if tid:
                    try:
                        self.c.model_degraded(f"mdeg-{name}", tid,
                                              session=name, model=spec,
                                              requested=variant,
                                              effective=effective, actor=CONT)
                    except Rejection:
                        pass
                    if model_mismatch:
                        notes[name] = {"done": True,
                                       "effective": effective,
                                       "model_mismatch": eff_name}
                        # #292: never a corrective turn on the wrong
                        # model (that re-spends on it): stop the session
                        # (pane + abort hook), then fence the attempt.
                        intent.setdefault("env", {})["correct"] = "1"
                        self._terminate_session(name)
                        self._protocol_fail(
                            name, intent, self.c.state().get(tid),
                            f"session model mismatch: assigned {spec}, "
                            f"actual {effective} (#292)")
        if changed:
            fs.atomic_write(Path(self.c.f.state) / "lifecycle" /
                            "probes.json", json.dumps(notes, sort_keys=True))

    def _finalize_agents(self) -> list[str]:
        """Reconcile owned agent sessions by lifecycle state, every tick.

        The journal is the only authority: a stage is complete when its
        submission transition landed (implementer `submit`, reviewer
        `verdict`, approver `approve`, integrator `accept`). Herdr's own
        agent lifecycle — working, idle, blocked, done, gone — says when a
        session stopped producing, never what it decided. A settled session
        without a submission gets one bounded correction request (the exact
        controller-issued command) after `idle_grace_secs`; if it still has
        not submitted within `correction_grace_secs`, the attempt is fenced
        and routed through the existing repair/requeue machinery. Prompt
        output and pane text are never parsed as verdicts. Unexpected
        process exit is fenced on the next tick, not at the lease deadline;
        lease expiry stays the last-resort fallback in the reconciler."""
        if self.execution != "real" or self.agents is None:
            return []
        self._probe_variants()
        from . import agent_worker
        cap = self.c.capacity
        grace = int(cap.harness.get("idle_grace_secs", 120))
        cgrace = int(cap.harness.get("correction_grace_secs", 120))
        state = self.c.state()
        now = _parse(now_utc())
        acts: list[str] = []
        for name, intent in list(self.intents.by_session().items()):
            kind = intent.get("kind")
            if kind not in ("worker", "review", "approve", "acceptance",
                            "recover", "scope"):
                continue
            tid = str(intent.get("ticket") or "")
            t = state.get(tid)
            env = intent.get("env") or {}
            if str(env.get("pending_resource") or "") == "1":
                # #210: the pane does not exist yet - dispatch claimed the
                # ticket and _resources starts it once the device lane's
                # pre-exec hooks complete. Never fence a session that was
                # never launched; the lease deadline stays the backstop.
                continue
            epoch = int(intent.get("lease_epoch") or 0)
            if _submission_landed(t, kind) and not (
                    kind == "scope" and t is not None
                    and self._scope_revalidation(t)) and not (
                    kind == "scope" and self._advisory_pending(t, intent)):
                # #199: a revalidation candidate is NOT landed - the pane
                # must survive to record the new revision, or dispatch and
                # release loop every tick
                if kind == "recover" and intent.get("cwd"):
                    from . import worktree as _wt
                    _wt.cleanup(str(intent.get("cwd")))
                if kind == "recover":
                    # #206: resolution_submit releases the held resources
                    # but not the slot - every conflict permanently burned
                    # a provider seat (int-t44 held a qwen slot 4h after
                    # T44 merged; the single-qwen approver route starved).
                    # Unique op id: int-<tid> is reused across recovery
                    # rounds, a stable id dedups the second release.
                    try:
                        self.c.worker_end(
                            f"wend-{name}-{uuid.uuid4().hex[:8]}", name,
                            actor=INTEG)
                    except Rejection:
                        pass
                if kind == "scope":
                    # #195: nothing else releases a scope reservation - the
                    # architect never leases its ticket, and the sweep below
                    # did not know the kind. With limit 1 the fleet
                    # deadlocked after ONE qualification: admission requires
                    # qualification, qualification required the leaked slot.
                    # The op id is unique per release: re-qualification
                    # reuses the session name, and a stable op id would
                    # dedup the second worker_end right back into a leak.
                    try:
                        self.c.worker_end(
                            f"wend-{name}-{uuid.uuid4().hex[:8]}", name,
                            actor=ARCH)
                    except Rejection:
                        pass
                self._retire_agent(name, intent)
                acts.append(name)
                continue
            if (t is not None and kind in ("worker", "acceptance")
                    and epoch != t.lease_epoch):
                # #161: the lease died under this session (expiry or amend)
                # and the agent committed anyway. Record the sha before the
                # intent - the only pointer to the clone - is gone.
                sha = self._unsubmitted_commit(intent)
                if sha:
                    self._record_orphan(
                        t, intent, sha,
                        "lease superseded before submission")
                self._retire_agent(name, intent)   # superseded attempt
                acts.append(name)
                continue
            if (t is not None and kind == "recover"
                    and int((t.integration or {}).get("resolve_epoch") or 0)
                        != epoch):
                self._retire_agent(name, intent)   # superseded resolver
                acts.append(name)
                continue
            st = self.agents.status(name)
            if st != "gone":
                miss_clear(self.c.f, name, who="finalize")
            if (st != "gone" and kind in ("worker", "acceptance")
                    and t is not None and t.status == "implementing"
                    and epoch == t.lease_epoch
                    # #286: renewal only for in-flight sessions or durable
                    # window waiters. A settled idle/done session with no
                    # pending wait has no live computation to protect:
                    # renewing it indefinitely kept its lease (and claim
                    # holders) alive behind a drain gate forever. Queued
                    # waiters keep renewing so lease+place survive (#281),
                    # as do own-window holders (#287) while their lane
                    # is in its active phase and a workload may be live.
                    # A zombie lease (leased_to None on this session) is
                    # exempt: the reclaim inside this branch re-attaches
                    # the current attempt exactly once (#227), after
                    # which this gate applies normally.
                    and (st in ("working", "blocked", "unknown")
                         or t.leased_to is None
                         or self._own_window_active(t)
                         or self._window_wait_pending(t, name, epoch))):
                # #161: a native session cannot heartbeat itself - the
                # harness blocks on it for the whole attempt. Renew while
                # the session is proven alive so a multi-hour gate sequence
                # cannot lose its lease underneath completed work. The op
                # id is windowed (thirds of the TTL), so the journal gets
                # at most three heartbeat events per hour of work.
                window = int(now.timestamp()
                             // max(60, int(self.c.lease_ttl) // 3))
                try:
                    self.c.heartbeat(f"hb-{tid}-{epoch}-{window}", tid,
                                     worker=str(env.get("worker") or ""),
                                     lease_epoch=epoch, actor=CONT)
                except Rejection:
                    # #227: the zombie-lease shape - quarantine fenced the
                    # lease, resume lifted only the fence. The refusal
                    # repeated every tick forever: the sweep cannot expire a
                    # lease that is already None under a live pane, and the
                    # attempt could never submit. This session IS the current
                    # attempt (same epoch, the ticket's own session); re-attach
                    # the lease and renew in the same pass.
                    if self._reclaim_zombie(tid, epoch,
                                            str(t.session or name),
                                            str(env.get("worker") or "")):
                        try:
                            self.c.heartbeat(f"hb-{tid}-{epoch}-{window}",
                                             tid,
                                             worker=str(env.get("worker") or ""),
                                             lease_epoch=epoch, actor=CONT)
                        except Rejection as e:  # never silent: reclaim won
                                               # yet the renewal lost
                            print(f"heartbeat renewal still refused for "
                                  f"ticket {tid} ({name}) after reclaim: {e}",
                                  file=sys.stderr)
            if st == "gone":
                if miss_bump(self.c.f, name, who="finalize") < 2:
                    # #198: one transient agent-get failure must not fence
                    # live work - and a fenced-then-respawned session is
                    # exactly how an uncounted pane was born. Confirm the
                    # loss on the next tick before protocol failure.
                    continue
                if t is not None and self._stage_guarded(kind, t):
                    # Already fenced and guarded: retire the dead intent, do
                    # not re-fence. Re-fencing here inflated the guard every
                    # tick and kept the stage blocked even after the guard
                    # was cleared (the stale intent re-tripped it instantly).
                    self._retire_agent(name, intent)
                    acts.append(name)
                    continue
                self._protocol_fail(name, intent, t,
                                    "session exited without a valid submission")
                acts.append(name)
                continue
            if st == "working":
                # Long-running tool execution: activity resets the window.
                # The FACT that the agent took a turn is kept permanently -
                # a session that was never working never accepted its
                # prompt (#169 sampler e2e: text lost to a loading TUI or
                # a dialog, then "no changes" told nothing).
                lc = self._lc_read(name)
                if lc.get("idle_since") or not lc.get("worked"):
                    self._lc_write(name, {"worked": 1})
                continue
            if st in ("blocked", "unknown"):
                # Awaiting an approval dialog, or unclassifiable: never
                # auto-answered, never nudged mid-thought. The lease
                # deadline remains the fallback. A blocked dialog still
                # proves the agent engaged with something.
                lc = self._lc_read(name)
                if lc.get("idle_since") or not lc.get("worked"):
                    self._lc_write(name, {"worked": 1})
                continue
            # idle / done: the turn has settled. Start or read the window.
            lc = self._lc_read(name)
            outage = self._planned_outage(env)
            if outage:
                # #270: the silence belongs to the backend, not the agent.
                # A journalled planned outage (operator drain, or a window
                # claim that drains a resource this session's model depends
                # on) makes the agent unable to answer: the correction
                # would be a doomed retry and the fence would burn an
                # attempt for a scheduled event. Pause the inactivity
                # accounting - the grace clock restarts from the moment the
                # resource is usable again. Lease renewal above, gone-
                # session fencing, and reconciler expiry are untouched.
                # #286: the pause is BOUNDED and skipped for the ticket's
                # own open window. Unbounded, a completed idle worker
                # holding the drained resource deadlocked the window
                # drain gate behind it forever (its holds never release
                # because finalization never runs). Past the bound the
                # settled turn finalizes from its worktree (controller-
                # side collection needs no model service) and releases;
                # a holder frozen by its OWN window takes the normal
                # completion path immediately instead. Queued waiters
                # are unaffected: the window-wait branch below still
                # defers them after this block.
                own_lanes = (resources_mod.ticket_open_window(
                    self.c.state().resource_ledger, tid)
                    if t is not None else [])
                own_window = any(
                    outage == lane
                    or outage in cap.resource_drains(lane)
                    for lane in own_lanes)
                if not own_window:
                    bound = max(grace + cgrace, int(self.c.lease_ttl) // 3)
                    since_raw = str(lc.get("outage_since") or "")
                    since = None
                    if since_raw:
                        try:
                            since = _parse(since_raw)
                        except (ValueError, TypeError):
                            since = None
                    if since is None:
                        lc["outage_since"] = _fmt(now)
                        lc["idle_since"] = _fmt(now)
                        lc.pop("nudged_at", None)
                        self._lc_write(name, lc)
                        continue
                    if (now - since).total_seconds() < bound:
                        if lc.get("idle_since") != _fmt(now) \
                                or "nudged_at" in lc:
                            lc["idle_since"] = _fmt(now)
                            lc.pop("nudged_at", None)
                            self._lc_write(name, lc)
                        continue
                    lc.pop("outage_since", None)
                    lc["idle_since"] = since_raw
                    lc.pop("nudged_at", None)
                    self._lc_write(name, lc)
            elif lc.pop("outage_since", None) is not None:
                self._lc_write(name, lc)
            if kind == "worker" and t is not None \
                    and self._own_window_active(t):
                # #287: settled turn, own window in its active phase: a
                # device workload may still be live under the window
                # (e.g. a long driver the agent launched before its turn
                # settled). Finalizing would submit-refuse (open window,
                # #267) and convert to an infra attempt-fail beside the
                # live payload. Defer like a queue waiter: clock pauses,
                # lease renews above while the lane is active, one
                # prompt per window tells the agent to close when done.
                # A reserved-but-never-acquired window (phase free) does
                # not defer here; its refusal throttles in the outcome
                # path below instead (#286 timed-out-wait shape).
                if lc.get("idle_since") != _fmt(now) or "nudged_at" in lc:
                    lc["idle_since"] = _fmt(now)
                    lc.pop("nudged_at", None)
                    self._lc_write(name, lc)
                self._prompt_own_window_once(t, name)
                continue
            if kind == "worker" and self._window_wait_pending(t, name, epoch):
                # #281: idle because the required window is still queued,
                # not finished. Auto-submitting here would release the
                # lease, silently drop the durable queue place, and send
                # the ticket to review without its device evidence. Pause
                # the inactivity accounting exactly like a planned outage:
                # the grace clock restarts when the wait ends (acquire,
                # cancel, fail, or expiry), and heartbeat renewal above
                # keeps the lease alive meanwhile.
                if lc.get("idle_since") != _fmt(now) or "nudged_at" in lc:
                    lc["idle_since"] = _fmt(now)
                    lc.pop("nudged_at", None)
                    self._lc_write(name, lc)
                continue
            if st == "done" and not lc.get("worked"):
                # A completed turn proves the prompt was accepted (some
                # TUIs finish between two polls and never show `working`).
                lc["worked"] = 1
                self._lc_write(name, lc)
            idle_since = lc.get("idle_since", "")
            if not idle_since:
                lc["idle_since"] = _fmt(now)
                self._lc_write(name, lc)
                continue
            idle_age = (now - _parse(idle_since)).total_seconds()
            if kind == "worker":
                # The controller builds the implementer submission from the
                # clone once the turn has settled for the grace period; the
                # transition lands as `submit` or a substantive `attempt-fail`.
                if idle_age >= grace:
                    if (t is not None and self._no_work_shape(intent, t)
                            and not lc.get("worked")
                            and not env.get("correct")):
                        # Idle since launch with an empty tree: the task was
                        # never taken (prompt lost to a loading TUI or an
                        # update dialog). A corrective re-prompt may still
                        # land; name the real shape either way (#169).
                        if self._correct_no_submit(
                                name, intent, t,
                                why="prompt not accepted: session idle "
                                    "since launch, no working turn ever "
                                    "observed"):
                            acts.append(name)
                            continue
                        self._protocol_fail(
                            name, intent, t,
                            "prompt not accepted: session idle since "
                            "launch, no working turn ever observed")
                        acts.append(name)
                        continue
                    if (t is not None and self._no_work_shape(intent, t)
                            and self._correct_no_submit(
                                name, intent, t,
                                why="the previous turn ended with no "
                                    "changes, no commits and no recorded "
                                    "outcome")):
                        # #159: "ended, produced nothing" gets its one
                        # corrective turn before the attempt is burned.
                        acts.append(name)
                        continue
                    try:
                        res = agent_worker.finalize_implement(
                            self.c.f.root, self.c.f.repo, self.bin, tid, epoch,
                            str(env.get("worker") or f"w-{_slug(tid)}"),
                            str(env.get("model", "")), str(intent.get("cwd") or ""),
                            base=self.target,
                            sub_gates=list(
                                self.c.capacity.integration_submission_gates),
                            gate_timeout=self.c.capacity.integration_timeout,
                            allow_zero_diff=bool(t is not None and
                                                 t.contract.get(
                                                     "evidence_only")))
                    except Exception as e:  # noqa: BLE001
                        self._protocol_fail(
                            name, intent, t, f"controller finalize failed: {e}")
                        acts.append(name)
                    else:
                        # #208: retire only once a submit/attempt-fail is
                        # journalled; a refused transition retries or
                        # becomes attempt-fail(infra) with the CLI's text
                        worker = str(env.get("worker") or f"w-{_slug(tid)}")
                        if self._finalize_worker_outcome(
                                name, intent, t, tid, epoch, worker, res):
                            self._retire_agent(name, intent)
                            acts.append(name)
                continue
            if kind == "recover":
                # Same controller-side finalize for an integration resolver:
                # commit the reconciliation, verify parents/scope/markers,
                # publish the resolution. A rejected resolution is a protocol
                # failure: bounded guard, no implementation charge.
                if idle_age >= grace:
                    integ = (t.integration or {}) if t is not None else {}
                    try:
                        ok, note, _sha = agent_worker.finalize_resolution(
                            self.c.f.root, self.c.f.repo, self.bin, tid,
                            str(env.get("worker") or name),
                            str(intent.get("cwd") or ""),
                            str(integ.get("impl_commit") or ""),
                            str(env.get("base") or integ.get("base") or ""),
                            list(integ.get("conflict_paths") or []),
                            model=str(env.get("model") or ""))
                    except Exception as e:  # noqa: BLE001
                        ok, note = False, f"finalize failed: {e}"
                    if ok:
                        from . import worktree as _wt
                        _wt.cleanup(str(intent.get("cwd") or ""))
                        self._retire_agent(name, intent)
                    else:
                        self._protocol_fail(name, intent, t,
                                            f"resolution rejected: {note}")
                    acts.append(name)
                continue
            cmd = self._submission_command(kind, t, name=name, epoch=epoch,
                                           env=env)
            if kind in ("review", "approve"):
                # The intent pinned its model at launch time; capacity,
                # profiles and the ticket's own independence targets can
                # change under it. A recorded model the controller will
                # mechanically refuse is not retryable - retire now (this
                # tick re-dispatches below with a fresh selection) rather
                # than nudging the agent toward a doomed command. #152
                blocked = self._verdict_blocked(kind, t,
                                                str(env.get("model") or ""))
                if blocked:
                    self._protocol_fail(name, intent, t,
                                        f"recorded model cannot verdict: {blocked}")
                    acts.append(name)
                    continue
            nudged_at = lc.get("nudged_at", "")
            if not nudged_at:
                if idle_age >= grace and cmd:
                    try:
                        self.agents.prompt(
                            name, "You finished this turn without recording "
                            "your decision. Run exactly this command now, "
                            "replacing only the decision word and the "
                            f"reason/finding text, then stop:\n{cmd}")
                        self._lc_write(name, {"idle_since": idle_since,
                                              "nudged_at": _fmt(now)})
                    except Exception:  # noqa: BLE001 - death caught next read
                        pass
                continue
            if (now - _parse(nudged_at)).total_seconds() >= cgrace:
                self._protocol_fail(name, intent, t,
                                    "no valid submission after one correction")
                acts.append(name)
        # Pointerless claims (issue #135): an `implementing` ticket whose
        # session has no intent record. The intent is normally the pointer;
        # if it vanished (crash recovery, or removal before a transition
        # landed), the committed work and evidence in the worktree are
        # invisible to the loop above. A confirmed-gone session is finalized
        # from the clone: committed work and the evidence file submit as they
        # are, and an attempt that produced nothing is fenced. A session that
        # cannot be proven dead is never seized - it surfaces as a blocker
        # instead of idling silently.
        by_sess = self.intents.by_session()
        notes = read_orphans(self.c.f)
        for t in list(state.tickets.values()):
            if t.status != "implementing":
                continue
            sess = str(t.session or "")
            if not sess:
                continue
            key = f"{t.id}|e{t.lease_epoch}"
            st = self.agents.status(sess)
            if sess in by_sess:
                if st != "gone":
                    notes.pop(key, None)   # pointer recovered, session live
                continue
            if st == "gone" and not (t.quarantined or t.held) \
                    and str(t.contract.get("kind", "")) not in (
                        "validation", "acceptance"):
                # #159: this attempt's corrective session owns its outcome.
                # When the retired worker's pointer vanishes, the sweep must
                # not finalize over a live correction - that burned the very
                # attempt the corrective turn was working on (sampler e2e).
                rec = read_corrections(self.c.f).get(key) or {}
                corr_sess = str(rec.get("agent") or "")
                if corr_sess and (corr_sess in by_sess
                                  or self.agents.live(corr_sess)):
                    continue
                acts.append(f"orphan-finalize:{t.id}")
                clone = str(worktree.path_for(self.c.f.repo, t.id,
                                              t.lease_epoch))
                err = ""
                try:
                    rc, err = agent_worker.finalize_implement(
                        self.c.f.root, self.c.f.repo, self.bin, t.id,
                        t.lease_epoch,
                        str(t.leased_to or f"w-{_slug(t.id)}"),
                        str(t.model or ""), clone, base=self.target,
                        sub_gates=list(
                            self.c.capacity.integration_submission_gates),
                        gate_timeout=self.c.capacity.integration_timeout,
                        allow_zero_diff=bool(
                            t.contract.get("evidence_only")))
                except Exception as e:  # noqa: BLE001 - surfaced, retried next tick
                    rc, err = -1, str(e)
                state = self.c.state()
                t2 = state.get(t.id)
                if t2 is None or t2.status != "implementing" \
                        or t2.lease_epoch != t.lease_epoch:
                    continue      # recovery landed; the stale note drops below
                if rc > 0:
                    # #208: the sweep has no intent to retire, but the
                    # refusal must still become a journalled outcome -
                    # attempt-fail(infra) with the CLI's text - not just a
                    # note file the operator has to find. rc < 0 is an
                    # exception: the note stands and the sweep retries.
                    if self._finalize_worker_outcome(
                            sess, {"cwd": clone, "lease_epoch": t.lease_epoch},
                            t2, t.id, t.lease_epoch,
                            str(t2.leased_to or f"w-{_slug(t.id)}"),
                            (rc, err)):
                        notes.pop(key, None)
                        continue
                notes[key] = {**(notes.get(key) or {}), "agent": sess,
                              "reason": err or self._finalize_refusal_note(
                                  t, clone, rc),
                              "at": _fmt(_parse(now_utc()))}
                continue
            acts.append(f"orphan:{t.id}")
            notes[key] = {**(notes.get(key) or {}), "agent": sess,
                          "reason": f"session {st} with no intent",
                          "at": _fmt(_parse(now_utc()))}
        for k in list(notes):
            tt = state.get(k.split("|", 1)[0])
            if tt is None or tt.status != "implementing" \
                    or k.split("|", 1)[1] != f"e{tt.lease_epoch}":
                notes.pop(k)      # resolved or superseded
        d = self.c.f.state / "lifecycle"
        d.mkdir(parents=True, exist_ok=True)
        fs.atomic_write(d / "orphans.json", json.dumps(notes, sort_keys=True))
        return acts

    # -- lifecycle bookkeeping (mutable runner notes, not journal truth) ---
    def _lc_path(self, name: str) -> Path:
        d = self.c.f.state / "lifecycle"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{name}.json"

    def _lc_read(self, name: str) -> dict:
        try:
            return json.loads(self._lc_path(name).read_text())
        except (OSError, ValueError):
            return {}

    def _lc_write(self, name: str, data: dict) -> None:
        fs.atomic_write(self._lc_path(name), json.dumps(data, sort_keys=True))

    def _lc_clear(self, name: str) -> None:
        try:
            self._lc_path(name).unlink()
        except OSError:
            pass

    def _orphan_note(self, t, agent: str, reason: str) -> None:
        key = f"{t.id}|e{t.lease_epoch}"
        notes = read_orphans(self.c.f)
        notes[key] = {**(notes.get(key) or {}), "agent": agent,
                      "reason": reason, "at": _fmt(_parse(now_utc()))}
        d = self.c.f.state / "lifecycle"
        d.mkdir(parents=True, exist_ok=True)
        fs.atomic_write(d / "orphans.json", json.dumps(notes, sort_keys=True))

    def _assess_first(self) -> tuple[bool, set, bool]:
        """#277: should this tick dispatch pending reviews/approvals/
        integration before new implementation claims? True when assessment
        backlog exists and no claimable implement ticket has already been
        deferred twice by assessment-first ticks (aging bound: implements
        are delayed, never starved - and implements still run later in
        the same tick with remaining slots). Returns (first, claimable
        implement ids, backlog_present)."""
        try:
            st = self.c.state()
        except Exception:  # noqa: BLE001 - ordering must never break a tick
            return False, set(), False
        if getattr(st, "admission", "") != "running":
            return False, set(), False
        backlog = any(t.status in ("review_ready", "approval_ready",
                                   "merge_ready")
                      and not t.held and not t.quarantined
                      for t in st.tickets.values())
        if not backlog:
            return False, set(), False
        try:
            ready = eligibility.claimable(st)
        except Exception:  # noqa: BLE001
            ready = []
        ids = {t.id for t in ready}
        defers = self._lc_read("assess_defer")
        aged = any(int(defers.get(i, 0) or 0) >= 2 for i in ids)
        return (not aged), ids, True

    def _assess_defer_update(self, claimable_ids: set,
                             backlog_present: bool) -> None:
        """#277: aging bookkeeping for _assess_first. Claimable implements
        that did not launch while backlog existed accrue deferral; two
        deferrals restore implement-first order next tick."""
        defers = self._lc_read("assess_defer")
        if not backlog_present:
            if defers:
                self._lc_write("assess_defer", {})
            return
        st = self.c.state()
        dirty = False
        for tid in list(defers):
            if tid not in claimable_ids:
                defers.pop(tid, None)
                dirty = True
        for tid in claimable_ids:
            t = st.tickets.get(tid)
            if t is not None and t.status == "proposed" and not t.leased_to:
                defers[tid] = int(defers.get(tid, 0) or 0) + 1
                dirty = True
            elif tid in defers:
                defers.pop(tid, None)
                dirty = True
        if dirty:
            self._lc_write("assess_defer", defers)

    def _window_yields(self) -> list[str]:
        """#277: cooperative yield advisories. An open execution window
        held past the lane's fairness horizon while displaced assessment
        backlog waits gets ONE advisory per window: a visible decision, a
        lifecycle note, and a best-effort prompt to the holder session.
        Advisory only - the holder closes at its next safe boundary if it
        can; nothing here fences, expires, or preempts it (the existing
        max-hold wedge and lease fencing remain the safety mechanisms).
        Fairness limits: a holder that cannot safely yield keeps the lane
        until its workload phase ends or safety expiry intervenes; the
        decision records that openly."""
        cap = self.c.capacity
        st = self.c.state()
        notes = self._lc_read("window_yielded")
        dirty = False
        out: list[str] = []
        open_keys: set[str] = set()
        for lane, sess, w in resources_mod.open_windows(st.resource_ledger):
            fair = cap.resource_window_fairness_secs(lane)
            if fair <= 0:
                continue
            drains = [d for d in cap.resource_drains(lane) if d != lane]
            if not drains:
                continue
            backlog = resources_mod.lane_displaced(
                st, cap, lane, drains, exclude_ticket=w.get("ticket"))
            if not backlog:
                continue
            try:
                opened = _parse(str(w.get("at") or ""))
            except (ValueError, TypeError):
                continue
            if (_parse(now_utc()) - opened).total_seconds() < fair:
                continue
            key = f"{lane}:{sess}:{w.get('at')}"
            open_keys.add(key)
            if key in notes:
                continue
            notes[key] = {"ticket": str(w.get("ticket") or ""),
                          "resource": lane,
                          "backlog": [t.id for t in backlog][:6],
                          "at": now_utc()}
            dirty = True
            out.append(f"yield:{lane}:{w.get('ticket')}")
            names = ", ".join(t.id for t in backlog[:5])
            try:
                self.c.decision_open(
                    f"winyield-{lane}-{sess}",
                    {"id": f"window-yield:{lane}", "kind": "window",
                     "severity": "warning",
                     "subject": (f"lane {lane} window displaces provider "
                                 f"work ({names})"),
                     "reason": (f"ticket {w.get('ticket')} has held {lane} "
                                f"past the {fair}s fairness horizon while "
                                f"assessment work depending on drained "
                                f"provider(s) {drains} waits. This is "
                                f"advisory: cooperative yield at the next "
                                f"safe workload boundary is requested; no "
                                f"forced preemption applies"),
                     "tickets": [str(w.get("ticket") or "")]
                                + [t.id for t in backlog[:5]],
                     "actions": ["close the window at the next safe "
                                 "workload boundary and reacquire with "
                                 "'codic window open --wait' afterwards",
                                 "or keep the window while yielding is "
                                 "unsafe and note why"]},
                    actor=CONT)
            except Rejection:
                pass    # decision already open for this lane
            if self.agents is not None:
                try:
                    if self.agents.live(sess):
                        self.agents.prompt(
                            sess,
                            "\n\n## WINDOW YIELD ADVISORY (#277)\n"
                            f"Assessment work ({names}) is waiting for "
                            f"provider(s) {drains} drained by your window "
                            f"on {lane}. Advisory only, not a fence: close "
                            "the window at your next safe workload "
                            "boundary if you can (finish the current "
                            "device phase first), then reacquire. You "
                            "will be prompted once per window.\n")
                except Exception:  # noqa: BLE001 - advisory is best-effort
                    pass
        for k in list(notes):
            if k not in open_keys:
                notes.pop(k, None)
                dirty = True
        if dirty:
            self._lc_write("window_yielded", notes)
        return out

    def _planned_outage(self, env: dict) -> str:
        """#270: name a journalled planned outage covering a resource this
        session's model depends on (model.depends_on / provider.depends_on).
        Two journalled shapes count: a drained dependency (operator drain or
        a claim-time window that marked its lane's drains), and an open
        execution-scoped window on a lane whose `drains` include the
        dependency - the window's pre-exec hook is what stops the service,
        and the lane's drain list is the journalled promise it will.
        Quarantine is NOT planned unavailability and does not pause; the
        lease deadline stays the backstop for any long outage."""
        model = str(env.get("model") or "")
        if not model:
            return ""
        cap = self.c.capacity
        deps = set(fc.model_resources(cap, model))
        if not deps:
            return ""
        ledger = self.c.state().resource_ledger
        for r in sorted(deps):
            if (ledger.get(r) or {}).get("drained"):
                return r
        for lane, _session, _w in resources_mod.open_windows(ledger):
            if deps & set(cap.resource_drains(lane)):
                return lane
        return ""

    def _drain_gate_exclusions(self, state, lanes, opener_ticket) -> set:
        """#284: tickets whose drain-target holdings must not gate a
        window supervisor's launch on `lanes`: the opener itself plus
        every ticket queued for any of those lanes. Queued agents are
        parked behind their own durable place and cannot finish or
        release without the window; counting them deadlocks the
        supervisor behind its own waiters."""
        out = {str(opener_ticket)} if opener_ticket else set()
        for lane in lanes or []:
            e = state.resource_ledger.get(str(lane)) or {}
            for q in e.get("window_queue") or []:
                if q.get("ticket"):
                    out.add(str(q["ticket"]))
        return out

    def _window_head_prompts(self) -> list[str]:
        """#284: wake an idle-ended queue head. An agent blocked inside
        `window open --wait` resumes by itself when its turn opens; an
        agent that ended its turn idle holding the durable place is
        never prompted by anyone (finalization defers silently, #281),
        so it parks at the head in front of every waiter behind it.
        When the head's session has settled idle/done, the lane has no
        open window, no holders, and is not fenced, prompt it once per
        headship (lane/session/epoch/queued-at) to open now. Advisory
        only: the controller fence and FIFO admission still decide."""
        if self.execution != "real" or self.agents is None:
            return []
        cap = self.c.capacity
        st = self.c.state()
        notes = self._lc_read("window_head_notified")
        dirty = False
        out: list[str] = []
        open_keys: set[str] = set()
        for lane, e in sorted(st.resource_ledger.items()):
            q = list(e.get("window_queue") or [])
            if not q:
                continue
            head = q[0]
            tid = str(head.get("ticket") or "")
            sess = str(head.get("session") or "")
            t = st.get(tid)
            if (t is None or t.status != "implementing"
                    or t.quarantined or t.held or t.session != sess
                    or int(head.get("epoch", -1)) != int(t.lease_epoch)):
                continue
            if e.get("windows") or e.get("holders"):
                continue        # lane held or reserved: head waits its turn
            if e.get("phase") not in ("free", "ready"):
                continue        # fenced/restoring: nothing to open yet
            key = f"{lane}:{sess}:{head.get('epoch')}:{head.get('at')}"
            open_keys.add(key)
            if key in notes:
                continue
            try:
                status = self.agents.status(sess)
            except Exception:  # noqa: BLE001 - advisory is best-effort
                continue
            if status not in ("idle", "done"):
                continue        # working/blocked: parked in --wait, resumes itself
            notes[key] = {"ticket": tid, "resource": lane,
                          "session": sess, "at": now_utc()}
            dirty = True
            out.append(tid)
            worker = str(t.leased_to or "")
            pre = f"{sys.executable} {self.bin} --codic {self.c.f.root} window"
            try:
                self.agents.prompt(
                    sess,
                    "\n\n## WINDOW QUEUE HEAD (#284)\n"
                    f"You are at the head of the durable FIFO queue for "
                    f"lane `{lane}` and the lane is currently free. Run "
                    f"now: `{pre} open {tid} --resource {lane} "
                    f"--worker {worker} --epoch {int(t.lease_epoch)} "
                    f"--wait {cap.resource_window_wait_timeout(lane)}` "
                    "(a fairness-recovery refusal keeps retrying inside "
                    "--wait with your place intact). If you no longer "
                    f"need the window, cancel instead: `{pre} cancel "
                    f"{tid} --resource {lane} --worker {worker} "
                    f"--epoch {int(t.lease_epoch)}` so the next waiter "
                    "can proceed.\n")
            except Exception:  # noqa: BLE001 - advisory is best-effort
                pass
        for k in list(notes):
            if k not in open_keys:
                notes.pop(k, None)
                dirty = True
        if dirty:
            self._lc_write("window_head_notified", notes)
        return out

    def _own_windows(self, t) -> list:
        """#287: (lane, window-record) pairs this ticket currently holds
        open as execution windows."""
        if t is None:
            return []
        st = self.c.state()
        out = []
        for lane in resources_mod.ticket_open_window(
                st.resource_ledger, t.id):
            e = st.resource_ledger.get(lane) or {}
            for _sess, w in (e.get("windows") or {}).items():
                if str(w.get("ticket")) == str(t.id):
                    out.append((lane, w))
        return out

    def _own_window_active(self, t) -> bool:
        """#287: this ticket holds an open window whose lane is in its
        active phase (acquiring/ready): a device workload may be live
        under it even when the agent turn has settled."""
        if t is None:
            return False
        st = self.c.state()
        return any((st.resource_ledger.get(lane) or {}).get("phase")
                   in ("acquiring", "ready")
                   for lane, _w in self._own_windows(t))

    def _prompt_own_window_once(self, t, session: str) -> None:
        """#287: tell a settled own-window holder once per window that
        finalization is deferred until it closes the window, instead
        of freezing silently behind its own window (#286 shape) or
        being finalized under a live workload. Best-effort advisory."""
        if t is None or self.agents is None:
            return
        notes = self._lc_read("own_window_deferred")
        dirty = False
        live_keys = set()
        for lane, w in self._own_windows(t):
            key = f"{lane}:{session}:{w.get('at')}"
            live_keys.add(key)
            if key in notes:
                continue
            notes[key] = {"ticket": str(t.id), "resource": lane,
                          "at": now_utc()}
            dirty = True
            worker = str(t.leased_to or "")
            pre = f"{sys.executable} {self.bin} --codic {self.c.f.root} window"
            try:
                self.agents.prompt(
                    session,
                    "\n\n## WINDOW STILL OPEN (#287)\n"
                    f"Your execution window on `{lane}` is still open, "
                    "so finalization is deferred until you close it "
                    "(submission is refused while a window is open). "
                    f"When the device workload is done, close it: "
                    f"`{pre} close {t.id} --resource {lane} "
                    f"--worker {worker} --epoch {int(t.lease_epoch)}` "
                    "and then submit. If the workload is still running, "
                    "keep waiting: your lease renews while the lane is "
                    "active. You will be prompted once per window.\n")
            except Exception:  # noqa: BLE001 - advisory is best-effort
                pass
        for k in list(notes):
            if k not in live_keys:
                notes.pop(k, None)
                dirty = True
        if dirty:
            self._lc_write("own_window_deferred", notes)

    @staticmethod
    def _advisory_eligible(t, digest: str) -> bool:
        """Approved plan: one automatic advisory attempt per ticket/full
        digest, journal-projected. Eligible iff no launch recorded at
        this digest and no verdict at this digest, or a maintainer
        chain_clear retry for this digest postdates the last launch
        and any verdict then recorded. Consumption is retained per
        digest (A->B->A never restores A's attempt); absence of
        projection fields is fail-closed (no retry)."""
        launches = getattr(t, "advisory_launches", None) or {}
        retries = getattr(t, "advisory_retries", None) or {}
        verdicts = getattr(t, "advisory_verdicts", None) or {}
        if digest not in launches and digest not in verdicts:
            return True
        launched_seq = int(launches.get(digest, -1))
        retry_seq = int(retries.get(digest, -1))
        if retry_seq <= launched_seq:
            return False
        vseq = int((verdicts.get(digest) or {}).get("seq", -1))
        return vseq < retry_seq

    def _advisory_pending(self, t, intent) -> bool:
        """Approved plan: an advisory scope intent settles only on its
        OWN ticket.qualified event (exact op id, this ticket, current
        full digest via the advisory_verdicts projection). The prior
        verdict's scoped_digest match never retires a retry session.
        Claim (status change) and amend (digest change) lapse the
        exception to the generic cleanup paths."""
        if t is None or t.status != "proposed":
            return False
        env = (intent or {}).get("env") or {}
        op = str(env.get("advisory_op_id") or "")
        digest = str(env.get("advisory_digest") or "")
        if not op or not digest:
            return False
        if contracts.digest(t.contract) != digest:
            return False
        v = (t.advisory_verdicts or {}).get(digest) or {}
        return str(v.get("op_id") or "") != op

    def _window_wait_pending(self, t, session: str, epoch: int) -> bool:
        """#281: this lease holds a durable FIFO place for a required
        execution window that has not been acquired yet. The worker going
        idle while queued is waiting, not finished: idle finalization
        must defer (controller submit refuses the same state)."""
        if t is None:
            return False
        for _rname, q in resources_mod.ticket_window_wait(
                self.c.state().resource_ledger, t.id):
            if q.get("session") == session \
                    and int(q.get("epoch", -1)) == int(epoch):
                return True
        return False

    @staticmethod
    def _launch_deterministic(e: Exception) -> bool:
        """#271: a failure that repeats identically for identical inputs.
        E2BIG (argument list too long) is the observed one: no retry can
        succeed until the inputs or the transport change."""
        return isinstance(e, OSError) and getattr(e, "errno", None) == errno.E2BIG

    def _launch_halt(self, kind: str, t, e: Exception) -> bool:
        """#271: classify a stage launch failure. Deterministic failures
        bump the stage guard (bounded: GUARD_CAP identical retries, then
        the stage stops re-dispatching until an evidence change or
        `codic attempts clear`) and open one visible decision naming the
        cause - never an endless silent retry loop. Transient failures
        return False and stay on the existing per-stage retry path."""
        if not self._launch_deterministic(e):
            return False
        self._guard_bump(kind, t)
        try:
            self.c.decision_open(
                f"launchhalt-{kind}-{t.id}",
                {"id": f"launch-halt:{kind}:{t.id}", "kind": "infra",
                 "severity": "warning",
                 "subject": (f"ticket {t.id}: {kind} launch halted "
                             "(deterministic failure)"),
                 "reason": (f"launch failed deterministically: {repr(e)[-300:]}"
                            " - retrying identical inputs cannot succeed"),
                 "tickets": [str(t.id)],
                 "actions": [
                     "shrink [context] budgets or the ticket's diff if the "
                     "failure names an argument-size limit",
                     f"codic attempts clear {t.id} re-arms the stage",
                     "or amend the ticket: new inputs re-arm the stage"]},
                actor=CONT)
        except Rejection:
            pass   # decision already open for this stage
        return True

    def _launch_failed(self, tid: str, reason: str) -> None:
        """One more consecutive launch failure for this ticket. At
        model.LAUNCH_LIMIT the scheduler stops claiming it and the blocker
        surfaces the cause (issue #140): attempts stop burning, a human
        repairs the environment, `codic launch clear` resumes claims."""
        notes = read_launch_failures(self.c.f)
        rec = notes.get(tid) or {"count": 0}
        rec["count"] = int(rec.get("count") or 0) + 1
        rec["reason"] = str(reason)[-400:]
        rec["at"] = _fmt(_parse(now_utc()))
        notes[tid] = rec
        self._lc_write("launch", notes)

    def _launch_ok(self, tid: str) -> None:
        notes = read_launch_failures(self.c.f)
        if tid in notes:
            del notes[tid]
            self._lc_write("launch", notes)

    def _guards_path(self) -> Path:
        d = self.c.f.state / "lifecycle"
        d.mkdir(parents=True, exist_ok=True)
        return d / "guards.json"

    def _guards_read(self) -> dict:
        try:
            return json.loads(self._guards_path().read_text())
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _guard_key(kind: str, t) -> str:
        return f"{kind}:{getattr(t, 'id', '?')}:{(getattr(t, 'evidence', '') or '')[:12]}"

    def _stage_guarded(self, kind: str, t) -> bool:
        """A stage that produced GUARD_CAP protocol failures at the same
        evidence stops being re-dispatched and waits for the maintainer;
        any evidence change opens a fresh key."""
        return int(self._guards_read().get(self._guard_key(kind, t), 0)) >= self.GUARD_CAP

    def _scope_blocked(self, t) -> bool:
        # #169: GUARD_CAP consecutive launch failures on THIS contract stop
        # the retries; the ticket proceeds on its generic contract until an
        # amendment (new digest) or `codic attempts clear` re-arms scoping.
        rec = read_scope_retries(self.c.f).get(str(t.id)) or {}
        return (str(rec.get("digest", "")) == contracts.digest(t.contract)
                and int(rec.get("count", 0)) >= self.GUARD_CAP)

    def _scope_retry_bump(self, t) -> int:
        notes = read_scope_retries(self.c.f)
        d = contracts.digest(t.contract)
        rec = notes.get(str(t.id)) or {}
        n = int(rec.get("count", 0)) + 1 if str(rec.get("digest", "")) == d \
            else 1
        notes[str(t.id)] = {"digest": d, "count": min(n, self.GUARD_CAP),
                            "at": _fmt(_parse(now_utc()))}
        fs.atomic_write(Path(self.c.f.state) / "lifecycle"
                        / "scope_retries.json",
                        json.dumps(notes, sort_keys=True))
        return n

    def _guard_bump(self, kind: str, t) -> None:
        guards = self._guards_read()
        key = self._guard_key(kind, t)
        # The counter only matters up to GUARD_CAP; letting it grow (observed
        # 273 on one key) hides the real number and never changes semantics.
        guards[key] = min(int(guards.get(key, 0)) + 1, self.GUARD_CAP)
        fs.atomic_write(self._guards_path(), json.dumps(guards, sort_keys=True))

    def _terminate_session(self, name: str) -> None:
        """#263: stop a session everywhere it can exist. Pane close is the
        first attempt, never the last: a server-hosted agent survives it and
        keeps working with no lease behind it (observed: 70 minutes of device
        windows after revocation). The project's [harness] abort_command is
        the mechanism that reaches the server-side session."""
        if self.agents is not None:
            try:
                self.agents.stop(name)
            except Exception:  # noqa: BLE001 - best-effort
                pass
        else:
            try:
                self.backend.terminate(name)
            except Exception:  # noqa: BLE001
                pass
        note = backend_mod.run_abort_hook(self.c.capacity, name, self.c.f.root)
        if note:
            print(f"runner: {note}", file=sys.stderr)

    def _retire_agent(self, name: str, intent: dict) -> None:
        try:
            self.agents.stop(name)
        except Exception:  # noqa: BLE001
            pass
        clear = getattr(self.agents, "clear_spool", None)
        if clear:   # #271: the session is done with its spooled prompt
            clear(name)
        backend_mod.run_abort_hook(self.c.capacity, name, self.c.f.root)
        clone = str(intent.get("cwd") or "")
        if ("/.codic/state/reviews/" in clone
                or "/.codic/state/recoveries/" in clone):
            from . import worktree
            try:
                worktree.cleanup(clone)
            except Exception:  # noqa: BLE001
                pass
        # The intent is reconciled (landed, superseded or fenced): retire it.
        # A dead intent left behind is re-processed every tick: the guard
        # re-inflates past any cap, and a retry's stable op id no-ops
        # against the stale record instead of recording the new action.
        op = str(intent.get("op_id") or "")
        if op:
            try:
                self.intents.remove(op)
            except Exception:  # noqa: BLE001 - never block retirement
                pass
        self._lc_clear(name)
        # #198: the gone-observation counters are keyed by session name;
        # a re-dispatch under the same name must start from zero
        miss_clear(self.c.f, name, who="finalize")
        miss_clear(self.c.f, name, who="sweep")

    def _unsubmitted_commit(self, intent: dict) -> str:
        """A commit ahead of the attempt's base in the intent's clone (''
        when there is none or git cannot answer): the work an agent left
        behind that no submission references (#161)."""
        cwd = str(intent.get("cwd") or "")
        base = str((intent.get("env") or {}).get("base") or "")
        if not cwd or not base:
            return ""
        try:
            cp = subprocess.run(["git", "-C", cwd, "rev-list", "--max-count=1",
                                 f"{base}..HEAD"], capture_output=True,
                                text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            return ""
        lines = (cp.stdout or "").strip().splitlines()
        return lines[0] if cp.returncode == 0 and lines else ""

    def _record_orphan(self, t, intent: dict, sha: str, why: str) -> None:
        try:
            self.c.work_orphaned(
                f"orph-{t.id}-{intent.get('lease_epoch')}-{sha[:12]}", t.id,
                lease_epoch=int(intent.get("lease_epoch") or 0), commit=sha,
                cwd=str(intent.get("cwd") or ""), reason=why, actor=CONT)
        except Rejection:
            pass

    def _reclaim_zombie(self, tid: str, epoch: int, session: str,
                        worker: str) -> bool:
        """#227: re-attach a zombie lease for the pane the journal still
        names as the current attempt. All shape enforcement lives in
        controller.lease_reclaim (implementing, unfenced, lease-less, same
        epoch, same session); this returns whether the journal moved."""
        if not worker:
            return False
        try:
            self.c.lease_reclaim(f"reclaim-{tid}-{epoch}", tid, worker=worker,
                                 lease_epoch=epoch, session=session,
                                 actor=CONT)
        except Rejection:
            return False
        return True

    def _protocol_fail(self, name: str, intent: dict, t, why: str) -> None:
        """A session finished or died with no valid submission. This is a
        protocol failure: fence through the existing repair/requeue path. It
        is never a substantive engineering rejection, never a profile
        escalation, and a late submission can only land via the normal
        fenced transition (or be refused as stale).

        The transition lands BEFORE the intent is retired. Retiring first and
        then losing the transition to a refusal (quarantine, held) deleted the
        only pointer to a live worktree and left the ticket `implementing`
        with no agent and no blocker (T24, issue #135). A refused worker
        transition keeps the intent, records an orphan note for the blocker
        surface, and bounds re-fencing through the guard counter."""
        kind = str(intent.get("kind") or "")
        tid = str(intent.get("ticket") or "")
        env = intent.get("env") or {}
        # #274: an attempt that dies with a window open must stop its host
        # workload BEFORE the failure is journalled: the release path then
        # asks the restore hooks to verify a device whose workload was told
        # to stop (pane close + the project's abort hook, #263), instead of
        # a device still physically held by a survivor of the dead attempt.
        if t is not None and resources_mod.ticket_open_window(
                self.c.state().resource_ledger, tid):
            self._terminate_session(name)
        if t is not None and kind != "worker":
            self._guard_bump(kind, t)
        landed = True
        if t is not None and kind in ("worker", "acceptance"):
            # #161: committed work that no submission will reference -
            # whether the lease is still ours or already expired - is
            # recorded by sha, never left as an invisible commit.
            sha = self._unsubmitted_commit(intent)
            if sha:
                self._record_orphan(t, intent, sha, why)
        try:
            if kind in ("worker", "acceptance") and t is not None \
                    and t.status == "implementing":
                worker = str(env.get("worker") or t.leased_to
                             or f"w-{_slug(tid)}")
                if kind == "worker" and env.get("correct") != "1" \
                        and not sha and self._correct_no_submit(
                            name, intent, t, why):
                    # #159: a clean exit with nothing to show for it is the
                    # one shape worth asking about again, on this lease.
                    return
                why_r = (why + " (after a corrective turn)"
                         if env.get("correct") == "1" else why)
                # #227: a zombie lease (implementing + lease None + unfenced,
                # quarantine's fence lifted by resume without a re-attach)
                # makes attempt_fail itself fence-refused - the intent was
                # kept forever on a dead pane and the ticket sat implementing
                # with no landing path. The journal still names THIS session
                # as the attempt; re-attach so the loss lands and the ticket
                # re-dispatches.
                if t.leased_to is None and not t.held and not t.quarantined \
                        and (t.session == name
                             or env.get("correct") == "1"):
                    self._reclaim_zombie(tid, t.lease_epoch, t.session, worker)
                self.c.attempt_fail(f"af-{tid}-{t.lease_epoch}", tid,
                                    worker=worker, lease_epoch=t.lease_epoch,
                                    reason=f"protocol failure: {why_r}",
                                    actor=CONT)
            elif kind != "worker":
                actor = {"review": REV, "approve": APP,
                         "scope": ARCH}.get(kind, INTEG)
                opid = (f"wend-{name}-{uuid.uuid4().hex[:8]}"
                        if kind == "scope" else f"wend-{name}")
                try:
                    self.c.worker_end(opid, name, actor=actor)
                except Rejection:
                    if kind != "scope":
                        raise
                    # #195: a refused scope worker_end means the slot is
                    # already gone - the reconcile sweep released it this
                    # same tick. The dead intent must still retire, or the
                    # one-scope-at-a-time check blocks re-qualification
                    # forever.
            # else: dead worker on a superseded ticket; nothing to fence.
        except Rejection:
            # superseded by a concurrent transition - or the ticket is still
            # fenced. For a worker claim that means the worktree is live with
            # no landing path: keep the intent, surface the condition.
            if kind in ("worker", "acceptance") and t is not None \
                    and t.status == "implementing":
                self._guard_bump(kind, t)
                self._orphan_note(t, name,
                                  f"protocol transition refused: {why}")
                landed = False
        if landed:
            self._retire_agent(name, intent)

    def _no_work_shape(self, intent: dict, t) -> bool:
        """#159's exact shape: the turn settled with no changes in the tree
        and no commit ahead of the checkout - finalize would fail the
        attempt with "agent produced no changes". The incident's sessions
        ended believing they were done; burning the attempt blind repeats
        the miss, so it gets one corrective turn first."""
        cwd = str(intent.get("cwd") or "")
        base = str((intent.get("env") or {}).get("base") or "")
        if not cwd or not base or t is None:
            return False
        try:
            dirty = subprocess.run(
                ["git", "-C", cwd, "status", "--porcelain"],
                capture_output=True, text=True, timeout=20).stdout
            ahead = subprocess.run(
                ["git", "-C", cwd, "rev-list", "--count", f"{base}..HEAD"],
                capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception:  # noqa: BLE001 - unknown is not the shape
            return False
        # The run log and the generated agent config are never content:
        # finalize deletes both before committing. The incident was exactly
        # this - a worker that treated the ticket as an evidence-only repair
        # (#128 prompt, #159 mechanism): only `.codic-evidence.md` changed.
        # `opencode.json` too (observed in the sampler e2e: every native
        # clone carries it, so the shape never matched without this).
        if t.contract.get("evidence_only"):
            # #242: for a verification-only contract the run log IS the work
            # product: zero tree changes with a filled run log is the
            # submission finalize_implement accepts, not the no-work shape.
            try:
                if (Path(cwd) / ".codic-evidence.md").read_text().strip():
                    return False
            except OSError:
                pass
        changed = {ln[3:].split(" -> ")[-1] for ln in dirty.splitlines()
                   if len(ln) > 3}
        return (all(worktree.is_session_residue(p) for p in changed)
                and ahead == "0")

    def _correct_no_submit(self, name: str, intent: dict, t,
                           why: str = "") -> bool:
        """Dispatch the one bounded protocol-correction turn for an attempt
        (#159), on its still-live lease, in its own tree. The corrective
        session is an ordinary worker intent - finalize, nudge, renewal and
        fencing apply to it unchanged - marked `correct` so a second
        silence fails the attempt with a distinguishing reason instead of
        looping. At most one turn per (ticket, lease epoch): the mark is
        written before dispatch, so a crash cannot re-ask forever. #249:
        the ticket's architect guidance and the shape that failed (`why`)
        travel into the prompt - required instructions must survive
        corrective dispatch."""
        if self.execution != "real" or self.agents is None or t is None:
            return False
        key = f"{t.id}|e{t.lease_epoch}"
        notes = read_corrections(self.c.f)
        if notes.get(key):
            return False
        try:
            remaining = _parse(t.lease_deadline) - _parse(now_utc())
        except (TypeError, ValueError):
            return False
        if remaining.total_seconds() < 120:
            return False
        clone = str(intent.get("cwd") or "")
        if not clone or not Path(clone).exists():
            return False
        cap = self.c.capacity
        env = intent.get("env") or {}
        model = str(env.get("model") or "") or (fc.select_model(cap, 
            "implementer", usage_from(self.c.state()), set(),
            ledger=self.c.state().resource_ledger) or "")
        if not model:
            return False
        worker = str(env.get("worker") or t.leased_to or f"w-{_slug(t.id)}")
        corr = f"corr-{_slug(t.id)}-e{t.lease_epoch}"[:32]
        from . import agent_worker
        try:
            if self.agents.live(corr):
                return False
            self.agents.start(corr, fc.agent_kind(cap, model), clone,
                              args=agent_worker.native_agent_args(cap, model),
                              label=_tab_label(t, "correct"))
            base_prompt = agent_worker.corrective_prompt(
                t.id, t.projection(), self._laws_text(),
                attempt_fail_cmd=self._submission_command(
                    "worker", t, name=worker, epoch=t.lease_epoch),
                guidance=self._guidance_text(t), failing_reason=why)
            self.agents.prompt(corr, base_prompt
                + self._context_section(t, base_prompt)
                + self._role_skill_text("implementer"))
        except Exception as e:  # noqa: BLE001 - fence, but never silently
            print(f"corrective turn could not start for {name}'s attempt: "
                  f"{e!r}", file=sys.stderr)
            return False
        state = self.c.state()
        for k in list(notes):
            tt = state.get(k.split("|", 1)[0])
            if tt is None or tt.status != "implementing" \
                    or k.split("|", 1)[1] != f"e{tt.lease_epoch}":
                notes.pop(k)                # resolved or superseded
        notes[key] = {"agent": corr, "was": name, "model": model,
                      "at": _fmt(_parse(now_utc()))}
        write_corrections(self.c.f, notes)
        self.intents.record(f"correct-{t.id}-{t.lease_epoch}",
                            kind="worker", ticket=t.id, session=corr,
                            cmd=[], cwd=clone,
                            env={"model": model, "worker": worker,
                                 "base": str(env.get("base") or ""),
                                 "correct": "1"},
                            lease_epoch=t.lease_epoch)
        self._retire_agent(name, intent)    # drops the dead pointer
        return True

    def _verdict_blocked(self, kind: str, t, model_id: str) -> str:
        """'' when the session's recorded actor model can still produce a
        valid verdict for this ticket; otherwise why the controller would
        refuse it. A verdict that is mechanically impossible must never be
        re-prompted - the same command fails identically forever. The agent
        is retired as a protocol failure instead, and the stage re-dispatches
        with a fresh eligibility-aware selection (#152)."""
        cap = self.c.capacity
        if not cap.enabled or t is None or not model_id:
            return ""
        if str(t.contract.get("kind", "")) == "validation":
            return ""
        if not fc.model_usable(cap, model_id):
            return f"model {model_id!r} is no longer available"
        restricted = eligibility.profile_models(
            cap, t, "reviewer" if kind == "review" else "approver")
        if restricted is not None and model_id not in restricted:
            return f"model {model_id!r} is outside the ticket's execution profile"
        if fc.pairing(cap, model_id, t.impl_model) == "prohibited":
            return f"the configured pairing prohibits {model_id!r} here"
        if kind == "approve" and fc.pairing(cap, model_id,
                                             (t.review or {}).get("model")) == "prohibited":
            return f"the configured pairing prohibits {model_id!r} against this review"
        if cap.strict_family_separation:
            fam = fc.family(cap, model_id)
            if fam and t.impl_family and fam == t.impl_family:
                return (f"model {model_id!r} shares the implementer family "
                        f"{fam!r}")
            if kind == "approve" and fam and (t.review or {}).get("family") == fam:
                return f"model {model_id!r} shares the reviewer family {fam!r}"
            # #243: a pane pinned before the resolution may share the DELTA
            # author's family; retire it early instead of letting every
            # verdict bounce off the submit-time independence check. The
            # arm mirrors _check_independence EXACTLY (#231 doctrine): same
            # strict-separation gate, same explicit-pairing-permit escape.
            _integ = t.integration or {}
            if (fam and self.c.policy.pairing_covers_deltas
                    and _integ.get("resolved")
                    and fam == _integ.get("delta_family")
                    and fc.pairing(cap, model_id,
                                    _integ.get("delta_model")) != "permitted"):
                return (f"model {model_id!r} shares the integration delta "
                        f"author family {fam!r}")
        return ""

    def _decided_index(self, kind: str) -> dict:
        """(ticket, commit, evidence digest) -> the journalled review or
        approval decision for that exact revision."""
        from codic.journal import Journal
        etype = "verdict.record" if kind == "review" else "ticket.approve"
        idx: dict = {}
        try:
            for ev in Journal(self.c.f.events_dir).read():
                if ev.type == etype:
                    p = ev.payload or {}
                    idx[(str(ev.ticket), str(p.get("review_of", "")),
                         str(p.get("evidence_digest", "")))] = p
        except Exception:  # noqa: BLE001 - unreadable journal: no replay
            return {}
        return idx

    def _replay_if_exhausted(self, kind: str, t) -> bool:
        """True when this revision's decision is already journalled, in which
        case the dispatcher must launch nothing. The submission op id is keyed
        on (ticket, commit, evidence) - correct idempotency (#132/#133) - so
        an agent dispatched for an already-decided revision can only ever
        answer duplicate-operation, forever: the nudge loop spins and the
        stage guard burns (#154). The journal is the truth about an identical
        revision: nothing changed, so the decision replays under a distinct
        `*-replay-*` op id, and any doomed session plus its launch intent are
        retired so a restart cannot resurrect them. Reachable only for state
        that predates the submit-side refusal of identical resubmissions."""
        if t.commit not in model.rejected_revisions(t):
            return False   # cheap marker gate: only rejected revisions stall
        p = self._decided_index(kind).get((t.id, t.commit, t.evidence or ""))
        if p is None:
            return False
        actor = REV if kind == "review" else APP
        for n, it in list(self.intents.by_session().items()):
            if str(it.get("ticket") or "") == t.id and it.get("kind") == kind:
                try:
                    self.c.worker_end(f"wend-{n}-{uuid.uuid4().hex[:8]}",
                                      n, actor=actor)
                except Rejection:
                    pass
                if self.agents is not None:
                    self._retire_agent(n, it)
                else:
                    try:
                        self.backend.terminate(n)
                    except Exception:  # noqa: BLE001
                        pass
                    # #263: the pane is not the session; reach the server too
                    backend_mod.run_abort_hook(self.c.capacity, n,
                                               self.c.f.root)
                    op = str(it.get("op_id") or "")
                    if op:
                        try:
                            self.intents.remove(op)
                        except Exception:  # noqa: BLE001
                            pass
        ev12 = re.sub(r"[^A-Za-z0-9]", "", str(t.evidence or ""))[:12]
        stem = "verdict" if kind == "review" else "approve"
        op = f"{stem}-replay-{t.id}-{t.commit[:8]}-{ev12}"
        try:
            if kind == "review":
                self.c.verdict(op, t.id, reviewer=str(p.get("reviewer") or ""),
                               decision=str(p.get("decision") or ""),
                               findings=list(p.get("findings") or []),
                               review_of=t.commit, model_id=p.get("model"),
                               family=p.get("family") or None, actor=actor)
            else:
                self.c.approve(op, t.id, approver=str(p.get("approver") or ""),
                               decision=str(p.get("decision") or ""),
                               findings=list(p.get("findings") or []),
                               review_of=t.commit, model_id=p.get("model"),
                               family=p.get("family") or None, actor=actor)
        except Rejection:
            # The recorded decision cannot replay under current capacity or
            # independence: hold (never dispatch the doomed agent anyway)
            # and leave the revision to the maintainer.
            pass
        return True

    def _submission_command(self, kind: str, t, *, name: str, epoch: int,
                            env: dict | None = None,
                            op_id: str | None = None) -> str:
        """The exact controller-issued submission command embedded in agent
        prompts. Identity (ticket, reviewer/approver/worker, commit, lease
        epoch) and the idempotent op id are fixed by the controller; the
        agent may fill only the decision word and reason/finding text."""
        py, binp, root = sys.executable, self.bin, str(self.c.f.root)
        env = env or {}
        tid = t.id
        commit = t.commit or str(env.get("commit", ""))
        # The review/approval op must be unique per reviewed EVIDENCE, not
        # just per commit: a re-review after the submission evidence changed
        # is a new decision. A commit-only op id replayed the old "duplicate
        # of prior op" result and the new verdict was never journalled (T24).
        ev12 = re.sub(r"[^A-Za-z0-9]", "", str(t.evidence or ""))[:12]
        evs = f"-{ev12}" if ev12 else ""
        if kind == "worker":
            return (f"{py} {binp} --codic {root} attempt-fail {tid} "
                    f"--worker {name} --epoch {epoch} "
                    f"--reason \"<why you cannot complete>\" "
                    f"--op af-{tid}-{epoch}")
        if kind == "review":
            return (f"{py} {binp} --codic {root} verdict {tid} accept|reject "
                    f"--reviewer {name} --commit {commit} "
                    f"--model {env.get('model', '')} "
                    f"--finding \"<your findings>\" "
                    f"--op verdict-{tid}-{commit[:8]}{evs}")
        if kind == "approve":
            # #243: over a mechanical carry-forward the controller demands
            # the approval bind the CARRIED review revision, not the
            # resolution tree; a template pinned to t.commit would put the
            # approver in a deterministic refusal loop.
            bind = commit
            if self.c._mech_carried(t):
                bind = str((t.review or {}).get("commit") or commit)
            return (f"{py} {binp} --codic {root} approve {tid} accept|reject "
                    f"--approver {name} --commit {bind} "
                    f"--model {env.get('model', '')} "
                    f"--finding \"<your findings>\" "
                    f"--op approve-{tid}-{commit[:8]}{evs}")
        if kind == "acceptance":
            worker = str(env.get("worker") or f"w-{_slug(tid)}")
            return (f"{py} {binp} --codic {root} accept {tid} "
                    f"--worker {worker} --epoch {epoch} "
                    f"--decision accept|reject --commit {commit} "
                    f"--reason \"<specific evidence>\" "
                    f"--evidence-file {env.get('evidence', '')} "
                    f"--role integrator --op accept-{tid}-{epoch}")
        if kind == "scope":
            d12 = contracts.digest(t.contract)[:12]
            # A requalification is a NEW record even when the contract
            # digest is unchanged: the source moved past the qualified
            # revision (#179), or a blocked outcome's blocker cleared
            # (#202). A stable q-{tid}-{d12} op id made the second
            # dispatch a dedup replay - exit 0, nothing journalled, the
            # ticket deadlocked (#219). Embed a per-dispatch uuid: a
            # retry of the SAME emitted command still dedups (idempotent),
            # but every re-dispatch is a fresh record. Declared-mode
            # advisory launches pass their pre-minted op id explicitly
            # so settlement can match it exactly (approved plan).
            qop = op_id or f"q-{tid}-{d12}-{uuid.uuid4().hex[:8]}"
            return (f"{py} {binp} --codic {root} ticket qualify {tid} "
                    f"--by {name} --outcome qualified|self_sufficient "
                    f"--guidance-file <path-to-plan-file> "
                    f"--source-revision {self._head()} "
                    f"--contract {d12} "
                    f"--op {qop}")
        return ""

    # -- resources: acquire, deferred launch, restore, release ------------
    def _resources(self) -> list[str]:
        from codic import resources as res_mod
        c = self.c
        cap = c.capacity
        state = c.state()
        acts: list[str] = []
        by_sess = self.intents.by_session()

        # 1. bring reserved resources up. A validation window runs pre-exec,
        #    workload and restore in ONE detached supervisor; ordinary
        #    resources only run pre-exec hooks and defer the worker launch.
        for name, e in list(state.resource_ledger.items()):
            if e["phase"] != "free" or not e["holders"]:
                continue
            if any(by_sess.get(s, {}).get("kind") == "acceptance-run"
                   for s in e["holders"]):
                continue
            window = next((s for s in e["holders"]
                           if by_sess.get(s, {}).get("kind") == "window"), None)
            if window:
                intent = by_sess[window]
                env = intent.get("env") or {}
                drains = list(env.get("drains") or cap.resource_drains(name))
                # #284: the opener and tickets queued for this lane are
                # parked behind their own windows; their holdings must
                # not deadlock this supervisor behind its own waiters.
                excluded = self._drain_gate_exclusions(
                    state, [name], intent.get("ticket"))
                ok, _why = res_mod.drains_clear(state.resource_ledger, drains,
                                                exclude_tickets=excluded)
                if not ok:
                    self._drain_block_note(intent.get("ticket"), _why)
                    continue        # non-preemptive: wait for holders to finish
                self._drain_block_note(intent.get("ticket"), "")
                hooks = cap.resource_hooks(name)
                if not (hooks.get("restore") or hooks.get("health")):
                    continue
                deadline = _plus(cap.resource_recovery_deadline(name))
                try:
                    # #210: the op id must be scoped to the holder, not
                    # the deadline window: two holders acquiring the same
                    # resource in the same minute deduped against each
                    # other and the second never acquired.
                    c.resource_acquire(
                        f"racq-{name}-{window}-{deadline}-{int(e.get('gen', 0))}",
                        name, session=window, deadline=deadline, actor=RES)
                    # #248: the window's hooks AND workload run with a
                    # signed handoff for the owning ticket - epoch and
                    # quarantine re-read NOW, after the acquire, so no
                    # drain/fence committed mid-tick is mis-recorded.
                    henv: dict[str, str] = {}
                    if intent.get("ticket"):
                        henv = handoff_mod.env_for(
                            handoff_mod.ensure_key(c.f), c.state(),
                            ticket=intent.get("ticket"), resource=name)
                    self.sup.launch_window(
                        window, pre=hooks.get("pre_exec") or [],
                        workload=str(env.get("workload", "")),
                        restore=hooks.get("restore") or [],
                        health=hooks.get("health") or [],
                        timeout=int(env.get("workload_timeout")
                                    or cap.resource_recovery_deadline(name)),
                        env=henv)
                    acts.append(f"window:{name}")
                except Rejection:
                    pass
                continue
            hooks = cap.resource_hooks(name).get("pre_exec") or []
            if not hooks:
                continue
            # #285: an open execution-scoped window on this lane gates
            # its pre-exec launch on the lane's declared drains exactly
            # like the supervisor path above. The holder session here is
            # a worker (kind="worker"), so it never matched the
            # kind="window" branch and used to launch hooks with no
            # drains_clear check at all, stopping the drained service
            # under unrelated non-queued holders. Opener ticket(s) and
            # tickets queued for this lane are excluded (#284); other
            # holders park the launch behind a visible drain-block
            # decision until they finish, release, or queue themselves.
            # Lanes with no open window keep the ordinary path unchanged.
            wins = e.get("windows") or {}
            if wins:
                closure = cap.resource_closure([name])
                gate_drains = [d for d in cap.resource_drains(name)
                               if d not in closure]
                if gate_drains:
                    opener_tickets = {str(w.get("ticket"))
                                      for w in wins.values() if w.get("ticket")}
                    excluded = self._drain_gate_exclusions(
                        state, [name], None) | opener_tickets
                    ok, _why = res_mod.drains_clear(
                        state.resource_ledger, gate_drains,
                        exclude_tickets=excluded)
                    note_tid = next(iter(sorted(opener_tickets)), None)
                    if not ok:
                        self._drain_block_note(note_tid, _why)
                        continue        # non-preemptive: wait for holders to finish
                    self._drain_block_note(note_tid, "")
            sess = sorted(e["holders"])[0]
            sup = f"sup-{name}-acq"
            deadline = _plus(cap.resource_recovery_deadline(name))
            try:
                # #210: holder-scoped op id (see window branch above);
                # the deadline keeps a retry after resource_busy fresh.
                # gen-scoped: execution-scoped windows re-acquire the same
                # resource repeatedly, and a same-minute retry must not
                # dedup against the previous round's acquire.
                c.resource_acquire(
                    f"racq-{name}-{sess}-{deadline}-{int(e.get('gen', 0))}",
                    name, session=sup, deadline=deadline, actor=RES)
                # #248: pre-exec hooks run with a signed handoff naming the
                # holder ticket, its current lease epoch, and the live
                # quarantine/drain state - re-read AFTER the acquire, so
                # mid-tick drift cannot mis-issue. No mirror, no epoch-0.
                henv = handoff_mod.env_for(
                    handoff_mod.ensure_key(c.f), c.state(),
                    ticket=e["holders"][sess], resource=name)
                self.sup.launch(sup, hooks,
                                timeout=cap.resource_recovery_deadline(name),
                                env=henv)
                acts.append(f"acquire:{name}")
            except Rejection:
                pass

        # 2. launch workers deferred behind pre-exec readiness, highest
        #    effective priority first. #225: dispatch holds at a fence - no
        #    new pane behind a quarantine or a hold. Submit refuses there
        #    anyway, and launching would re-arm the device window that
        #    reconcile aborted two lines of the tick earlier.
        waiting = [t for t in state.tickets.values()
                   if t.status == "implementing" and t.session
                   and not t.quarantined and not t.held]
        for t in eligibility.priority_order(state, waiting):
            if self.backend.live(t.session):
                continue
            intent = by_sess.get(t.session)
            if not intent or intent.get("kind") in ("window", "acceptance-run"):
                continue        # driven by the supervisor, not a worker
            res = _ticket_resources(t)
            ienv = intent.get("env") or {}
            if self.execution == "real" and self.agents is not None:
                # #210: a native dispatch deferred behind device pre-exec
                # starts here, once the hooks have brought the lane up.
                # Any other native pane is dispatch's business, not this
                # pass's (the interactive backend has no raw launch).
                if str(ienv.get("pending_resource") or "") != "1":
                    continue
                if not self._lane_ready(res):
                    continue
                if self._start_implement_agent(
                        t, int(intent.get("lease_epoch") or t.lease_epoch),
                        int(ienv.get("attempt") or (t.attempts + 1)),
                        t.session, str(ienv.get("model") or ""),
                        str(ienv.get("worker") or f"w-{_slug(t.id)}")):
                    acts.append(f"launch:{t.id}")
                continue
            needs_pre = any(cap.resource_hooks(r).get("pre_exec") for r in res)
            # #277: a pending_resource marker (pre-exec deferral or a
            # provider drained at admission) also relaunches here, gated
            # by _lane_ready's drained check.
            pending = str(ienv.get("pending_resource") or "") == "1"
            if not needs_pre and not pending:
                # An ordinary (non-deferred) dead worker is not this pass's
                # business: relaunching it behind the lease protocol would
                # re-run a settled attempt. The lifecycle reconciler fences
                # it and the normal dispatch re-dispatches. (T24: this pass
                # called _launch for every dead worker and crashed on the
                # interactive backend which has no raw launch.)
                continue
            # #225: fresh-read the ledger (via _lane_ready, as the native
            # branch does): the pass-top snapshot still said `free` while
            # step 1 was acquiring this very tick, so a deferred worker
            # launched alongside its still-running pre-exec hooks.
            if not self._lane_ready(res):
                continue
            if self._launch(t.session, intent["cmd"], intent.get("env") or {}):
                acts.append(f"launch:{t.id}")
                if pending and intent.get("op_id"):
                    # clear the deferral marker: the intent now describes a
                    # running worker, re-recorded without it (#277)
                    self.intents.remove(str(intent["op_id"]))
                    cenv = {k: v for k, v in ienv.items()
                            if k != "pending_resource"}
                    self.intents.record(
                        str(intent["op_id"]),
                        kind=str(intent.get("kind") or "worker"),
                        ticket=t.id, session=t.session,
                        cmd=list(intent.get("cmd") or []),
                        cwd=str(intent.get("cwd") or self.cwd), env=cenv,
                        lease_epoch=intent.get("lease_epoch"))

        # 3. run restoration for draining resources that have no supervisor
        #    yet (the worker's completion put them here); free happens only
        #    after the reconciler verifies the restore/health hooks.
        for name, e in list(state.resource_ledger.items()):
            if e["phase"] == "draining" and not e.get("sup"):
                hooks = (cap.resource_hooks(name).get("restore") or []) + \
                        (cap.resource_hooks(name).get("health") or [])
                sup = f"sup-{name}-rel"
                # #210 addendum: a busy retry relaunches under the drain's
                # original deadline, so the wait stays bounded; a fresh
                # drain gets a new one
                deadline = str(e.get("deadline") or "") or \
                    _plus(cap.resource_recovery_deadline(name))
                try:
                    # gen-scoped: busy relaunches reuse the deadline, so
                    # the op id must vary per round (each applied restore
                    # bumps gen)
                    c.resource_restore(
                        f"rrst-{name}-{deadline}-{int(e.get('gen', 0))}",
                        name, session=sup, deadline=deadline, actor=RES)
                    self.sup.launch(sup, hooks,
                                    timeout=cap.resource_recovery_deadline(name))
                    acts.append(f"restore:{name}")
                except Rejection:
                    pass

        # 4. #266: re-verify quarantined resources. Quarantine was a one-way
        #    door: a release hook that failed on transient contention (a
        #    fenced worker still holding the device) kept a demonstrably
        #    healthy device fenced until an operator ran the resume command,
        #    even after the cause cleared. The runner re-runs the same
        #    verified restoration the manual resume performs, on a bounded
        #    backoff; the reconciler frees the resource on a clean result
        #    and re-quarantines on failure. Exhausted attempts leave the
        #    human decision, which has been open the whole time.
        notes = self._lc_read("quarverify")
        dirty = False
        for name, e in list(state.resource_ledger.items()):
            if e["phase"] != "quarantined":
                # a recovered resource's schedule is history; a verifying
                # one (draining via resource.verify) keeps its count so the
                # backoff survives a failed round
                if e["phase"] == "free" and notes.pop(name, None) is not None:
                    dirty = True
                continue
            hooks = (cap.resource_hooks(name).get("restore") or []) + \
                    (cap.resource_hooks(name).get("health") or [])
            if not hooks:
                continue    # nothing to verify with: manual repair only
            sup = f"sup-{name}-verify"
            if e.get("sup") and self.sup.live(str(e["sup"])):
                continue    # a verification is already running
            rec = notes.get(name) or {"count": 0, "next_at": ""}
            now_iso = _fmt(_parse(now_utc()))
            if rec.get("next_at") and str(rec["next_at"]) > now_iso:
                continue    # backoff not elapsed
            count = int(rec.get("count") or 0)
            if count >= len(_QUAR_VERIFY_BACKOFF):
                continue    # automatic budget spent; the decision stays open
            deadline = _plus(cap.resource_recovery_deadline(name))
            try:
                c.resource_verify(f"rqverify-{name}-{count}-{now_iso}", name,
                                  session=sup, deadline=deadline, actor=RES)
                self.sup.launch(sup, hooks,
                                timeout=cap.resource_recovery_deadline(name))
            except Rejection:
                continue
            count += 1
            wait = _QUAR_VERIFY_BACKOFF[
                min(count - 1, len(_QUAR_VERIFY_BACKOFF) - 1)]
            notes[name] = {"count": count, "next_at": _plus(wait),
                           "last_at": now_iso}
            dirty = True
            acts.append(f"quar-verify:{name}")
        if dirty:
            self._lc_write("quarverify", notes)
        return acts

    # -- dispatch: launch independent reviewers ---------------------------
    def _dispatch_reviews(self) -> list[str]:
        if self.execution == "real" and self.agents is not None:
            return self._dispatch_reviews_native()
        if self._admission_paused():
            return []
        state = self.c.state()
        cap = self.c.capacity
        launched, held = [], []
        candidates = [t for t in state.tickets.values()
                      if t.status == "review_ready" and t.commit and not t.held]
        for t in eligibility.priority_order(state, candidates):
            if self._replay_if_exhausted("review", t):
                continue
            c8 = t.commit[:8]
            session = f"r-{_slug(t.id)}-{_slug(c8)}"
            if self.backend.live(session):
                continue
            # Independence is from the implementer (impl_family/impl_model),
            # never from the reviewer-claim field - see the native path. #152
            differ = set()
            if (cap.enabled and cap.strict_family_separation
                    and str(t.contract.get("kind", "")) != "validation"):
                differ = _differ_families(cap, "reviewer", t,
                             self._delta_family(t))  # #231/#243
            model = fc.select_model(cap, 
                "reviewer", usage_from(state), differ,
                ledger=state.resource_ledger,
                restrict=eligibility.profile_models(cap, t, "reviewer"),
            ) if cap.enabled else None
            if cap.enabled and model is None:
                held.append(t.id)   # no independent reviewer capacity: hold
                self._blocked_note(
                    "review", t.id,
                    Rejection("no independent reviewer-capable model has "
                              "capacity; holding the review"))
                continue
            # #277: selection read a tick-start snapshot; a window may have
            # drained the provider since. Re-check before reserving.
            drained_r = self._model_drained(model or "")
            if drained_r:
                held.append(t.id)
                self._blocked_note(
                    "review", t.id,
                    Rejection(f"model provider resource {drained_r!r} drained "
                              "since selection; holding the review (#277)"))
                continue
            try:
                self.c.worker_start(
                    f"wstart-{session}-{uuid.uuid4().hex[:8]}", session,
                    role="reviewer",
                    ticket=t.id, kind="review", model=model,
                    resources=self._worker_resources("reviewer", model),
                    actor=REV)
            except Rejection as exc:
                self._blocked_note("review", t.id, exc)
                continue
            env = self._env(t.id, ticket_extra={"CODIC_COMMIT": t.commit,
                                                "CODIC_EPOCH": str(t.lease_epoch),
                                                "CODIC_REVIEWER": f"r-{_slug(t.id)}"}, model=model)
            cmd = [sys.executable, self.bin, "reviewer"]
            self.intents.record(f"review-{t.id}-{c8}", kind="review", ticket=t.id,
                                session=session, cmd=cmd, cwd=self.cwd, env=env)
            if self._launch(session, cmd, env):
                launched.append(t.id)
        self._held_reviews = held
        return launched

    # -- dispatch: launch independent approvers ---------------------------
    def _dispatch_approvals(self) -> list[str]:
        if self.execution == "real" and self.agents is not None:
            return self._dispatch_approvals_native()
        if self._admission_paused():
            return []
        state = self.c.state()
        cap = self.c.capacity
        launched, held = [], []
        candidates = [t for t in state.tickets.values()
                      if t.status == "approval_ready" and t.commit and not t.held]
        for t in eligibility.priority_order(state, candidates):
            if self._replay_if_exhausted("approve", t):
                continue
            c8 = t.commit[:8]
            session = f"a-{_slug(t.id)}-{_slug(c8)}"
            if self.backend.live(session):
                continue
            differ = set()
            if (cap.enabled and cap.strict_family_separation
                    and str(t.contract.get("kind", "")) != "validation"):
                differ = _differ_families(cap, "approver", t,
                             self._delta_family(t))  # #231/#243
            model = fc.select_model(cap, 
                "approver", usage_from(state), differ,
                ledger=state.resource_ledger,
                restrict=eligibility.profile_models(cap, t, "approver"),
            ) if cap.enabled else None
            if cap.enabled and model is None:
                held.append(t.id)   # no independent approver capacity: hold
                probe = fc.select_model(cap,           # #231: capacity or family?
                    "approver", usage_from(state), set(),
                    ledger=state.resource_ledger,
                    restrict=eligibility.profile_models(cap, t, "approver"))
                fam_block = bool(differ) and probe is not None
                self._blocked_note(
                    "approve", t.id,
                    Rejection("strict family separation leaves no approver "
                              f"family outside {sorted(differ)}"
                              if fam_block else
                              "no approver-capable model has capacity; "
                              "holding the approval"))
                self._approver_held(t, family_block=fam_block)
                continue
            # #277: fresh drain re-check before reserving (see reviews).
            drained_r = self._model_drained(model or "")
            if drained_r:
                held.append(t.id)
                self._blocked_note(
                    "approve", t.id,
                    Rejection(f"model provider resource {drained_r!r} drained "
                              "since selection; holding the approval (#277)"))
                continue
            try:
                self.c.worker_start(
                    f"wstart-{session}-{uuid.uuid4().hex[:8]}", session,
                    role="approver",
                    ticket=t.id, kind="approve", model=model,
                    resources=self._worker_resources("approver", model),
                    actor=APP)
            except Rejection as exc:
                self._blocked_note("approve", t.id, exc)
                continue
            env = self._env(t.id, ticket_extra={"CODIC_COMMIT": t.commit,
                                                "CODIC_EPOCH": str(t.lease_epoch),
                                                "CODIC_APPROVER": f"a-{_slug(t.id)}"}, model=model)
            cmd = [sys.executable, self.bin, "approver"]
            self.intents.record(f"approve-{t.id}-{c8}", kind="approve", ticket=t.id,
                                session=session, cmd=cmd, cwd=self.cwd, env=env)
            if self._launch(session, cmd, env):
                self._approver_available(t, c8)
                launched.append(t.id)
        self._held_approvals = held
        return launched

    # -- merge: serialize integration, verify before done -----------------
    def _merge_result_path(self, t, c8: str) -> Path:
        d = self.c.f.state / "merges"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{_slug(t.id)}-{c8}.json"

    def _merge_job_command(self, t, c8: str, result: Path) -> str:
        lib = Path(__file__).resolve().parents[1]
        gates = json.dumps(list(self.c.capacity.integration_gates))
        timeout = int(self.c.capacity.integration_timeout or 300)
        return (
            f"PYTHONPATH={shlex.quote(str(lib))}:\"$PYTHONPATH\" "
            f"{shlex.quote(sys.executable)} -c {shlex.quote(MERGE_CHILD)} "
            f"{shlex.quote(str(self.c.f.repo))} {shlex.quote(t.id)} "
            f"{shlex.quote(t.commit)} {shlex.quote(self.target)} "
            f"{shlex.quote(gates)} {timeout} {shlex.quote(str(result))}")

    def _merge_job_result(self, result: Path) -> dict | None:
        try:
            return json.loads(result.read_text())
        except (OSError, ValueError):
            return None

    def _await_merge_result(self, result: Path, seconds: float = 0.4) -> dict | None:
        """Bounded fast-path wait. Long gates return None and continue in the
        detached supervisor while unrelated scheduling proceeds."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            data = self._merge_job_result(result)
            if data is not None:
                return data
            time.sleep(0.01)
        return self._merge_job_result(result)

    def _stale_merge_result(self, session: str, data: dict) -> bool:
        """#261: a durable child result is stale when it records an
        operational failure and no supervisor is still running. The runner
        may have died after the child wrote it; the operator repairs the
        cause (dirty worktree, transient infra) and the blocker text
        promises "the next tick retries" - it must be true. Conflicts and
        gate failures are verdicts about the commit, not the environment,
        and are never discarded; they move the ticket out of merging.
        Repeated operational failures stay bounded and visible through
        the infra-streak blocker (#142)."""
        if data.get("ok") or data.get("head_changed"):
            return False
        reason = str(data.get("reason") or "")
        if reason.startswith(("merge conflict", "integration conflict",
                              "integration gate failed")):
            return False
        return not self.sup.live(session)

    def _run_merge_job(self, t, c8: str) -> dict | None:
        """Return a completed integration result, or None if still running."""
        session = f"merge-{t.id}-{c8}"
        result = self._merge_result_path(t, c8)
        self.intents.record(f"merge-{t.id}-{c8}", kind="merge", ticket=t.id,
                            session=session, cmd=["merge", t.commit],
                            cwd=self.cwd, env={"result": str(result)})
        for _ in range(3):
            data = self._merge_job_result(result)
            if data is not None:
                if data.get("head_changed"):
                    result.unlink(missing_ok=True)
                    self.sup.clear(session)
                    continue
                if self._stale_merge_result(session, data):
                    # #261: discard the dead supervisor's operational
                    # failure and re-run integration now; a fresh failure
                    # from this run is returned and counted normally.
                    result.unlink(missing_ok=True)
                    self.sup.clear(session)
                    continue
                return data
            if self.sup.live(session):
                return None
            if self.sup.result(session) is not None and not result.exists():
                # #261: clear the dead supervisor's record before
                # reporting, so the next tick re-launches instead of
                # re-reading this artifact forever; the failure is still
                # returned so the infra streak keeps counting.
                self.sup.clear(session)
                return {"ok": False, "merge_commit": None,
                        "reason": "integration supervisor exited without a result",
                        "base": "", "head_changed": False,
                        "evidence": "integration supervisor exited without a result",
                        "gates": []}
            timeout = (int(self.c.capacity.integration_timeout or 300)
                       * max(1, len(self.c.capacity.integration_gates)) + 120)
            self.sup.launch(session, [self._merge_job_command(t, c8, result)],
                            timeout=timeout)
            data = self._await_merge_result(result)
            if data is None:
                return None
            if data.get("head_changed"):
                result.unlink(missing_ok=True)
                self.sup.clear(session)
                continue
            return data
        return None      # keep retrying against the moving target

    def _verified_merge(self, t) -> dict | None:
        """A prior integration transaction that has durable evidence and still
        matches the exact target HEAD. Ancestry alone is never sufficient."""
        ver = t.merge_verification or {}
        if not ver or ver.get("commit") != t.commit:
            return None
        merge_commit = str(ver.get("merge_commit") or "")
        if not merge_commit or not ver.get("evidence"):
            return None
        if not self.merge.contains(t.commit, self.target):
            return None
        if isinstance(self.merge, GitMergeBackend):
            if self.merge.head(self.target) != merge_commit:
                return None
        return ver

    def _merge(self) -> list[str]:
        state = self.c.state()
        merged = []
        # 1. move approved tickets into merging (re-checks the reviewed revision)
        approved = [t for t in state.tickets.values() if t.status == "merge_ready" and not t.held]
        for t in eligibility.priority_order(state, approved):
            try:
                self.c.merge_start(f"ms-{t.id}-{t.commit[:8]}", t.id, actor=MERGE)
            except Rejection:
                continue
        # 2. integrate every merging ticket; verify against actual external
        #    state. #217: the integration run is new work - a pause
        #    committed before this point defers it (the merge_start
        #    transition above is bookkeeping that launches nothing, and
        #    in-flight merge intents settle through finalize regardless).
        if self._admission_paused():
            return merged
        state = self.c.state()
        merging = [t for t in state.tickets.values()
                   if t.status == "merging" and t.commit and not t.held]
        for t in eligibility.priority_order(state, merging):
            c8 = t.commit[:8]
            self.intents.record(f"merge-{t.id}-{c8}", kind="merge", ticket=t.id,
                                session=f"merge-{t.id}-{c8}", cmd=["merge", t.commit],
                                cwd=self.cwd, env={})
            viol = self._scope_violation(t)
            if viol:
                try:
                    self.c.merge_fail(f"mf-{t.id}-{c8}", t.id,
                                      reason=f"write-scope violation: {viol}",
                                      evidence=f"write-scope violation: {viol}",
                                      actor=MERGE)
                except Rejection:
                    pass
                continue
            verified = self._verified_merge(t)
            if verified:
                # crash after durable verification but before completion
                self._complete(t.id, c8, verified["merge_commit"])
                self._cleanup_worktree(t)
                merged.append(t.id)
                continue
            if isinstance(self.merge, GitMergeBackend):
                data = self._run_merge_job(t, c8)
                if data is None:
                    continue
                if data.get("head_changed"):
                    continue
                if data.get("ok") and self.merge.contains(t.commit, self.target):
                    mc = data.get("merge_commit")
                    try:
                        self.c.merge_verified(
                            f"mv-{t.id}-{c8}", t.id, commit=t.commit,
                            merge_commit=mc, base=data.get("base", ""),
                            evidence=data.get("evidence", ""), actor=MERGE)
                    except Rejection:
                        continue
                    self._complete(t.id, c8, mc)
                    self._cleanup_worktree(t)
                    merged.append(t.id)
                elif data.get("ok"):
                    # inconsistent report: operational, retried; never a
                    # repair charge and never silence (#142 classification).
                    self._merge_infra(t, "integration reported success but "
                                         "commit is not on the target branch")
                else:
                    reason = str(data.get("reason", "integration failed"))
                    if reason.startswith(("merge conflict", "integration conflict")):
                        self._integration_conflict(
                            t, "conflict", reason, data.get("evidence", ""),
                            data.get("base", ""),
                            data.get("conflict_paths") or [])
                    elif reason.startswith("integration gate failed"):
                        self._integration_conflict(
                            t, "gate", reason, data.get("evidence", ""),
                            data.get("base", ""), [])
                    else:
                        self._merge_infra(t, reason)
                continue
            res = self.merge.integrate(t.id, t.commit, self.target)
            if res.ok and self.merge.contains(t.commit, self.target):
                try:
                    self.c.merge_verified(
                        f"mv-{t.id}-{c8}", t.id, commit=t.commit,
                        merge_commit=res.merge_commit,
                        base=getattr(res, "base", ""),
                        evidence=(res.evidence or
                                  f"mock integration {t.id} {t.commit} "
                                  f"{res.merge_commit}"),
                        actor=MERGE)
                except Rejection:
                    continue
                self._complete(t.id, c8, res.merge_commit)
                self._cleanup_worktree(t)
                merged.append(t.id)
            elif not res.ok:
                reason = str(res.reason or "integration failed")
                if reason.startswith(("merge conflict", "integration conflict")):
                    self._integration_conflict(t, "conflict", reason,
                                               res.evidence or "", "", [])
                elif reason.startswith("integration gate failed"):
                    self._integration_conflict(t, "gate", reason,
                                               res.evidence or "", "", [])
                else:
                    self._merge_infra(t, reason)
        return merged

    # -- integration recovery (issue #142) -----------------------------------

    def _integration_conflict(self, t, classification, reason, evidence,
                              base, paths) -> None:
        """Record a RECOVERABLE integration failure: the accepted commit is
        preserved and the recovery stage owns the next action. Implementation
        attempts and repairs are never charged here."""
        self._merge_infra_clear(t.id)
        integ = t.integration or {}
        seq = int(integ.get("attempts") or 0) + 1
        try:
            self.c.integration_conflict(
                f"ic-{t.id}-{t.commit[:8]}-{seq}", t.id,
                classification=classification, reason=reason,
                evidence=evidence or "", base=base or "",
                conflict_paths=list(paths or []), actor=MERGE)
        except Rejection:
            pass

    def _merge_infra(self, t, reason: str) -> None:
        """Infrastructure failure during integration: operational. Retry on
        the next tick without touching attempts; three consecutive failures
        on the same candidate raise a visible blocker instead of an infinite
        quiet loop."""
        notes = self._lc_read("mergeinfra")
        rec = notes.get(t.id) or {"count": 0}
        if str(rec.get("commit") or "") != str(t.commit or ""):
            rec = {"count": 0}
        rec["count"] = int(rec.get("count") or 0) + 1
        rec["commit"] = str(t.commit or "")
        rec["reason"] = str(reason)[-400:]
        rec["at"] = _fmt(_parse(now_utc()))
        notes[t.id] = rec
        self._lc_write("mergeinfra", notes)

    def _merge_infra_clear(self, tid) -> None:
        notes = self._lc_read("mergeinfra")
        if tid in notes:
            del notes[tid]
            self._lc_write("mergeinfra", notes)

    def _recover_launch_failed(self, t, agent: str, exc: Exception) -> None:
        """#203: a failed integrator launch was swallowed silently and the
        next tick re-claimed - T07 burned resolve_epoch 475 with zero log
        lines while RECOVER_CAP (bound to attempts, which no launch
        failure increments) never fired. Count the failure against the
        recover guard (bounded, re-armed by an evidence change or
        `codic attempts clear`), print it like the scope stage, and
        surface it in the blocked report."""
        print(f"recover launch failed for ticket {t.id} ({agent}): {exc!r}",
              file=sys.stderr)
        if self._launch_halt("recover", t, exc):
            return   # #271: bounded and decided, no identical retry
        self._guard_bump("recover", t)
        self._blocked_note("recover", t.id,
                           Rejection(f"integrator launch failed: {exc!r}"))

    def _recover(self) -> list[str]:
        """Dispatch integration resolvers (issue #142). Real execution only:
        resolution needs a live agent on a conflict worktree; in mock/test
        mode a maintainer drives the controller transitions directly. A
        resolver sees the actual conflicted tree produced by merging the
        accepted implementation into the CURRENT target head."""
        if self.execution != "real" or self.agents is None:
            return []
        if self._admission_paused():
            return []
        from . import agent_worker, worktree
        state = self.c.state()
        cap = self.c.capacity
        launched: list[str] = []
        intents_by_sess = self.intents.by_session()
        cands = [t for t in state.tickets.values()
                 if t.status == "integration_conflict" and not t.held
                 and not t.quarantined]
        for t in eligibility.priority_order(state, cands):
            integ = t.integration or {}
            if int(integ.get("attempts") or 0) > model.RECOVER_CAP:
                continue    # the blocker raises; humans decide next
            resolver = str(integ.get("resolver") or "")
            # A human-claimed resolver keeps the assignment until released;
            # a dead fleet resolver is replaceable by the next dispatch.
            if resolver and (not resolver.startswith("int-")
                             or self.agents.live(resolver)):
                continue
            if self._stage_guarded("recover", t):
                continue
            impl = str(integ.get("impl_commit") or "")
            if not impl:
                continue
            agent = f"int-{_slug(t.id)}"[:32]
            # #278: pane liveness is not proof the server-hosted session is
            # gone. A recover reservation PLUS an intent for the current
            # claim epoch means a resolver is live or not yet confirmed
            # dead; the reconciler's two-observation sweep owns the loss
            # call. Dispatching here races a survivor with a duplicate.
            # (No intent: the #215 between-events leak, released below.)
            if resolver == agent and agent in state.reservations:
                ri = intents_by_sess.get(agent) or {}
                if ri.get("kind") == "recover" and \
                        int(ri.get("lease_epoch") or -1) == \
                        int(integ.get("resolve_epoch") or -1):
                    continue
            role = "integrator" if (cap.enabled
                                    and cap.role_models("integrator")) \
                else "implementer"
            m = fc.select_model(cap, 
                role, usage_from(state), set(),
                ledger=state.resource_ledger,
                restrict=eligibility.profile_models(cap, t, role),
            ) if cap.enabled else None
            if cap.enabled and m is None:
                self._blocked_note(
                    "recover", t.id,
                    Rejection(f"no eligible {role!r} model has capacity for "
                              "integration recovery"))
                continue    # no eligible integrator capacity: operational hold
            base_head = self._head()
            # #215: the recover path owns its int- session name. An attempt
            # that died between worker_start and a recorded intent (refused
            # launch, failed auto-resolution, a crash between the two
            # events) leaves the slot reserved with no pane and no intent
            # to release it; re-claiming then refused on its own stale
            # reservation every tick, burning a resolve_epoch per tick
            # while no cap engaged. Release the stale reservation first;
            # the op id is unique because a crash can leak the same epoch
            # twice and a deduped release would re-wedge the stage.
            if agent in state.reservations:
                try:
                    self.c.worker_end(f"wwake-{agent}-{uuid.uuid4().hex[:8]}",
                                      agent, actor=INTEG)
                except Rejection:
                    pass
            # #215: reserve the slot BEFORE re-claiming: a refused launch
            # must not consume a resolve_epoch (claim -> refuse -> re-claim
            # was the storm). The claim only lands once the launch can
            # proceed, so every re-claim is a re-claim with a launch.
            try:
                self.c.worker_start(f"wstart-{agent}-{uuid.uuid4().hex[:8]}",
                                    agent,
                                    role="integrator", ticket=t.id,
                                    kind="recover", model=m,
                                    resources=self._worker_resources(role, m),
                                    actor=INTEG)
            except Rejection as exc:
                self._blocked_note("recover", t.id, exc)
                continue
            try:
                out = self.c.recover_claim(
                    f"rc-{t.id}-{int(integ.get('resolve_epoch') or 0) + 1}",
                    t.id, integrator=agent, base=base_head, actor=INTEG)
            except Rejection as exc:
                try:
                    self.c.worker_end(f"wend-{agent}-{uuid.uuid4().hex[:8]}",
                                      agent, actor=INTEG)
                except Rejection:
                    pass
                self._blocked_note("recover", t.id, exc)
                continue
            epoch = int(out.result["resolve_epoch"])
            tag = f"{_slug(t.id)}-r{epoch}"
            try:
                worktree.cleanup(worktree.recover_path(self.c.f.repo, tag))
                clean = worktree.ensure_recovery(self.c.f.repo, tag,
                                                 base_head, impl)
                recdir = worktree.recover_path(self.c.f.repo, tag)
                self._write_agent_model(recdir, m)
                conflicts = [p for p in subprocess.run(
                    ["git", "-C", str(recdir), "ls-files", "-u"],
                    capture_output=True, text=True).stdout.splitlines() if p.strip()]
            except Exception as e:  # noqa: BLE001 - infra, but never silent
                try:
                    self.c.worker_end(f"wend-{agent}-{epoch}", agent,
                                      actor=INTEG)
                except Rejection:
                    pass
                self._recover_launch_failed(t, agent, e)
                continue
            if clean:
                # The target already reconciles cleanly: commit the merge and
                # publish it as the resolution without waking an agent.
                ok, note, sha = agent_worker.finalize_resolution(
                    self.c.f.root, self.c.f.repo, self.bin, t.id, agent,
                    str(recdir), impl, base_head, conflicts)
                worktree.cleanup(recdir)
                # #215: this path has no pane and no intent, so nothing
                # else releases the resolver's slot: end it here, or the
                # next tick re-claims against its own stale reservation.
                try:
                    self.c.worker_end(f"wend-{agent}-{epoch}", agent,
                                      actor=INTEG)
                except Rejection:
                    pass
                if ok:
                    launched.append(t.id)
                else:
                    # a failed auto-resolution is a protocol failure:
                    # bounded by the recover guard, never silent (#203)
                    self._recover_launch_failed(
                        t, agent,
                        Rejection(note or "auto-resolution failed"))
                continue
            # #235: interactive agents refuse to START in a tree with an
            # in-progress merge - opencode never reaches interactive_ready,
            # herdr's start times out, and the resolver dies before its
            # first turn (verified live: agent-start timeout; `git merge
            # --abort` in the same dir fixes it in seconds). Hand the
            # resolver a clean tree plus RECOVERY.md and let it run the
            # merge itself as its first act. Guarantees unchanged:
            # finalize_resolution still refuses unresolved conflicts,
            # validate_resolution still requires both parents.
            subprocess.run(["git", "-C", str(recdir), "merge", "--abort"],
                           capture_output=True, text=True)
            if subprocess.run(["git", "-C", str(recdir), "ls-files", "-u"],
                              capture_output=True,
                              text=True).stdout.strip():
                subprocess.run(["git", "-C", str(recdir), "reset", "--hard"],
                               capture_output=True, text=True)
            # RECOVERY.md must never be swept into the resolution commit.
            # The exclude lives in the ticket's git dir - a pointer file's
            # target for a linked worktree, <tree>/.git for a clone - so
            # take it from rev-parse, never from <tree>/.git directly (the
            # ops hunk's flaw: wrong path whenever `.git` is a FILE).
            gitdir = subprocess.run(
                ["git", "-C", str(recdir), "rev-parse", "--absolute-git-dir"],
                capture_output=True, text=True).stdout.strip()
            if gitdir:
                info = Path(gitdir) / "info"
                info.mkdir(parents=True, exist_ok=True)
                with (info / "exclude").open("a", encoding="utf-8") as ex:
                    ex.write("RECOVERY.md\n")
            (recdir / "RECOVERY.md").write_text(
                "# Recovery brief\n\n"
                "You are the integration resolver for ticket "
                f"{t.id} in `{recdir}`.\n\n"
                f"- Target (HEAD): `{base_head}`\n"
                f"- Implementation commit: `{impl}`\n\n"
                f"First act, before anything else: run `git merge {impl}`, "
                "resolve every conflict below by keeping BOTH sides' "
                "behavior, and commit the merge (both parents). Do not "
                "push; the controller collects and validates your "
                "resolution commit.\n\nConflicts:\n"
                + "".join(f"- `{p.split(chr(9), 1)[-1]}`\n"
                          for p in conflicts))
            try:
                self.agents.start(agent, fc.agent_kind(cap, m), str(recdir),
                                  args=agent_worker.native_agent_args(cap, m),
                                  label=_tab_label(t, "resolve"))
                base_prompt = agent_worker.recover_prompt(
                    t.id, t.projection(), self._laws_text(), conflicts,
                    base_head, impl,
                    gates=list(self.c.capacity.integration_gates),
                    evidence=self._evidence_text(t),
                    binp=str(self.bin), root=str(self.c.f.root),
                    integrator=agent,
                )
                self.agents.prompt(agent, base_prompt
                    + self._context_section(t, base_prompt)
                    + self._role_skill_text("integrator")
                    + "\n\nSTART HERE: read RECOVERY.md at the repo root - it "
                      "is your exact brief. The tree is reset to the target "
                      "with NO merge in progress; run the merge it names as "
                      "your first act, then resolve. Do not push; the "
                      "controller collects and validates your resolution "
                      "commit.")
                if fc.coding_agent(cap, fc.agent_kind(cap, m)).get("submit_enter"):
                    self.agents.press_enter(agent)
            except Exception as e:  # noqa: BLE001 - never silent (#203)
                worktree.cleanup(recdir)
                try:
                    self.c.worker_end(f"wend-{agent}-{epoch}", agent,
                                      actor=INTEG)
                except Rejection:
                    pass
                self._recover_launch_failed(t, agent, e)
                continue
            self.intents.record(f"recover-{t.id}-r{epoch}", kind="recover",
                                ticket=t.id, session=agent, cmd=[],
                                cwd=str(recdir),
                                env={"model": m, "worker": agent,
                                     "base": base_head},
                                lease_epoch=epoch)
            launched.append(t.id)
        return launched

    def _complete(self, tid, c8, merge_commit) -> None:
        try:
            self.c.merge_complete(f"mc-{tid}-{c8}", tid, merge_commit=merge_commit, actor=MERGE)
        except Rejection:
            pass
        self._merge_infra_clear(tid)

    def _scope_violation(self, t) -> list[str]:
        """Changed paths in the commit outside the ticket's authorized scope
        (contract files plus granted reservations). Only
        real Git integration can verify this; the mock backend returns none.
        Amendment B: strict scope is project-declared, not the default. When
        enforcement is off, only explicitly protected globs are boundaries;
        protected paths are boundaries in every mode."""
        from .merge import GitMergeBackend
        from . import worktree
        if str(t.contract.get("kind", "")) == "validation":
            return []       # a window's commit is its base, not a code change
        if not isinstance(self.merge, GitMergeBackend):
            return []
        pol = self.c.policy
        if not pol.scope_enforced and not pol.scope_protected:
            return []
        if pol.scope_enforced:
            viol = list(worktree.verify_scope(self.merge.repo, t.commit,
                                              model.effective_scope(t),
                                              base=self.target))
        else:
            viol = []
        if pol.scope_protected:
            import fnmatch
            changed = worktree.changed_paths(self.merge.repo, t.commit,
                                             base=self.target)
            viol += [p for p in changed if any(
                fnmatch.fnmatch(p, g) for g in pol.scope_protected)]
        return sorted(set(viol))

    def _cleanup_worktree(self, t) -> None:
        from .merge import GitMergeBackend
        from . import worktree
        if isinstance(self.merge, GitMergeBackend):
            try:
                worktree.remove(self.merge.repo, t.id, t.lease_epoch)
            except Exception:  # noqa: BLE001 - cleanup is best effort
                pass

    # -- human decisions and notifications --------------------------------
    def _sync_decisions(self) -> list[str]:
        """Journal new human decisions, resolve cleared ones, and notify the
        configured hook. Operational conditions (e.g. a pending planner trigger)
        are not human decisions and are not emitted."""
        state = self.c.state()
        declared = obj_mod.load(self.c.f.objectives_path)
        human = blockers.compute(
            state, capacity=self.c.capacity, policy=self.c.policy,
            laws_list=laws.load(self.c.f.laws_dir),
            objectives_declared=declared)
        opened = blockers.sync(self.c, human, actor=CONT)
        if not str(self.c.capacity.notification_command or ""):
            # Read-prune: _notify is a no-op without a configured hook,
            # so the notification tail below would only enumerate
            # decisions and rerun project reports (full journal
            # replays) to deliver nothing. Skip only the tail; blocker
            # compute and sync above are unchanged.
            return opened
        # Notify every open decision not yet delivered, not only those opened in
        # this tick: the decision may predate a restart or the notification
        # command. The intent key deduplicates across restarts.
        for did, rec in self.c.state().decisions.items():
            if rec.get("status") != "open":
                continue
            event = ("resource_incident"
                     if rec.get("kind") == "resource_quarantine" else "decision")
            self._notify(f"decision:{did}:g{rec.get('generation', 1)}", event,
                         {"event": event, "decision": rec})
        for obj in declared:
            if obj.kind != "project":
                continue
            prog = next((p for p in obj_mod.report(self.c.state(), declared)
                         if p["id"] == obj.id), None)
            if not prog or not prog["met"] or not prog.get("gate"):
                continue
            gate = self.c.state().get(prog["gate"]["id"])
            if gate is None or gate.status != "done" or not gate.commit:
                continue
            key = f"project-completion:{obj.id}:{gate.id}"
            self._notify(key, "project_completion", {
                "event": "project_completion", "objective": obj.id,
                "gate": gate.id, "commit": gate.commit,
                "scope_digest": gate.contract.get("scope_digest", ""),
                "at": now_utc()})
        return opened

    def _notify(self, key: str, kind: str, payload: dict) -> bool:
        """At-most-once, detached, bounded notification. A failure or timeout
        is ignored; engineering work continues."""
        command = str(self.c.capacity.notification_command or "")
        if not command:
            return False
        state = self.c.state()
        if key in state.notifications:
            return False
        path = self.c.f.state / "notifications" / f"{sha256_bytes(key.encode())[:16]}.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, sort_keys=True) + "\n")
        except OSError:
            return False
        try:
            self.c.notification_intent(f"notify-{sha256_bytes(key.encode())[:16]}",
                                       key, kind=kind, payload=payload, actor=CONT)
        except Rejection:
            return False
        try:
            hook = f"{command} < {shlex.quote(str(path))}"
            self.sup.launch(f"notify-{sha256_bytes(key.encode())[:16]}", [hook],
                            timeout=int(self.c.capacity.notification_timeout or 30))
            return True
        except Exception:  # noqa: BLE001 - notifications never break engineering
            return False

    def _guidance_text(self, t) -> str:
        """The architect's implementation plan for the ticket's current
        contract, or '' (issue #162)."""
        if not t.guidance:
            return ""
        try:
            return (self.c.f.evidence_dir / t.guidance).read_text(
                errors="replace")
        except OSError:
            return ""

    def _scope_tickets(self) -> list[str]:
        """Opportunistic architect QUALIFICATION (#179, was #162): the
        lowest-priority dispatch of the tick, run after implementation,
        review, approval, acceptance and integration have all taken their
        slots - so when implementation-ready work is exhausted, the idle
        seat goes to replenishing the qualified queue. One ticket per run;
        an active architect is never preempted. When the project enforces
        qualification (architect configured and [qualification] required),
        the stage targets tickets lacking a valid qualification for their
        current contract: none, stale digest, a blocked outcome whose
        condition has verifiably cleared, or a source revision that moved
        through the ticket's scope. Without enforcement it degrades to the
        old advisory behavior: scope anything unscoped."""
        # #181: bounded visible escape, checked before anything else: a
        # ticket whose qualification stage hit the guard cap (launch or
        # protocol failures on this digest) would otherwise starve - the
        # stage stopped retrying and the gate stopped admitting. Record
        # the bypass (journalled, projected, doctor-visible) so admission
        # proceeds unqualified instead of silently waiting forever.
        if self._admission_paused():
            return []    # #217: the architect launch is new work
        # #288: qualification as a gate is retired methodology in
        # declared mode - claim, _qual_block and _scope_hold all exempt
        # it (#275) - so gated qualification must not launch there.
        # Approved plan: declared mode instead runs the narrow advisory
        # branch below for policy-opted-in tickets only (one automatic
        # attempt per ticket/full digest, journal-projected retry via
        # attempts clear); every other declared ticket launches nothing.
        advisory_mode = self.c.policy.precond_mode == "declared"
        if self.c.capacity.qualification_enforced and not advisory_mode:
            for t in self.c.state().tickets.values():
                if (t.status == "proposed" and not t.leased_to
                        and not planning.skips_qualification(t)
                        and (t.qual_bypass or {}).get("digest")
                        != contracts.digest(t.contract)
                        and (self._stage_guarded("scope", t)
                             or self._scope_blocked(t))):
                    self._qual_bypass_record(t)
        if self.execution != "real" or self.agents is None:
            return []
        cap = self.c.capacity
        if not cap.enabled or not cap.role_models("architect"):
            return []
        state = self.c.state()
        for _n, it in self.intents.by_session().items():
            if it.get("kind") == "scope":
                return []           # one ticket at a time
        enforced = cap.qualification_enforced
        head = self._head() if enforced else ""
        cands = []
        for t in state.tickets.values():
            if t.status != "proposed" or t.leased_to \
                    or (t.held and not advisory_mode):
                continue
            if planning.skips_qualification(t):
                continue
            if self._stage_guarded("scope", t) or self._scope_blocked(t):
                continue
            d = contracts.digest(t.contract)
            if advisory_mode:
                if t.quarantined \
                        or t.id not in self.c.policy.advisory_scope_tickets:
                    continue
                if self._advisory_eligible(t, d):
                    cands.append(t)
                continue
            if not enforced:
                if t.scoped_digest != d:
                    cands.append(t)
                continue
            q = t.qualification or {}
            if not q or q.get("digest") != d:
                cands.append(t)
                continue
            if planning.qual_requalify(state, t):
                cands.append(t)     # blocked outcome whose blocker cleared
                continue
            rev = str(q.get("revision", ""))
            if (planning.qualification_block(t) == "" and rev and head
                    and rev != head and self._qual_source_moved(rev, head, t)):
                cands.append(t)     # interfaces moved: revalidate (#179)
        if not cands:
            return []
        t = eligibility.priority_order(state, cands)[0]
        m = fc.select_model(cap, "architect", usage_from(state), None,
                             ledger=state.resource_ledger)
        if m is None:
            return []   # no architect capacity free: every slot has an owner
        agent = f"arch-{_slug(t.id)}"[:32]
        if self.agents.live(agent):
            return []
        advisory_op = ""
        advisory_digest = ""
        if advisory_mode:
            # Approved plan: re-verify eligibility against FRESH state
            # at reservation time. A claim or amendment landing since
            # candidate selection aborts here having journalled
            # nothing, so no digest is debited for a stale candidate;
            # fold-time attribution in the worker.start reducer covers
            # the residual race inside the writer lock.
            fresh = self.c.state().get(t.id)
            fd = contracts.digest(fresh.contract) if fresh else ""
            if (fresh is None or fd != contracts.digest(t.contract)
                    or fresh.status != "proposed" or fresh.leased_to
                    or fresh.quarantined
                    or not self._advisory_eligible(fresh, fd)):
                return []
            advisory_digest = fd
            advisory_op = f"qadv-{t.id}-{fd[:12]}-{uuid.uuid4().hex[:8]}"
        try:
            # The op id must be unique per launch: a re-qualification after
            # a worker_end shares the deterministic session name, and a
            # stable op id would dedup the worker_start - the architect
            # would run WITHOUT holding a slot, uncounted against the limit
            # (#195). A crash between here and agents.start self-heals: the
            # orphaned slot is not live, so the reconcile sweep releases it.
            self.c.worker_start(f"wstart-{agent}-{uuid.uuid4().hex[:8]}",
                                agent, role="architect",
                                ticket=t.id, kind="scope", model=m,
                                resources=[], actor=ARCH)
        except Rejection:
            return []
        from . import agent_worker, worktree
        # #169 (root cause): launch in a FRESH isolated clone, the way claimed
        # workers and reviewers get it. The operator checkout is an opencode
        # project already pinned to whatever model it first used, and any
        # shared directory makes the TUI reuse a previous agent's session -
        # so a scope session started there ran the wrong model, or none. The
        # clone also keeps the architect off the user's working tree.
        # Failures are journalled, printed, and guard-bumped: a dead
        # architect must never look like an idle tick, and retries are
        # bounded (GUARD_CAP), not forever.
        scope_tag = f"scope-{_slug(t.id)}"
        try:
            self._reconcile_scope_sessions(scope_tag)
            worktree.cleanup(worktree.review_path(self.c.f.repo, scope_tag))
            scope_dir = worktree.checkout_at(self.c.f.repo, scope_tag,
                                             self._head())
            self._write_agent_model(scope_dir, m)
            if advisory_op:
                # Approved plan: persist the exact qualify op identity
                # in the intent BEFORE the prompt can be submitted;
                # settlement matches it against the ticket.qualified
                # fold, never timestamps.
                self.intents.record(
                    f"scope-{t.id}", kind="scope", ticket=t.id,
                    session=agent, cmd=[], cwd=str(scope_dir),
                    env={"model": m, "worker": agent,
                         "advisory_op_id": advisory_op,
                         "advisory_digest": advisory_digest},
                    lease_epoch=t.lease_epoch)
            self.agents.start(agent, fc.agent_kind(cap, m), str(scope_dir),
                              args=agent_worker.native_agent_args(cap, m),
                              label=_tab_label(t, "architect"))
            base_prompt = agent_worker.architect_scope_prompt(
                t.id, t.projection(), self._laws_text(),
                scope_cmd=self._submission_command(
                    "scope", t, name=agent, epoch=t.lease_epoch,
                    op_id=advisory_op or None),
                checkout=str(scope_dir))
            self.agents.prompt(agent, base_prompt
                + self._context_section(t, base_prompt)
                + self._role_skill_text("architect"))
        except Exception as e:  # noqa: BLE001 - infra, but never silent
            print(f"scope launch failed for ticket {t.id} ({agent}): {e!r}",
                  file=sys.stderr)
            self._launch_halt("scope", t, e)   # #271: visible on determinism
            count = self._scope_retry_bump(t)
            try:
                self.c.scope_launch_failed(
                    f"slf-{agent}-{count}", t.id, session=agent,
                    model=m, reason=repr(e), actor=ARCH)
            except Exception:  # noqa: BLE001 - journal best-effort
                pass
            try:
                # unique op id: the session name is reused across retries,
                # and a deduped worker_end leaks the slot - select_model
                # then returns None and the bounded retries starve silently
                # (#195)
                self.c.worker_end(f"wend-{agent}-{uuid.uuid4().hex[:8]}",
                                  agent, actor=ARCH)
            except Rejection:
                pass
            if advisory_op:
                try:
                    self.intents.remove(f"scope-{t.id}")
                except Exception:  # noqa: BLE001 - cleanup best-effort
                    pass
            return []
        try:
            if fc.coding_agent(cap, fc.agent_kind(cap, m)).get("submit_enter"):
                self.agents.press_enter(agent)
        except Exception:  # noqa: BLE001 - enter is a convenience, not a launch
            pass
        self.intents.record(f"scope-{t.id}", kind="scope", ticket=t.id,
                            session=agent, cmd=[], cwd=str(scope_dir),
                            env={"model": m, "worker": agent},
                            lease_epoch=t.lease_epoch)
        return [t.id]

    def _plan(self) -> list[str]:
        """Adaptive planning: launch the SAME temporary planner agent bootstrap
        uses, only on genuine exhaustion and only once per distinct state."""
        if self.execution != "real":
            return []
        if self._admission_paused():
            return []    # #217: the planner launch is new work
        state = self.c.state()
        needs, sig = self.c.needs_planning(state)
        if not needs or self.backend.live("planner"):
            return []
        cmd = [sys.executable, self.bin, "planner"]
        context = project_context_text(self.c)
        for p in obj_mod.report(state, obj_mod.load(self.c.f.objectives_path)):
            if p.get("gate") and p["gate"].get("status") == "cancelled":
                context += (f"Objective {p['id']} acceptance failed at scope "
                            f"{p['gate'].get('scope_digest', '')[:12]}: "
                            f"{p['gate'].get('findings')}\n"
                            f"Acceptance commands: {p.get('acceptance')}\n\n")
        env = {"CODIC_ROOT": str(self.c.f.root), "CODIC_EXECUTION": "real",
               "CODIC_BIN": self.bin, "CODIC_CONTROL": self.control,
               "CODIC_PLAN_SIG": sig, "CODIC_PLAN_CONTEXT": context}
        try:
            self.c.worker_start(f"wstart-planner-{uuid.uuid4().hex[:8]}",
                                "planner", role="planner",
                                ticket="", kind="plan", model=None, actor=REV)
        except Rejection:
            return []
        self.intents.record(f"plan-{sig[:12]}", kind="plan", ticket="", session="planner",
                            cmd=cmd, cwd=self.cwd, env=env)
        if self.agents is not None:
            # The planner is a short-lived CLI that runs its own agent; it is
            # not a Herdr pane. Track its pid durably so a restart does not
            # launch a second planner for the same exhaustion signature.
            pidp = self.c.f.state / "planner.pid"
            try:
                pid = int(pidp.read_text().strip())
                if _pid_alive(pid):
                    return []
            except (OSError, ValueError):
                pass
            try:
                log = open(self.c.f.state / "planner.log", "ab")
                try:
                    proc = subprocess.Popen(
                        cmd, cwd=self.cwd, env={**os.environ, **env},
                        stdout=log, stderr=log, start_new_session=True)
                finally:
                    log.close()
                pidp.write_text(f"{proc.pid}\n")
                return ["planner"]
            except OSError:
                try:
                    self.c.worker_end(
                        f"wend-planner-{uuid.uuid4().hex[:8]}", "planner",
                        actor=REV)
                except Rejection:
                    pass
                return []
        if self._launch("planner", cmd, env):
            return ["planner"]
        return []

    def _env(self, tid, *, ticket_extra, model=None) -> dict:
        env = {"CODIC_ROOT": str(self.c.f.root), "CODIC_TICKET": tid,
               "CODIC_CONTROL": self.control, "CODIC_BIN": self.bin,
               "CODIC_EXECUTION": self.execution}
        if model:
            env["CODIC_MODEL"] = model or ""
        env.update(ticket_extra)
        return env

    def _cache_gc(self) -> list[str]:
        """#211: garbage-collect the fleet's build cache. The build wrapper
        keys one cargo target dir per worktree path and nothing removed
        them: the cache filled /home and killed the runner mid-journal.
        Periodically delete target dirs whose worktree no longer exists
        (live worktrees are enumerated, never decoded back), keep dirs
        touched inside the grace window, and LRU-trim to the cap as the
        backstop."""
        cap = self.c.capacity
        root = cap.cache_root
        if not root:
            return []
        now = time.time()
        if now - getattr(self, "_cache_gc_at", 0.0) < cap.cache_gc_interval_secs():
            return []
        self._cache_gc_at = now
        try:
            return cache_gc.sweep(Path(root), self.c.f.state,
                                  max_bytes=cap.cache_max_bytes(),
                                  grace_secs=cap.cache_grace_secs())
        except OSError:
            return []

    def _budgets(self) -> list[str]:
        """Spend-cap enforcement (SPEC M4): record actual usage from the
        harness against the claim's cap instances, and when an instance is
        exhausted apply the cap's on_exhaustion action - stop the agent and
        fence the attempt (optionally quarantining the ticket), or refuse
        further admission only. Never silently one completion more."""
        from . import costing
        from . import worktree
        state = self.c.state()
        if not state.budgets:
            return []
        acts: list[str] = []
        for t in list(state.tickets.values()):
            if t.status != "implementing" or not getattr(t, "cap_locks", {}):
                continue
            clone = worktree.path_for(self.c.f.repo, t.id, t.lease_epoch)
            cost = costing.for_directory(clone)
            for cname, lk in dict(t.cap_locks).items():
                key = str(lk.get("key", ""))
                e = state.budgets.get(key)
                if e is None:
                    continue
                if cost is not None:
                    du = cost["usd"] - float(e.get("reported_usd", 0.0))
                    dt = cost["tokens"] - int(e.get("reported_tokens", 0))
                    if du > 1e-9 or dt > 0:
                        # deterministic op id over the observed totals: a
                        # retry of the same observation dedupes, never
                        # double-counts.
                        op = (f"bspend-{key}-{round(cost['usd'], 6)}-{cost['tokens']}")
                        try:
                            self.c.budget_spend(
                                op, key, usd=max(0.0, du), tokens=max(0, dt),
                                report_usd=cost["usd"],
                                report_tokens=cost["tokens"],
                                note="session cost", actor=CONT)
                            acts.append(f"spend:{cname}")
                            state = self.c.state()
                            e = state.budgets.get(key)
                        except Rejection:
                            pass
                if e and e.get("exhausted"):
                    action = str(lk.get("on_exhaustion", "stop"))
                    if action == "refuse":
                        continue    # block the next admission; do not stop
                    acts.append(f"cap-{action}:{cname}")
                    if self.execution == "real" and self.agents is not None \
                            and t.session:
                        try:
                            self.agents.stop(t.session)
                        except Exception:  # noqa: BLE001
                            pass
                        # #263: a capped attempt must stop at the server too
                        backend_mod.run_abort_hook(self.c.capacity,
                                                   t.session, self.c.f.root)
                    try:
                        self.c.attempt_fail(
                            f"af-cap-{t.id}-{t.lease_epoch}", t.id,
                            worker=t.leased_to or f"w-{_slug(t.id)}",
                            lease_epoch=t.lease_epoch,
                            reason=f"spend cap {cname} exhausted: "
                                   f"{e.get('spent_usd', 0)} USD / "
                                   f"{e.get('spent_tokens', 0)} tokens",
                            actor=CONT)
                    except Rejection:
                        pass
                    if action == "quarantine":
                        try:
                            self.c.quarantine(f"qn-cap-{t.id}-{t.lease_epoch}",
                                              t.id,
                                              reason=f"spend cap {cname} exhausted; "
                                                     "maintainer must verify and resume",
                                              actor=CONT)
                        except Rejection:
                            pass
        return acts

    def _launch(self, session: str, cmd: list[str], env: dict) -> bool:
        # #277: last-moment authorization re-check - never start a worker
        # whose model provider has drained since it was admitted.
        if self._model_drained(str((env or {}).get("model") or "")):
            return False
        launch = getattr(self.backend, "launch", None)
        if launch is None:
            # The interactive agent backend wraps Herdr agents only; it has
            # no raw command launcher. Nothing was started.
            return False
        try:
            launch(session, cmd, self.cwd, env)
            return True
        except (BackendError, ValueError):
            return False  # already live or backend refused; reconciler will settle it
