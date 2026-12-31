"""codic.controller — the deterministic control plane.

One transaction = one logical transition. Every mutation runs under the
single-writer lock: replay the journal to current State, validate the
transition against that State (admission, eligibility, fencing, mechanical
laws), commit exactly one event durably, then regenerate the projections.
CLI commands and the M1 runner both call these methods, so there is exactly
one implementation of scheduling, admission and state transition.

Idempotency: each call carries a caller-supplied `op_id` that identifies an
INTENT. A retry of the same intent (same op_id) returns the recorded result
and writes nothing new. A genuinely new execution of an identical command
carries a new op_id and is applied. This is what lets a caller that crashed
before its acknowledgement retry safely without double-applying.

Fencing: a claim mints a monotonically increasing lease epoch per ticket.
Submit and attempt-fail must present the current epoch; a stale worker whose
lease was expired or requeued presents an old epoch and is refused.
"""
from __future__ import annotations

import copy
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import capacity as capacity_mod
from . import (budgets, contracts, eligibility, knowledge, laws, model, preconditions,
               planning, policy as policy_mod, projections)
from . import resources as res_mod
from . import evidence as evstore
from . import objectives as obj_mod
from .events import make
from .fs import now_utc, single_writer
from .journal import Journal, JournalError
from .paths import Codic

UTC = "%Y-%m-%dT%H:%M:%SZ"


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, UTC).replace(tzinfo=timezone.utc)


def _fmt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(UTC)


def _clean_labels(labels) -> list[str]:
    """Normalize free-form ticket labels: comma-split, trim, drop blanks,
    and de-duplicate while preserving first-seen order."""
    out: list[str] = []
    values = [labels] if isinstance(labels, str) else (labels or [])
    for value in values:
        for part in str(value).split(","):
            label = part.strip()
            if label and label not in out:
                out.append(label)
    return out


class Rejection(Exception):
    """A validated refusal: no event is written."""


class Outcome:
    def __init__(self, result: dict, deduped: bool, seq: int | None):
        self.result = result
        self.deduped = deduped
        self.seq = seq

    def __repr__(self) -> str:
        return f"Outcome(result={self.result}, deduped={self.deduped}, seq={self.seq})"


class Controller:
    def __init__(self, f: Codic, lease_ttl_secs: int | None = None):
        self.f = f
        self.journal = Journal(f.events_dir)
        self.capacity = capacity_mod.Capacity.load(f.capacity_path)
        # #161: specialist gates are legitimately multi-hour work; the
        # operator raises [harness].lease_ttl_secs instead of inheriting a
        # constructor default.
        if lease_ttl_secs is None:
            lease_ttl_secs = int(self.capacity.harness.get(
                "lease_ttl_secs") or 3600)
        self.lease_ttl = lease_ttl_secs
        self.policy = policy_mod.Policy.load(f.policy_path)
        # Monetary admission is Fleet policy (codic_fleet.spend), not Core.
        # Fleet installs a hook; a Core-only controller leaves it None and
        # claims carry no monetary reservations (declared-mode behavior).
        self.spend_admission = None
        # Execution admission (model selection, provider resolution, resource
        # and concurrency admission, family, window drains) is Fleet policy
        # (codic_fleet.exec_admission), not Core. Fleet installs a hook; a
        # Core-only controller leaves it None and claims with the caller's
        # model and resources and no capacity admission (declared mode).
        self.exec_admission = None
        # Slot admission for non-claim workers (reviewer/approver profile
        # eligibility, concurrency, provider attribution) is Fleet policy.
        self.slot_admission = None
        # Stage policy for verdict/approve (execution-profile eligibility and
        # model-family independence) is Fleet policy; Core keeps only the
        # identity self-certification refusals (an authority rule).
        self.stage_policy = None
        # The model->family map is Fleet policy (capacity.toml [models]).
        # Without a resolver Core records only the family a caller states.
        self.family_of = None
        # Incremental replay cache: RAW reducer state (never
        # reconstruction-modified, never exposed) plus the journal
        # fingerprint it was built from. state() returns deep copies
        # with reconstruction projected on the copy; _transact always
        # replays fully under the lock and invalidates on commit.
        self._inc_state = None
        self._inc_seq = 0
        self._inc_fp = None

    # -- read-only ---------------------------------------------------------
    def state(self) -> model.State:
        return self._replay_state()

    def _journal_fingerprint(self):
        """Identity hint of the current journal view: event-file
        count, max seq, total bytes, directory mtime (names + stat
        only, no content reads). Detects appends, removals, gaps
        below the head, and size-changing edits; same-size in-place
        tampering is invisible to reads and is caught by the
        mutation-time full validation in _transact."""
        d = self.f.events_dir
        try:
            dir_mtime = d.stat().st_mtime_ns
            count = 0
            max_seq = 0
            total = 0
            for p in os.scandir(d):
                if not p.name.endswith(".json"):
                    continue
                stem = p.name[:-5]
                if not stem.isdigit():
                    continue
                count += 1
                if int(stem) > max_seq:
                    max_seq = int(stem)
                total += p.stat().st_size
        except OSError:
            return None
        return (count, max_seq, total, dir_mtime)

    def _invalidate_incremental(self) -> None:
        self._inc_state = None
        self._inc_seq = 0
        self._inc_fp = None

    def _replay_state(self) -> model.State:
        fp = self._journal_fingerprint()
        if fp is not None and fp == self._inc_fp \
                and self._inc_state is not None:
            st = copy.deepcopy(self._inc_state)
            self._reconstruct_window_drains(st)
            return st
        if self._inc_state is not None and fp is not None \
                and self._inc_fp is not None \
                and fp[0] >= self._inc_fp[0] and fp[1] >= self._inc_seq \
                and fp[2] >= self._inc_fp[2]:
            # Append-only growth (count/max/total never shrink vs the
            # cached fingerprint): suffix advance is sound. Anything
            # else (truncation, deletion, replacement) falls through to
            # full validated replay, which fails closed on gaps/corruption.
            try:
                new_events = self.journal.read_since(self._inc_seq)
            except JournalError:
                new_events = None
            if new_events is not None and (
                    not new_events
                    or new_events[0].seq == self._inc_seq + 1):
                cand = copy.deepcopy(self._inc_state)
                for ev in new_events:
                    model.apply(cand, ev)
                self._inc_state = cand
                self._inc_seq = cand.seq
                # Stable-identity install: only key the cache by the
                # fingerprint if it is still current after the read;
                # an append racing construction leaves fp unset so the
                # next call advances again instead of serving stale.
                self._inc_fp = fp if fp == self._journal_fingerprint() \
                    else None
                st = copy.deepcopy(cand)
                self._reconstruct_window_drains(st)
                return st
        # Cold / fallback: full validated replay (fail-closed on
        # gaps/corruption exactly as before).
        st = model.replay(self.journal.read())
        self._inc_state = st
        self._inc_seq = st.seq
        self._inc_fp = fp if fp is not None and fp == \
            self._journal_fingerprint() else None
        out = copy.deepcopy(st)
        self._reconstruct_window_drains(out)
        return out

    def _reconstruct_window_drains(self, state: model.State) -> None:
        """#290: re-mark automatic drains for still-open windows.

        A window.open emitted while its declared providers were
        already drained records no `drains` payload (controller lists
        only newly marked ones), so replaying such a journal after
        the providers were lifted (by the pre-RC17 orphan path) would
        leave the active window unprotected. Recompute from declared
        capacity exactly as window_open does at open time: for lane
        closure resources, drains not in the closure and not already
        drained are marked auto by the window's ticket and listed in
        the lane's window_drains. Idempotent per replay; manual
        drains are never claimed."""
        for lane, e in list(state.resource_ledger.items()):
            wins = e.get("windows") or {}
            if not wins:
                continue
            closure = self.capacity.resource_closure([lane])
            declared: list[str] = []
            for r in closure:
                for d in self.capacity.resource_drains(r):
                    if d not in closure and d not in declared:
                        declared.append(d)
            if not declared:
                continue
            ticket = str(next(iter(wins.values())).get("ticket") or "")
            cur = list(e.get("window_drains") or [])
            changed = False
            for d in declared:
                en = res_mod.entry(state.resource_ledger, d)
                if en.get("drained"):
                    continue
                res_mod.mark_drained(
                    state.resource_ledger, d, by=ticket,
                    reason=f"window {ticket} on {lane} "
                           f"(replay reconstruction, #290)")
                if d not in cur:
                    cur.append(d)
                    changed = True
            if changed:
                e["window_drains"] = cur

    def reload_config(self) -> None:
        """Re-read capacity.toml and policy.toml from disk (live config).

        Scheduling preferences apply prospectively: existing leases and
        reservations are untouched; only future claims, model selection and
        authority checks use the new values. A malformed edit raises and the
        caller keeps the last good config in force (fail closed, never partial).
        Laws and objectives are already re-read per operation."""
        cap = capacity_mod.Capacity.load(self.f.capacity_path)
        pol = policy_mod.Policy.load(self.f.policy_path)
        self.capacity, self.policy = cap, pol
        # Reconstruction depends on capacity: drop the incremental
        # cache so the next read replays under the new config.
        self._invalidate_incremental()

    def _priority(self, value) -> tuple[int, str]:
        """Resolve a priority class/integer before the transaction; an unknown
        class is a refusal, never an implicit default."""
        try:
            return self.capacity.resolve_priority(value)
        except ValueError as e:
            raise Rejection(f"priority: {e}") from None

    def _profile(self, value) -> str:
        """Resolve an execution profile name before the transaction; an
        unknown profile is a refusal, never an implicit default."""
        try:
            return self.capacity.resolve_profile(value)
        except ValueError as e:
            raise Rejection(f"profile: {e}") from None

    def _escalation(self, t, cause: str, detail: str) -> dict | None:
        """Bounded profile escalation for a SUBSTANTIVE failure: an
        authoritative reject or a work-product attempt failure. Provider
        errors, quota exhaustion and infrastructure failures never reach
        this path — they produce no verdict and are recorded
        non-substantive. Escalation is opt-in per profile (escalate_to) and
        bounded per ticket by profile.max_escalations."""
        cap = self.capacity
        cur = model.effective_profile(t, cap.profile_default)
        nxt = cap.profile_escalate(cur)
        if not nxt or nxt not in cap.profiles:
            return None
        if t.escalations >= cap.max_escalations:
            return None
        return {"from": cur, "to": nxt, "cause": cause,
                "reason": str(detail or "")[:300]}

    # -- transaction core --------------------------------------------------
    def _transact(self, op_id: str, etype: str, ticket: str | None,
                  actor: dict, build) -> Outcome:
        if not op_id:
            raise Rejection("every mutation needs an op_id (intent identity)")
        with single_writer(self.f.writer_lock):
            # Mutation-time authority: always a full validated replay
            # under the lock, never the incremental read cache.
            state = model.replay(self.journal.read())
            self._reconstruct_window_drains(state)
            if op_id in state.op_results:
                return Outcome(state.op_results[op_id], True, None)
            payload, result = build(state)
            ev = make(etype, op_id=op_id, actor=actor, ticket=ticket,
                      payload=payload, at=now_utc(), seq=self.journal.next_seq(),
                      result=result)
            self.journal.append(ev)
            model.apply(state, ev)
            projections.render(self.f, state, capacity=self.capacity)
            # Never publish this working state (reconstructed before
            # apply) as the read cache; invalidate so the next read
            # rebuilds from the committed journal fold.
            self._invalidate_incremental()
            return Outcome(result, False, ev.seq)

    # -- planning ----------------------------------------------------------
    def add_ticket(self, op_id, tid, *, title, role, question, acceptance,
                   files, deps, priority=None, actor, objective="",
                   resources=None, kind="", workload="",
                   workload_timeout=0, gate_for="", scope_digest="",
                   spec="", commands=None, attempt=0,
                   acceptance_timeout=0, profile=None,
                   requires_device=False, evidence_only=False,
                   labels=None) -> Outcome:
        contract = {"question": question, "acceptance": acceptance,
                    "files": list(files), "role": role,
                    "resources": list(resources or []), "kind": str(kind or ""),
                    "workload": str(workload or ""),
                    "workload_timeout": int(workload_timeout or 0),
                    "gate_for": str(gate_for or ""),
                    "scope_digest": str(scope_digest or ""),
                    "spec": str(spec or ""),
                    "commands": list(commands or []),
                    "attempt": int(attempt or 0),
                    "acceptance_timeout": int(acceptance_timeout or 0)}
        # #210: the device obligation rides the contract. Stored only when
        # set so existing tickets' digests and journals stay stable.
        if requires_device:
            contract["requires_device"] = True
        # #242: verification-only obligation. The work product is the run-log
        # evidence; a submission may carry zero tree changes when the base
        # already satisfies the acceptance. Stored only when set, so existing
        # tickets' digests and journals stay stable.
        if evidence_only:
            contract["evidence_only"] = True
        # Labels: free-form tags carried in the contract but absent from
        # the digest projection, so labeling never changes contract
        # identity. The key is absent when empty to keep stored bodies
        # and older journals minimal.
        _labels = _clean_labels(labels)
        if _labels:
            contract["labels"] = _labels
        if contract.get("requires_device"):
            dev = self.capacity.device_resource
            if not dev or dev not in self.capacity.resources:
                raise Rejection(
                    "requires_device needs [harness] device_resource naming "
                    "a defined [resources.*] lane (refusing a device ticket "
                    "that no lane can serialize)")
        if kind == "validation":
            if not contract["workload"]:
                raise Rejection("a validation ticket needs a workload command")
            if not contract["resources"]:
                raise Rejection("a validation ticket needs a resource")
        if kind == "acceptance":
            if not contract["gate_for"] or not contract["scope_digest"]:
                raise Rejection("an acceptance gate needs gate_for and scope_digest")
            if not contract["commands"]:
                raise Rejection("an acceptance gate needs at least one command")

        def build(state: model.State):
            priority_value, priority_class = self._priority(priority)
            prof_name = self._profile(profile)
            if str(tid) in state.tickets:
                raise Rejection(f"ticket {tid} already exists")
            dep_ids = [str(d) for d in deps]
            eligibility.check_deps(state, dep_ids)
            # #244: a recorded blocker may have named a ticket that did not
            # exist yet ("needs X to EXIST"). Creating X is where a cycle
            # through that stored blocker becomes real, so recheck here.
            self._check_plan_acyclic(state, {str(tid): dep_ids})
            digest = contracts.store(self.f.contracts_dir, str(tid), contract)
            payload = {"contract": contract, "deps": dep_ids,
                       "priority": priority_value,
                       "priority_class": priority_class,
                       "profile": prof_name,
                       "role": role, "title": title, "objective": str(objective)}
            result = {"ticket": str(tid), "status": "proposed",
                      "contract_digest": digest, "priority": priority_value,
                      "priority_class": priority_class, "profile": prof_name}
            return payload, result
        return self._transact(op_id, "ticket.add", str(tid), actor, build)

    # -- worker pull / submit ---------------------------------------------
    def claim(self, op_id, tid, *, worker, actor, model_id=None, resources=None,
              session=None) -> Outcome:
        def build(state: model.State):
            cap_locks: dict[str, dict] = {}
            if state.admission != "running":
                raise Rejection(f"admission is {state.admission}; no new claims")
            t = state.get(tid)
            if t is None:
                raise Rejection(f"no ticket {tid}")
            eligibility.assert_acyclic(state, str(tid))
            if t.quarantined:
                raise Rejection(f"ticket {tid} is quarantined (uncertain external "
                                f"ownership); a maintainer must resolve it before re-claim")
            if t.held:
                raise Rejection(f"ticket {tid} is held")
            if not model.deps_done(state, t):
                missing = [d for d in t.deps
                           if state.get(d) is None or state.get(d).status != "done"]
                raise Rejection(f"ticket {tid} blocked on {', '.join(map(str, missing))}")
            if t.status != "proposed":
                raise Rejection(f"ticket {tid} is {t.status}, not claimable")
            declared = self.policy.precond_mode == "declared"
            if declared:
                # Declared mode: the evaluator is the only methodology gate.
                ok, refusals = preconditions.evaluate(
                    state, t, "claim", self.policy.precond_rules)
                if not ok:
                    raise Rejection(
                        f"ticket {tid} cannot claim (policy rev "
                        f"{state.policy_rev}): " + "; ".join(refusals))
            # #259: atomic, deterministic claim-time scope arbitration.
            # DECLARED scope (this ticket's contract files) is not yet a
            # reservation - it becomes one here, at claim. But a scope
            # already HELD by another ticket that can move work or hold
            # integration (implementing/review/approval/merge) is real, and
            # two tickets cannot own the same path at once. The requalification
            # arm lets mutually-declared proposed tickets reach eligibility
            # together; this is the safety net that keeps the claim of the
            # second out until the first releases. Journal single-writer makes
            # the check atomic: exactly one overlapping ticket claims per
            # revision; the loser is refused here and reconsidered
            # automatically when the holder completes (qual_requalify).
            conflict = planning.reservation_conflict(
                state, model.effective_scope(t), exclude=tid, active_only=True)
            if conflict and not declared:
                oid, pairs = conflict
                detail = ", ".join(f"{r!r} ~ {h!r}" for r, h in pairs[:4])
                raise Rejection(
                    f"ticket {tid} cannot claim: its write scope overlaps "
                    f"ticket {oid}{planning.holder_note(state, oid)} - "
                    f"{detail}; that ticket holds it actively. Continue work "
                    f"outside the conflict or ask the maintainer to resequence.")
            # #179: implementation admission requires a valid architectural
            # qualification for the CURRENT contract digest (or a maintainer
            # override), whenever the project has an architect and has not
            # disabled the requirement. The runner additionally checks
            # source-revision freshness before dispatch.
            if self.capacity.qualification_enforced and \
                    not planning.skips_qualification(t) and not declared:
                # gate-m0-1 (#240, issue #239): mechanical gate kinds are
                # exempt everywhere else - ticket_qualify REFUSES to qualify
                # them ("mechanical, not qualified"), ticket_scope refuses
                # them, the #181 auto-bypass skips them. Demanding a
                # qualification that can never exist left the gate ticket
                # unclaimable without a per-ticket maintainer override.
                qwhy = planning.qualification_block(t)
                if qwhy:
                    raise Rejection(
                        f"ticket {tid} is not implementation-eligible: {qwhy} "
                        "(codic ticket qualify <id> --outcome ..., maintainer "
                        "qual-override, or [qualification] required = false)")
            cap = laws.max_attempts(laws.load(self.f.laws_dir))
            if cap is not None and t.repairs >= cap:
                raise Rejection(
                    f"ticket {tid} has {t.repairs} unsuccessful repairs, at the "
                    f"max_attempts law limit of {cap}; failing closed — needs a "
                    f"maintainer decision (amend, requeue with new evidence, or "
                    f"raise the law)")
            # dynamic worker pool: reserve a slot + resources atomically with the
            # lease, against the fresh replayed state, and pin the selection.
            kind = str(t.contract.get("kind", ""))
            is_acceptance = kind == "acceptance"
            is_window = kind in ("validation", "acceptance")
            # Execution admission — model selection, provider resolution,
            # resource-closure admission, concurrency admission, family
            # attribution and window drain resolution — is Fleet policy:
            # codic_fleet.exec_admission installs it as `exec_admission`.
            # Core carries no model, provider, family or quota semantics; a
            # Core-only controller (no hook) claims with the caller's model
            # and resources and performs no capacity admission (the
            # declared-mode behavior).
            if self.exec_admission is not None:
                adm = self.exec_admission(state, t, model_id, resources,
                                          is_window, is_acceptance) or {}
                sel_model = adm.get("model")
                provider = adm.get("provider")
                res = list(adm.get("resources", []))
                family = str(adm.get("family", ""))
                drains = [str(d) for d in adm.get("drains", [])]
                charge_role = str(adm.get("charge_role", t.role))
                resource_restore = dict(adm.get("resource_restore", {}))
            else:
                sel_model = model_id
                provider = None
                res = [str(r) for r in (resources or [])]
                for r in (t.contract.get("resources", []) or []):
                    if str(r) not in res:
                        res.append(str(r))
                family = ""
                drains: list[str] = []
                charge_role = t.role
                resource_restore = {}
            # Monetary authority, budget headroom, spend caps, and the
            # authority-law cost-class restriction are execution admission:
            # Fleet provides them via spend_admission (codic_fleet.spend).
            # Core carries no monetary vocabulary; a Core-only project (no
            # hook) claims with no monetary reservations.
            if self.spend_admission is not None and sel_model:
                cap_locks = self.spend_admission(state, t, sel_model,
                                                   declared) or {}
            epoch = t.lease_epoch + 1
            deadline = _fmt(_parse(now_utc()) + timedelta(seconds=self.lease_ttl))
            payload = {"worker": worker, "lease_epoch": epoch,
                       "contract_digest": t.contract_digest, "law_rev": state.law_rev,
                       "lease_deadline": deadline, "model": sel_model,
                       "provider": provider, "resources": res, "session": session,
                       "family": family,
                       "kind": "window" if is_window else "implement",
                       "charge_role": charge_role,
                       "cap_locks": cap_locks,
                       "drains": drains,
                       "drain_reason": (f"window {tid}" if is_window else ""),
                       "workload": (str(t.contract.get("workload", "")) if is_window else ""),
                       "workload_timeout": int(t.contract.get("workload_timeout", 0) or 0),
                       "resource_restore": resource_restore,
                        "policy_rev": state.policy_rev}
            result = {"ticket": str(tid), "lease_epoch": epoch,
                      "pinned_contract": t.contract_digest, "pinned_law": state.law_rev,
                      "lease_deadline": deadline, "model": sel_model, "provider": provider,
                      "resources": res, "attempts": t.attempts + 1,
                      "kind": payload["kind"], "drains": drains,
                      "workload": payload["workload"],
                      "workload_timeout": payload["workload_timeout"]}
            if declared and conflict:
                # Amendment B: overlap is coordination metadata, not a
                # dependency or a refusal, in declared mode.
                oid, pairs = conflict
                detail = ", ".join(f"{r!r} ~ {h!r}" for r, h in pairs[:4])
                result["coordination"] = (
                    f"write scope overlaps ticket {oid} ({detail}); overlap "
                    "is coordination metadata, not a technical dependency")
            return payload, result
        return self._transact(op_id, "ticket.claim", str(tid), actor, build)

    def submit(self, op_id, tid, *, worker, lease_epoch, commit, evidence, actor) -> Outcome:
        def build(state: model.State):
            t = self._fence(state, tid, worker, lease_epoch)
            # #267: an open execution-scoped window means the ticket's own
            # workload is still running. Submitting past it would release the
            # assignment under a live workload (release-hook race) and send a
            # reviewer to judge evidence that is still being written.
            open_wins = res_mod.ticket_open_window(state.resource_ledger, tid)
            if open_wins:
                raise Rejection(
                    f"{tid} has an open resource window on "
                    f"{', '.join(open_wins)}: finish the workload and close "
                    "it (`codic window close <ticket> --resource ...`) "
                    "before submitting")
            # #281: a pending durable window wait on THIS lease means the
            # required workload has not run yet. Submitting would release
            # the lease and silently drop the queue place, sending the
            # ticket to review without the evidence it is waiting to
            # produce. The exits are acquiring the window or explicitly
            # cancelling the wait.
            waits = [(rname, q) for rname, q in
                     res_mod.ticket_window_wait(state.resource_ledger, tid)
                     if q.get("session") == t.session
                     and int(q.get("epoch", -1)) == int(lease_epoch)]
            if waits:
                raise Rejection(
                    f"{tid} has a pending resource-window wait on "
                    f"{waits[0][0]}: the required workload has not run "
                    "yet; acquire the window or cancel the wait "
                    "(`codic window cancel`) before submitting")
            if t.pinned_contract is None:
                raise Rejection(f"ticket {tid} has no pinned contract")
            # A rejected revision cannot be re-reviewed: the verdict op id is
            # keyed on (ticket, commit, evidence) - the right idempotency key
            # (#132/#133) - so it is SPENT for this revision, and a re-submitted
            # byte-identical commit can only ever produce a duplicate operation
            # (#154). Refuse at the door; new evidence cannot change a verdict
            # about code.
            if commit and commit in model.rejected_revisions(t) and \
                    not t.contract.get("evidence_only"):
                # #242: for an evidence-only contract the work product IS the
                # evidence; re-verification of the same revision with a new
                # run log is the designed lifecycle, not a duplicate verdict.
                # #252: the same exception applies, narrowly, when the newest
                # rejection of this exact revision was EVIDENCE-BASED and the
                # bundle submitted now is new - the finding demanded fresh
                # evidence, and the op key re-binds the decision to
                # (commit, new evidence) for real. A code-based rejection
                # never opens the door.
                if not model.evidence_rebased_resubmit(t, commit,
                                                       evstore.digest(evidence)):
                    raise Rejection(
                        f"{tid} resubmits already-rejected revision {commit[:8]}: "
                        f"the recorded verdict stands and its submission op id is "
                        f"spent. Change the work, or attempt-fail with the blocker.")
            digest = evstore.store(self.f.evidence_dir, evidence)
            payload = {"worker": worker, "lease_epoch": int(lease_epoch),
                       "commit": commit, "evidence": digest,
                       "contract_digest": t.pinned_contract}
            return payload, {"ticket": str(tid), "status": "review_ready",
                             "commit": commit, "evidence_digest": digest}
        return self._transact(op_id, "ticket.submit", str(tid), actor, build)

    def ticket_scope(self, op_id, tid, *, by, guidance=None, contract=None,
                     actor) -> Outcome:
        """Record an architect scoping run on an UNCLAIMED proposed ticket
        (#feature: architect stage). The contract itself is untouched - the
        architect answers HOW, not WHAT - so nothing is invalidated; the
        binding is the contract digest the scope was written against, so a
        later amendment re-opens the ticket for scoping. Guidance is stored
        as evidence and reaches the implementer as an advisory plan."""
        def build(state: model.State):
            t = state.get(tid)
            if t is None:
                raise Rejection(f"no ticket {tid}")
            if t.status != "proposed":
                raise Rejection(f"{tid} is {t.status}; scoping applies only to "
                                f"unclaimed proposed work")
            if t.leased_to:
                raise Rejection(f"{tid} is leased to {t.leased_to}; scoping "
                                f"waits for the claim to end")
            if str(t.contract.get("kind", "")) in ("acceptance", "validation"):
                raise Rejection(f"{tid} is a {t.contract.get('kind')} ticket; "
                                f"it is mechanical, not scoped")
            d = contracts.digest(t.contract)
            if contract and not d.startswith(str(contract)):
                raise Rejection(f"contract changed under the architect: asked "
                                f"{contract!r}, current is {d[:12]}; scope "
                                f"against the current revision")
            payload = {"by": str(by), "contract_digest": d}
            if guidance is not None and str(guidance).strip():
                payload["guidance"] = evstore.store(
                    self.f.evidence_dir,
                    str(guidance).strip()[:20000] + "\n")
            return payload, {"ticket": str(tid), "scoped": d[:12],
                             "guidance": payload.get("guidance", "")}
        return self._transact(op_id, "ticket.scoped", str(tid), actor, build)

    def ticket_qualify(self, op_id, tid, *, by, outcome, guidance=None,
                       reason=None, contract=None, source_revision=None,
                       blocked_by=None, actor) -> Outcome:
        """Record the architect's QUALIFICATION of a ticket (#179): an
        explicit outcome bound to the contract digest and the source
        revision investigated. Unlike ticket_scope (advisory enrichment,
        kept for compatibility), this is the admission gate when the
        project enforces qualification: only qualified/self_sufficient
        admit; every other outcome is a named block a maintainer can see.
        #244: a blocked_dependency may name its blocker STRUCTURALLY via
        blocked_by (stored on the qualification as blockers - never
        overwriting declared deps; refused for other outcomes, self-deps,
        and cycles). The re-qualification check watches declared deps AND
        blockers so it follows real completion; scope/redesign proposals
        still travel via the existing propose/amend paths under their own
        authority rules."""
        def build(state: model.State):
            t = state.get(tid)
            if t is None:
                raise Rejection(f"no ticket {tid}")
            if t.status != "proposed":
                raise Rejection(f"{tid} is {t.status}; qualification applies "
                                f"only to unclaimed proposed work")
            if t.leased_to:
                raise Rejection(f"{tid} is leased to {t.leased_to}; "
                                f"qualification waits for the claim to end")
            if str(t.contract.get("kind", "")) in ("acceptance", "validation"):
                raise Rejection(f"{tid} is a {t.contract.get('kind')} ticket; "
                                f"it is mechanical, not qualified")
            o = str(outcome).strip()
            if o not in planning.QUAL_OUTCOMES:
                raise Rejection(f"unknown qualification outcome {o!r}; "
                                f"expected one of {list(planning.QUAL_OUTCOMES)}")
            d = contracts.digest(t.contract)
            if contract and not d.startswith(str(contract)):
                raise Rejection(f"contract changed under the architect: asked "
                                f"{contract!r}, current is {d[:12]}; qualify "
                                f"against the current revision")
            if o not in planning.QUAL_ELIGIBLE and not str(reason or "").strip():
                raise Rejection(f"outcome {o!r} must carry --reason: the block "
                                f"has to name what would unblock it")
            # #244: structural blocker capture. Only a dependency block may
            # name deps; self-deps and cycles would park the ticket on
            # itself forever. Unknown dep ids stay allowed - "needs another
            # ticket to EXIST first" is a legitimate block.
            deps_named = list(dict.fromkeys(
                str(x).strip() for x in (blocked_by or []) if str(x).strip()))
            if deps_named:
                if o != "blocked_dependency":
                    raise Rejection(
                        f"--blocked-by is only meaningful for "
                        f"blocked_dependency, not {o!r}")
                if str(tid) in deps_named:
                    raise Rejection(f"{tid} cannot block on itself")
                try:
                    self._check_plan_acyclic(
                        state, {str(tid): list(t.deps) + deps_named})
                except Rejection:
                    raise Rejection(
                        f"blocked_by {deps_named} introduces a dependency "
                        f"cycle through {tid}") from None
            payload = {"by": str(by), "contract_digest": d, "outcome": o}
            if deps_named:
                payload["blocked_by"] = deps_named
            if str(reason or "").strip():
                payload["reason"] = str(reason).strip()[:2000]
            if source_revision:
                payload["source_revision"] = str(source_revision)
            if guidance is not None and str(guidance).strip():
                payload["guidance"] = evstore.store(
                    self.f.evidence_dir,
                    str(guidance).strip()[:20000] + "\n")
            return payload, {"ticket": str(tid), "outcome": o,
                             "qualified": d[:12],
                             "guidance": payload.get("guidance", "")}
        out = self._transact(op_id, "ticket.qualified", str(tid), actor, build)
        # #181: contract_correction and maintainer_decision are not
        # auto-requeue conditions - they open a maintainer decision (visible,
        # ackable) instead of silently waiting.
        o = str(outcome).strip()
        if not out.deduped and o in ("contract_correction", "maintainer_decision"):
            d12 = str(out.result.get("qualified", ""))[:12]
            try:
                self.decision_open(
                    f"qdec-{tid}-{d12}-{o}",
                    {"id": f"qualification:{tid}",
                     "kind": "qualification", "severity": "warning",
                     "subject": f"ticket {tid}: architect outcome {o}",
                     "reason": str(reason or "").strip(),
                     "tickets": [str(tid)],
                    "actions": ["amend the contract",
                                "codic ticket qual-override", "cancel"]},
                    actor=actor)
            except Rejection:
                pass   # a decision for this ticket is already open
        elif not out.deduped:
            # any other outcome supersedes an open qualification decision
            try:
                self.decision_resolve(
                    f"qdec-res-{tid}-{str(out.result.get('qualified', ''))[:12]}",
                    f"qualification:{tid}",
                    resolution=f"re-qualified: {o}", actor=actor)
            except Rejection:
                pass
        return out

    def qual_bypass(self, op_id, tid, *, by, reason, count, actor) -> Outcome:
        """#181: the bounded VISIBLE escape. When the qualification stage
        itself cannot run (launch failures, provider outage, model
        unprovisioned) the admission gate must not starve the ticket
        forever and must not bypass silently: at the guard cap the runner
        records this event for the current digest, admission proceeds
        unqualified, and the journal, the projection and `codic doctor`
        all name the bypass, the failed stage and the count. Bound to the
        digest: an amendment re-arms the gate."""
        def build(state: model.State):
            t = state.get(tid)
            if t is None:
                raise Rejection(f"no ticket {tid}")
            d = contracts.digest(t.contract)
            if (t.qual_bypass or {}).get("digest") == d:
                raise Rejection(f"{tid} is already bypassed for this contract")
            return ({"by": str(by), "contract_digest": d,
                     "reason": str(reason)[:2000], "count": int(count)},
                    {"ticket": str(tid), "bypassed": d[:12]})
        return self._transact(op_id, "ticket.qual_bypass", str(tid), actor, build)

    def qual_override(self, op_id, tid, *, by, reason, actor) -> Outcome:
        """Maintainer override (#179): admit implementation despite the
        architect's block (or absence). Bound to the current contract
        digest - an amendment invalidates it like everything else."""
        def build(state: model.State):
            if actor.get("role") != "maintainer":
                raise Rejection("only a maintainer can override architectural "
                                "qualification")
            t = state.get(tid)
            if t is None:
                raise Rejection(f"no ticket {tid}")
            if t.status not in ("proposed",):
                raise Rejection(f"{tid} is {t.status}; overrides apply to "
                                f"proposed work")
            if not str(reason or "").strip():
                raise Rejection("an override must carry a reason")
            return ({"by": str(by), "contract_digest": contracts.digest(t.contract),
                     "reason": str(reason).strip()[:2000]},
                    {"ticket": str(tid), "overridden": True})
        out = self._transact(op_id, "ticket.qual_override", str(tid), actor, build)
        if not out.deduped:
            try:
                self.decision_resolve(
                    f"qdec-res-{tid}-ov", f"qualification:{tid}",
                    resolution=(f"maintainer override: "
                                f"{str(reason).strip()[:200]}"), actor=actor)
            except Rejection:
                pass   # no qualification decision was open
        return out

    def model_degraded(self, op_id, tid, *, session, model, requested,
                       effective, actor) -> Outcome:
        """Journal that an agent session is verifiably running a different
        model variant than the ticket's route configures (#160). This is an
        observation, not a transition: it never changes ticket state, it
        makes silent degradation visible in status and agents."""
        def build(state: model.State):
            t = state.get(tid)
            if t is None:
                raise Rejection(f"no ticket {tid}")
            payload = {"session": str(session), "model": str(model),
                       "requested": str(requested),
                       "effective": str(effective)}
            return payload, {"ticket": str(tid), "degraded": str(effective)}
        return self._transact(op_id, "model.degraded", str(tid), actor, build)

    def scope_launch_failed(self, op_id, tid, *, session, model, reason,
                            actor) -> Outcome:
        """Journal that an architect scope session could not be started
        (#169). Scoping is enrichment, so the ticket proceeds regardless -
        but the exception must not die in a `return []`: without this event
        a launch that fails every tick is indistinguishable from an idle
        board."""
        def build(state: model.State):
            t = state.get(tid)
            if t is None:
                raise Rejection(f"no ticket {tid}")
            payload = {"session": str(session), "model": str(model),
                       "reason": str(reason)[:400]}
            return payload, {"ticket": str(tid), "session": str(session)}
        return self._transact(op_id, "scope.launch_failed", str(tid), actor,
                              build)

    def work_orphaned(self, op_id, tid, *, lease_epoch, commit, cwd, reason,
                      actor) -> Outcome:
        """Record committed work that no submission will ever reference
        (#161): the lease expired under a running session, the agent
        finished and committed, and submit is fenced out. This is an
        observation, not a transition - it makes the hour of work
        observable instead of leaving only a fresh claim behind."""
        def build(state: model.State):
            t = state.get(tid)
            if t is None:
                raise Rejection(f"no ticket {tid}")
            payload = {"lease_epoch": int(lease_epoch),
                       "commit": str(commit), "cwd": str(cwd or ""),
                       "reason": str(reason or "")[:400]}
            return payload, {"ticket": str(tid), "orphaned": str(commit)}
        return self._transact(op_id, "work.orphaned", str(tid), actor, build)

    def attempt_fail(self, op_id, tid, *, worker, lease_epoch, reason, actor,
                     substantive=False) -> Outcome:
        """Record a failed implementation attempt. `substantive=True` marks a
        work-product failure (the attempt produced nothing usable, or
        violated scope) — the only attempt failure class eligible for
        bounded profile escalation. Infrastructure losses (crash, lease
        expiry) never record substantive; neither do provider or quota
        problems, which refuse the claim before an attempt exists."""
        def build(state: model.State):
            t = self._fence(state, tid, worker, lease_epoch)
            payload = {"worker": worker, "lease_epoch": int(lease_epoch),
                       "reason": reason, "substantive": bool(substantive)}
            if substantive:
                esc = self._escalation(t, "substantive-attempt-failure", reason)
                if esc:
                    payload["escalation"] = esc
            result = {"ticket": str(tid), "status": "proposed",
                      "lease_epoch": t.lease_epoch + 1}
            if "escalation" in payload:
                result["profile_escalated"] = payload["escalation"]
            return payload, result
        return self._transact(op_id, "attempt.fail", str(tid), actor, build)

    def attempts_clear(self, op_id, tid, *, actor) -> Outcome:
        """Maintainer re-arm (#158): restart the consecutive attempt-failure
        chain so dispatch may retry the UNCHANGED contract. The chain is a
        journal-derived fact, so the re-arm is one too: a durable
        attempt.chain_clear event, visible to every later replay."""
        def build(state: model.State):
            t = state.get(tid)
            if t is None:
                raise Rejection(f"no ticket {tid}")
            return {}, {"ticket": str(tid), "cleared": True}
        return self._transact(op_id, "attempt.chain_clear", str(tid), actor,
                              build)

    # -- dynamic write-scope reservations (SPEC 6, issue #138) -------------
    def scope_request(self, op_id, tid, *, worker, lease_epoch, add=None,
                      drop=None, actor) -> Outcome:
        """Grow or shrink the write reservations of the ACTIVE assignment
        without touching the engineering contract. The declared file scope is
        a planning estimate; ownership is a lease-bound reservation. Grants
        are deterministic: a valid unfenced lease, protected paths never
        granted (amendment instead), and no overlap with the effective scope
        of any open ticket - a conflict names the blocking ticket, never
        preempts it, and consumes no repair attempt. The session, worktree,
        lease, contract and contract digest are untouched by a grant. Drops
        only release dynamically granted paths; contract files are amended,
        never dropped."""
        def build(state: model.State):
            t = self._fence(state, tid, worker, lease_epoch)
            if t.quarantined:
                raise Rejection(f"ticket {tid} is quarantined; write ownership "
                                "cannot change until a maintainer resolves it")
            def norm(ps):
                out = []
                for p in (ps or []):
                    p = str(p).strip().rstrip("/")
                    while p.startswith("./"):
                        p = p[2:]
                    if p:
                        out.append(p)
                return out
            adds, drops = norm(add), norm(drop)
            if not adds and not drops:
                raise Rejection("scope request must add or drop at least one path")
            for p in adds:
                if p == ".." or p.startswith("../") or p.startswith("/"):
                    raise Rejection(f"path {p!r} escapes the repository")
                if self.policy.is_protected(p):
                    raise Rejection(f"path {p!r} is a protected write path; "
                                    "requires an explicit maintainer amendment")
            held = model.effective_scope(t)
            for p in adds:
                if any(planning.patterns_overlap(p, h) for h in held):
                    raise Rejection(f"path {p!r} is already within ticket "
                                    f"{tid}'s write scope")
            for p in drops:
                if p not in [str(x) for x in t.res_paths]:
                    raise Rejection(f"cannot drop {p!r}: not a dynamic "
                                    "reservation (contract files are amended, "
                                    "never dropped)")
            # #259: a dynamic reservation conflicts only with ACTIVE
            # holdings. A proposed peer that merely declares the path in
            # its contract holds nothing yet - claim-time arbitration
            # decides that race - so refusing the grant here would
            # reproduce the declared-not-held deadlock on the request path.
            hit = planning.reservation_conflict(state, adds, exclude=tid,
                                                active_only=True)
            if hit:
                oid, pairs = hit
                detail = ", ".join(f"{r!r} ~ {h!r}" for r, h in pairs[:4])
                raise Rejection(f"scope conflict: {detail} held by ticket "
                                f"{oid}{planning.holder_note(state, oid)}; "
                                "that assignment keeps ownership. "
                                "Continue work outside the conflict or ask "
                                "the maintainer to resequence")
            cur = [str(x) for x in t.res_paths]
            after = [x for x in cur if x not in drops]
            after += [p for p in adds if p not in cur and p not in drops]
            final = [str(x) for x in t.contract.get("files", [])]
            final += [x for x in after if x not in final]
            payload = {"worker": worker, "lease_epoch": int(lease_epoch),
                       "add": adds, "drop": drops}
            return payload, {"ticket": str(tid), "granted": adds,
                             "dropped": drops, "write_scope": final}
        return self._transact(op_id, "ticket.scope_grant", str(tid), actor, build)

    # -- worker lifecycle: heartbeat / checkpoint -------------------------
    def heartbeat(self, op_id, tid, *, worker, lease_epoch, actor) -> Outcome:
        """Extend the lease deadline for the current epoch. A stale worker
        (old epoch) cannot extend a lease it no longer holds."""
        def build(state: model.State):
            t = self._fence(state, tid, worker, lease_epoch)
            deadline = _fmt(_parse(now_utc()) + timedelta(seconds=self.lease_ttl))
            return ({"worker": worker, "lease_epoch": int(lease_epoch), "deadline": deadline},
                    {"ticket": str(tid), "lease_deadline": deadline})
        return self._transact(op_id, "ticket.heartbeat", str(tid), actor, build)

    def escalate(self, op_id, tid, *, worker, lease_epoch, reason, actor) -> Outcome:
        """#283: a lease holder reports suspected infrastructure failure
        (for example a dead runner) WITHOUT failing its attempt. Opens a
        visible infrastructure decision (notified to the configured hook
        by the runner's decision sync, resolved by a maintainer via
        `codic decide <id>`); the lease, assignment, and any durable
        window wait are untouched. Only the current lease holder may
        escalate its ticket."""
        did = f"worker-escalation:{tid}"
        def build(state: model.State):
            self._fence(state, tid, worker, lease_epoch)
            rec = state.decisions.get(did)
            if rec is not None and rec.get("status") == "open":
                raise Rejection(
                    f"decision {did} is already open (escalation in "
                    "progress); the lease and any window wait stay intact "
                    "while Operations responds")
            gen = int(rec.get("generation", 0)) + 1 if rec is not None else 1
            payload = {
                "id": did, "kind": "infrastructure", "severity": "high",
                "subject": f"worker {worker} escalates ticket {tid}",
                "reason": str(reason or "suspected infrastructure failure"),
                "tickets": [str(tid)], "resources": [], "evidence": {},
                "actions": [{"label": "check runner liveness",
                             "command": "codic runner status"},
                            {"label": "restart the runner if it is down; "
                                      "the worker keeps its lease and "
                                      "window wait by heartbeating",
                             "command": "codic run"}],
                "blocker": False, "generation": gen}
            return payload, {"decision": did, "escalated": True}
        return self._transact(op_id, "decision.open", None, actor, build)

    def lease_reclaim(self, op_id, tid, *, worker, lease_epoch, session,
                      actor) -> Outcome:
        """#227: re-attach the CURRENT attempt's lease onto a zombie lease -
        status implementing, lease None, unfenced. quarantine fences the
        lease and resume lifts only the fence, so a resumed ticket could sit
        implementing with lease=None forever: _fence refused every
        heartbeat/submit/fail of the still-live pane, the liveness sweep
        could not expire the lease under a live session, and committed work
        orphaned silently. The guards pin the reclaim to the attempt the
        journal still points at (same epoch, same pane session); a stale or
        fenced ticket can never re-attach."""
        def build(state: model.State):
            t = state.get(str(tid))
            if t is None:
                raise Rejection(f"unknown ticket {tid!r}")
            if t.status != "implementing":
                raise Rejection(f"{tid} is {t.status}; only an active "
                                "implementation can reclaim its lease")
            if t.held or t.quarantined:
                raise Rejection(f"{tid} is fenced; resume it first")
            if t.leased_to is not None:
                raise Rejection(f"{tid} is already leased to {t.leased_to}")
            if t.lease_epoch != int(lease_epoch):
                raise Rejection(f"lease epoch {lease_epoch} superseded "
                                f"(current {t.lease_epoch})")
            if not t.session or t.session != str(session):
                raise Rejection(f"session {session!r} does not own the "
                                "current attempt")
            deadline = _fmt(_parse(now_utc()) + timedelta(seconds=self.lease_ttl))
            return ({"worker": str(worker), "lease_epoch": int(lease_epoch),
                     "session": str(session), "deadline": deadline,
                     "by": str((actor or {}).get("id") or "")},
                    {"ticket": str(tid), "lease_deadline": deadline})
        return self._transact(op_id, "ticket.lease_reclaim", str(tid), actor,
                              build)

    def checkpoint(self, op_id, tid, *, worker, lease_epoch, note, actor) -> Outcome:
        """Record durable progress so a rotated worker resumes rather than
        restarts. Does not change the lease epoch or accept the attempt."""
        def build(state: model.State):
            self._fence(state, tid, worker, lease_epoch)
            return ({"worker": worker, "lease_epoch": int(lease_epoch), "note": note},
                    {"ticket": str(tid), "checkpointed": True})
        return self._transact(op_id, "ticket.checkpoint", str(tid), actor, build)

    # -- quarantine: uncertain external ownership -------------------------
    def quarantine(self, op_id, tid, *, reason, actor) -> Outcome:
        """Flag a ticket whose external ownership is uncertain (a stale or
        orphan worker, or an unverified external action). The ticket is held
        and fenced so it cannot be claimed or submitted until a maintainer
        resolves it with `resume`. Never silently relaunched."""
        def build(state: model.State):
            t = self._need(state, tid)
            if t.quarantined:
                raise Rejection(f"ticket {tid} is already quarantined")
            if t.status in ("done", "cancelled"):
                raise Rejection(f"ticket {tid} is {t.status}; nothing to quarantine")
            return ({"reason": reason},
                    {"ticket": str(tid), "quarantined": True, "held": True})
        return self._transact(op_id, "ticket.quarantine", str(tid), actor, build)

    # -- pool slots for review/approval (non-claim workers) ---------------
    def worker_start(self, op_id, session, *, role, ticket, kind, model=None,
                     resources=None, actor) -> Outcome:
        """Reserve a fungible worker slot for a reviewer/approver (a worker not
        created by a ticket claim). Capacity is checked atomically against the
        fresh replayed ledger, so a launch cannot exceed a limit or double-hold
        an exclusive resource."""
        def build(state: model.State):
            # #217: admission is re-read HERE, inside the transaction, not
            # only at claim or tick start. A pause committed before this
            # call blocks it the same tick: the fleet race was pause
            # (seq 2319) -> verdict (2320) -> approver start (2321), where
            # the dispatch phase had read nothing since before the pause.
            # Pause means "no new reservations, current holders finish"
            # (fleet.pause); every pane launch is a reservation.
            if state.admission != "running":
                raise Rejection(f"admission is {state.admission}; "
                                "no new worker reservations")
            if session in state.reservations:
                raise Rejection(f"session {session!r} already holds a slot")
            t = state.tickets.get(str(ticket))
            res = list(resources or [])
            if res:
                res = self.capacity.resource_closure(res)
                ok, why = res_mod.admit(self.capacity, state.resource_ledger, res)
                if not ok:
                    raise Rejection(f"resource: {why}")
            # Execution-profile eligibility, slot concurrency and provider
            # attribution are Fleet policy (slot_admission). A Core-only
            # controller reserves the slot with no capacity admission.
            provider = None
            if self.slot_admission is not None:
                provider = self.slot_admission(state, t, role, model, res)
            payload = {"session": session, "role": role, "kind": kind,
                       "ticket": str(ticket), "model": model, "provider": provider,
                       "resources": res,
                       "resource_restore": {r: self.capacity.resource_needs_restore(r)
                                            for r in res}}
            return payload, {"session": session, "role": role, "kind": kind,
                             "model": model, "provider": provider}
        return self._transact(op_id, "worker.start", str(ticket), actor, build)

    def worker_end(self, op_id, session, *, actor) -> Outcome:
        """Release a worker slot (completion, failure, cancellation, or a dead
        session observed by reconciliation). Idempotent: releasing an unknown
        session is a no-op result, never an error."""
        def build(state: model.State):
            held = session in state.reservations
            return {"session": session}, {"session": session, "released": held}
        return self._transact(op_id, "worker.end", None, actor, build)

    # -- external resource lifecycle (SPEC 8) -----------------------------
    def budget_spend(self, op_id, key, *, usd=0.0, tokens=0, actor,
                     report_usd=None, report_tokens=None, note="") -> Outcome:
        """Record actual metered usage against a cap window instance:
        cumulative from the cost reader (via report_* deltas) or a
        maintainer-recorded amount. Crossing the instance's snapshot limits
        marks it exhausted; the runner enforces the cap's on_exhaustion."""
        def build(state: model.State):
            e = state.budgets.get(str(key))
            if e is None:
                raise Rejection(f"no budget cap instance {key!r}")
            if float(usd or 0) < 0 or int(tokens or 0) < 0:
                raise Rejection("budget spend must be >= 0")
            payload = {"key": str(key), "usd": float(usd or 0),
                       "tokens": int(tokens or 0), "note": str(note or "")}
            if report_usd is not None:
                payload["report_usd"] = float(report_usd)
            if report_tokens is not None:
                payload["report_tokens"] = int(report_tokens)
            after = budgets.spend(dict((k, dict(v)) for k, v in state.budgets.items()),
                                  str(key), payload["usd"], payload["tokens"],
                                  report_usd, report_tokens)
            result = {"key": str(key), "spent_usd": after["spent_usd"],
                      "spent_tokens": after["spent_tokens"],
                      "exhausted": bool(after["exhausted"])}
            return payload, result
        return self._transact(op_id, "budget.spend", str(key), actor, build)

    def resource_acquire(self, op_id, resource, *, session, deadline, actor) -> Outcome:
        """Begin bringing a reserved resource up for its holder: run pre-exec
        hooks via a detached supervisor. Only a held, free resource acquires."""
        def build(state: model.State):
            e = res_mod.entry(state.resource_ledger, resource)
            if not e["holders"]:
                raise Rejection(f"resource {resource!r} has no holder to acquire for")
            if e["phase"] != res_mod.FREE:
                raise Rejection(f"resource {resource!r} is {e['phase']}, not free")
            return ({"resource": resource, "session": session, "deadline": deadline},
                    {"resource": resource, "phase": "acquiring", "sup": session})
        return self._transact(op_id, "resource.acquire", None, actor, build)

    def resource_ready(self, op_id, resource, *, actor) -> Outcome:
        """Pre-exec hooks verified; the holder may execute on the resource."""
        def build(state: model.State):
            e = res_mod.entry(state.resource_ledger, resource)
            if e["phase"] != res_mod.ACQUIRING:
                raise Rejection(f"resource {resource!r} is {e['phase']}, not acquiring")
            return {"resource": resource}, {"resource": resource, "phase": "ready"}
        return self._transact(op_id, "resource.ready", None, actor, build)

    def resource_busy(self, op_id, resource, *, reason, actor) -> Outcome:
        """#210 addendum: a hook exited 6 - a payload window holds the
        device right now (the ticket's own drain/workload/restore
        sequence owns it; the operator's host-side lock makes the hooks
        refuse). Single window ownership: the harness backs off and
        retries instead of failing or quarantining. An acquisition
        returns to free so the acquire pass re-runs once the lock drops;
        a restore keeps draining with the supervisor cleared so the
        release pass relaunches. A dead payload releases the lock with
        the process, and the recovery deadline still bounds the wait."""
        def build(state: model.State):
            e = res_mod.entry(state.resource_ledger, resource)
            if e["phase"] not in (res_mod.ACQUIRING, res_mod.DRAINING):
                raise Rejection(
                    f"resource {resource!r} is {e['phase']}, not acquiring/draining")
            return ({"resource": resource, "reason": str(reason or "")},
                    {"resource": resource, "phase": e["phase"]})
        return self._transact(op_id, "resource.busy", None, actor, build)

    def resource_release(self, op_id, resource, *, session, deadline=None, sup=None,
                         drain=False, actor) -> Outcome:
        """A holder finishes. If it is the last and the resource needs
        restoration, enter draining (capacity stays held, fenced) and run the
        restore/health supervisor; otherwise free it now. ``drain`` is the
        caller-side verdict for a fence abort (#225): restoration is required
        while no supervisor exists yet, so enter draining unverified and let
        the restore/health pass bring the lane down before freeing."""
        def build(state: model.State):
            e = res_mod.entry(state.resource_ledger, resource)
            if session not in e["holders"]:
                raise Rejection(f"session {session!r} does not hold {resource!r}")
            return ({"resource": resource, "session": session,
                     "deadline": deadline or "", "sup": sup or "",
                     "drain": bool(drain)},
                    {"resource": resource})
        return self._transact(op_id, "resource.release", None, actor, build)

    def resource_restore(self, op_id, resource, *, session, deadline, actor) -> Outcome:
        """Attach a restore/health supervisor to a draining resource so the
        reconciler can verify safe restoration before freeing it."""
        def build(state: model.State):
            e = res_mod.entry(state.resource_ledger, resource)
            if e["phase"] != res_mod.DRAINING:
                raise Rejection(f"resource {resource!r} is {e['phase']}, not draining")
            return ({"resource": resource, "session": session, "deadline": deadline},
                    {"resource": resource, "phase": "draining", "sup": session})
        return self._transact(op_id, "resource.restore", None, actor, build)

    def window_complete(self, op_id, tid, *, worker, lease_epoch, commit,
                        evidence, actor) -> Outcome:
        """A validation window finished and its independent supervisor verified
        restoration. Release the device, lift the automatic drains, and submit
        the captured workload evidence for normal review."""
        def build(state: model.State):
            t = self._fence(state, tid, worker, lease_epoch)
            if str(t.contract.get("kind", "")) != "validation":
                raise Rejection(f"ticket {tid} is not a validation window")
            digest = evstore.store(self.f.evidence_dir, evidence)
            drains = [d for r in t.resources
                      for d in self.capacity.resource_drains(r) if d not in t.resources]
            payload = {"worker": worker, "lease_epoch": int(lease_epoch),
                       "commit": commit, "evidence": digest, "drains": drains}
            return payload, {"ticket": str(tid), "status": "review_ready",
                             "commit": commit, "evidence_digest": digest,
                             "drains_resumed": drains}
        return self._transact(op_id, "ticket.window_complete", str(tid), actor, build)

    def window_fail(self, op_id, tid, *, worker, lease_epoch, reason, restored,
                    actor, phase="", evidence="", commit="") -> Outcome:
        """A validation window failed. A window runs EXACTLY ONCE per attempt:
        a failure is a RESULT to be judged, not a loss to be retried. The
        captured output goes to review like any other submission - an
        independent reviewer decides whether the observed outcome satisfies
        the acceptance (it may: expected-failure probes exist), what must
        change, and whether to re-queue. Blind re-runs are what burned
        exclusive devices in loops before. If restoration was verified the
        drains are lifted; otherwise the resource stays fenced for
        quarantine. `phase` (#178) names the failing stage - pre_exec |
        workload | restore | supervisor."""
        def build(state: model.State):
            t = self._fence(state, tid, worker, lease_epoch)
            if str(t.contract.get("kind", "")) != "validation":
                raise Rejection(f"ticket {tid} is not a validation window")
            digest = evstore.store(self.f.evidence_dir, evidence) if evidence \
                else ""
            drains = [d for r in t.resources
                      for d in self.capacity.resource_drains(r) if d not in t.resources]
            payload = {"worker": worker, "lease_epoch": int(lease_epoch),
                       "reason": reason, "restored": bool(restored), "drains": drains,
                       "phase": str(phase or ""), "evidence": digest,
                       "commit": str(commit or "")}
            return payload, {"ticket": str(tid), "status": "review_ready",
                             "lease_epoch": t.lease_epoch + 1,
                             "drains_resumed": drains if restored else []}
        return self._transact(op_id, "ticket.window_fail", str(tid), actor, build)

    def acceptance_evidence(self, op_id, tid, *, worker, lease_epoch, commit,
                            evidence, ok, actor, restored=None,
                            drains=None) -> Outcome:
        """Record the controller-run acceptance commands before any agent
        judgment. The gate cannot be accepted unless this result is `ok`.
        `restored` releases the acceptance window's reservation/resources after
        detached execution; ordinary manual evidence calls leave them alone."""
        def build(state: model.State):
            t = self._fence(state, tid, worker, lease_epoch)
            if str(t.contract.get("kind", "")) != "acceptance":
                raise Rejection(f"ticket {tid} is not an acceptance gate")
            digest = evstore.store(self.f.evidence_dir, str(evidence or ""))
            payload = {"worker": worker, "lease_epoch": int(lease_epoch),
                       "commit": str(commit or ""), "evidence": digest,
                       "ok": bool(ok)}
            if restored is not None:
                payload["restored"] = bool(restored)
            if drains is not None:
                payload["drains"] = [str(d) for d in drains]
            return payload, {"ticket": str(tid), "commands_ok": bool(ok),
                             "commit": str(commit or ""), "evidence_digest": digest}
        return self._transact(op_id, "ticket.acceptance_evidence", str(tid), actor, build)

    def acceptance_decide(self, op_id, tid, *, worker, lease_epoch, decision,
                          reason, evidence, commit, actor) -> Outcome:
        """Close an acceptance gate on independent judgment plus evidence.

        The gate is NOT a normal merge: the product under assessment is already
        the integrated branch at `commit`. An accept marks the objective gate
        done only if the objective scope is unchanged; a stale acceptance is
        cancelled instead of quietly approving a different product. A reject
        cancels the gate so the same scope is not re-assessed in a loop.
        """
        if decision not in ("accept", "reject"):
            raise Rejection("acceptance decision must be accept or reject")
        def build(state: model.State):
            t = self._fence(state, tid, worker, lease_epoch)
            if str(t.contract.get("kind", "")) != "acceptance":
                raise Rejection(f"ticket {tid} is not an acceptance gate")
            gate_for = str(t.contract.get("gate_for") or "")
            declared = obj_mod.load(self.f.objectives_path)
            objs = obj_mod.discover(state, declared)
            by_id = {o.id: o for o in objs}
            obj = by_id.get(gate_for)
            if obj is None:
                raise Rejection(f"acceptance gate {tid} names unknown objective {gate_for!r}")
            cur = obj_mod.scope_digest(state, obj, by_id)
            stale = cur != t.contract.get("scope_digest")
            final = decision
            why = str(reason or "")
            if stale:
                final = "reject"
                why = ("objective scope changed during assessment; prior evidence "
                       "is stale and the gate is cancelled")
            elif final == "accept" and not t.gate_ok:
                final = "reject"
                why = "deterministic acceptance commands did not pass"
            elif final == "accept" and t.acceptance_epoch != t.lease_epoch:
                final = "reject"
                why = ("acceptance evidence belongs to a different lease; "
                       "re-run the commands for this attempt")
            if final == "accept" and obj.kind == "project":
                sp = Path(str(t.contract.get("spec") or self.f.spec_path))
                if not sp.is_absolute():
                    sp = self.f.repo / sp
                if not sp.is_file():
                    final = "reject"
                    why = ("project specification is missing; cannot assess SPEC "
                           "fulfilment")
            if final == "accept" and not t.commit:
                final = "reject"
                why = "acceptance evidence is not bound to an integrated commit"
            if (final == "accept" and t.commit
                    and str(commit or "") != t.commit):
                final = "reject"
                why = "acceptance decision is bound to a different commit"
            if final == "accept" and not str(evidence or "").strip():
                raise Rejection("acceptance accept needs evidence")
            if final == "accept" and not str(commit or "").strip():
                raise Rejection("acceptance accept needs the assessed commit")
            digest = evstore.store(self.f.evidence_dir, str(evidence or why))
            payload = {"worker": worker, "lease_epoch": int(lease_epoch),
                       "decision": final, "reason": why, "evidence": digest,
                       "commit": str(commit or ""), "stale": stale,
                       "scope_digest": cur}
            return payload, {"ticket": str(tid), "decision": final,
                             "stale": stale, "evidence_digest": digest}
        return self._transact(op_id, "ticket.acceptance", str(tid), actor, build)

    def resource_recover(self, op_id, resource, *, session, deadline, actor) -> Outcome:
        """Attempt restoration for an acquiring/draining/quarantined resource
        whose supervisor was lost. The reconciler frees it only on a verified
        result; a failed recovery re-quarantines."""
        def build(state: model.State):
            e = res_mod.entry(state.resource_ledger, resource)
            if e["phase"] not in (res_mod.ACQUIRING, res_mod.DRAINING,
                                  res_mod.QUARANTINED):
                raise Rejection(f"resource {resource!r} is {e['phase']}, not recoverable")
            return ({"resource": resource, "session": session, "deadline": deadline},
                    {"resource": resource, "phase": "draining", "session": session})
        return self._transact(op_id, "resource.recover", resource, actor, build)

    def resource_verify(self, op_id, resource, *, session, deadline, actor) -> Outcome:
        """Start an independent restore+health verification for a quarantined
        resource. The reconciler frees it only on a successful hook result."""
        def build(state: model.State):
            e = res_mod.entry(state.resource_ledger, resource)
            if e["phase"] != res_mod.QUARANTINED:
                raise Rejection(f"resource {resource!r} is {e['phase']}, not quarantined")
            return ({"resource": resource, "session": session, "deadline": deadline},
                    {"resource": resource, "phase": "draining", "session": session})
        return self._transact(op_id, "resource.verify", resource, actor, build)

    # -- execution-scoped resource windows (#267/#268) --------------------

    def window_open(self, op_id, tid, *, resource, worker, lease_epoch,
                    actor) -> Outcome:
        """Acquire a resource for one bounded workload inside an active
        assignment (#267/#268). The lease fence authenticates the caller:
        only the worker holding the ticket's CURRENT lease generation can
        open a window for it, so a stale or fenced attempt cannot acquire.
        Admission is the ordinary ledger check - drained, fenced, or full
        resources refuse with the holder named; no maintainer step is
        involved. The reservation is the same durable holder machinery the
        claim-time model uses, so hooks, capacity, and reconciliation all
        apply unchanged. #276: the lane's declared `drains` are suspended
        in the same event (excluding the window's own closure and any
        drain that already exists, so a pre-existing manual drain is never
        claimed by the window) - claim-time windows do the same, and
        model selection/admission then refuses new dependency-dependent
        work while the window owns the lane. #277: acquisition is FIFO by
        durable queue place (only the head may open while a queue exists),
        and after a close the lane observes a bounded provider-recovery
        gap while assessment work displaced by the last window is pending,
        so back-to-back windows cannot starve it; dependent holders
        already running keep the gap alive by reserving the resource."""
        def build(state: model.State):
            t = self._fence(state, tid, worker, lease_epoch)
            if not t.session:
                raise Rejection(f"ticket {tid} has no worker session")
            lane_e = res_mod.entry(state.resource_ledger, resource)
            # #289: a window record with no live holder is orphaned
            # (holder removed by release/fail/free paths). The SAME
            # ticket+session+lease may resume it below (the reducer
            # re-reserves and overwrites the record); a record whose
            # holder is live is a genuine duplicate. A DIFFERENT
            # ticket must never acquire underneath an orphan record:
            # refuse until resource.free retires it or the owner
            # closes/resumes it, with the orphan named.
            mine = [(s2, w2) for s2, w2 in lane_e["windows"].items()
                    if w2.get("ticket") == str(tid)]
            if any(s2 in lane_e["holders"] for s2, _w2 in mine):
                raise Rejection(f"ticket {tid} already holds a window on "
                                f"{resource}; close it before opening another")
            orphans = [f"{w2.get('ticket')}@{s2}"
                       for s2, w2 in lane_e["windows"].items()
                       if str(w2.get("ticket")) != str(tid)
                       and s2 not in lane_e["holders"]]
            if orphans:
                raise Rejection(
                    f"window on {resource} refused: orphan window "
                    f"record(s) {orphans} await reconciliation "
                    f"(verified restoration or window close); retry "
                    f"after the lane is reconciled (#289)")
            # #277 queue gate: while waiters are queued only the head may
            # open - poll timing never decides priority.
            queue = list(lane_e.get("window_queue") or [])
            if queue:
                head = queue[0]
                if not (str(head.get("ticket")) == str(tid)
                        and head.get("session") == t.session
                        and int(head.get("epoch", -1)) == int(lease_epoch)):
                    pos = next((i + 1 for i, x in enumerate(queue)
                                if str(x.get("ticket")) == str(tid)
                                and x.get("session") == t.session),
                               len(queue) + 1)
                    raise Rejection(
                        f"window on {resource} refused: queued #{pos} "
                        f"behind ticket {head.get('ticket')} (durable FIFO, "
                        f"#277); enqueue with 'codic window open --wait' "
                        f"to take a place")
            closure = self.capacity.resource_closure([resource])
            ok, why = res_mod.admit(self.capacity, state.resource_ledger,
                                    closure)
            if not ok:
                raise Rejection(f"window on {resource} refused: {why}")
            drains: list[str] = []
            for r in closure:
                for d in self.capacity.resource_drains(r):
                    if d not in drains and d not in closure \
                            and not (state.resource_ledger.get(d) or {}).get(
                                "drained"):
                        drains.append(d)
            # #277 fairness gate: assessment work that was already waiting
            # while the previous window held this lane drained gets a
            # bounded recovery gap before the next window. The gap is
            # measured from the last close; tickets with an alternative
            # route, tickets needing the lane itself, and held/quarantined
            # tickets never count (lane_displaced). At the cap the lane
            # proceeds: device work cannot starve either.
            fair = self.capacity.resource_window_fairness_secs(resource)
            if fair > 0 and drains and lane_e.get("window_closed_at"):
                try:
                    closed_at = _parse(str(lane_e["window_closed_at"]))
                except (ValueError, TypeError):
                    closed_at = None
                if closed_at is not None:
                    aged = []
                    for bt in res_mod.lane_displaced(
                            state, self.capacity, resource, drains,
                            exclude_ticket=tid):
                        # #277: pipeline-entry time (survives stage hops);
                        # acceptance gates never enter it, their updated_at
                        # is the fallback.
                        ready_raw = str(getattr(bt, "assess_since", "")
                                        or bt.updated_at or "")
                        try:
                            ready_at = _parse(ready_raw)
                        except (ValueError, TypeError):
                            continue
                        if ready_at <= closed_at:
                            aged.append(bt)
                    if aged:
                        resume_at = closed_at + timedelta(seconds=fair)
                        if _parse(now_utc()) < resume_at:
                            oldest = min(
                                aged,
                                key=lambda x: str(getattr(x, "assess_since", "")
                                                  or x.updated_at or ""))
                            since = str(getattr(oldest, "assess_since", "")
                                        or oldest.updated_at or "")
                            raise Rejection(
                                f"window on {resource} refused: fairness "
                                f"recovery - ticket {oldest.id} has waited "
                                f"since {since} for drained "
                                f"provider(s) {drains}; provider gap until "
                                f"{_fmt(resume_at)} (#277)")
            payload = {"ticket": str(tid), "resource": resource,
                       "session": t.session, "lease_epoch": int(lease_epoch),
                       "closure": closure}
            # #276: omit when empty so a journal written by a fleet that
            # uses no lane drains stays replay-compatible with RC5.
            if drains:
                payload["drains"] = drains
            result = {"ticket": str(tid), "resource": resource,
                      "closure": closure}
            if drains:
                result["drains"] = drains
            return payload, result
        return self._transact(op_id, "window.open", str(tid), actor, build)

    def window_close(self, op_id, tid, *, resource, actor,
                     lease_epoch=None, worker=None) -> Outcome:
        """Release a window held by this ticket. With `lease_epoch` the call
        is an agent call: only the live lease generation may close its own
        window, so a fenced attempt cannot act on the lane. Without it the
        call is reconciliation: the reconciler force-closes windows whose
        owning session is gone or whose lease was superseded. Restoration
        follows the ordinary release path: a resource that needs restoration
        enters draining and frees only after verified restore + health."""
        def build(state: model.State):
            e = res_mod.entry(state.resource_ledger, resource)
            mine = [(s, w) for s, w in e["windows"].items()
                    if w.get("ticket") == str(tid)]
            if not mine:
                raise Rejection(f"ticket {tid} has no open window on "
                                f"{resource}")
            if lease_epoch is not None:
                t = self._need(state, tid)
                if (t.status != "implementing"
                        or t.lease_epoch != int(lease_epoch)):
                    raise Rejection(
                        f"stale lease: presented epoch {lease_epoch}, current "
                        f"is {t.lease_epoch}; a superseded attempt cannot "
                        "close a window")
                if worker is not None and t.leased_to != worker:
                    raise Rejection(
                        f"ticket {tid} is leased to {t.leased_to!r}, not "
                        f"{worker!r}; only the lease holder may close its "
                        "window")
                mine = [(s, w) for s, w in mine
                        if w["epoch"] == int(lease_epoch)]
                if not mine:
                    raise Rejection(
                        f"ticket {tid} has no window on {resource} for lease "
                        f"epoch {lease_epoch}")
            session, w = mine[0]
            restore = self.capacity.resource_needs_restore(resource)
            return ({"ticket": str(tid), "resource": resource,
                     "session": session, "restore": bool(restore),
                     "closure": list(w.get("closure", [resource]))},
                    {"ticket": str(tid), "resource": resource,
                     "restoring": bool(restore)})
        return self._transact(op_id, "window.close", str(tid), actor, build)

    def window_enqueue(self, op_id, tid, *, resource, worker, lease_epoch,
                       actor) -> Outcome:
        """#277: take a durable FIFO place in the lane's window queue. The
        lease fence binds the place to this attempt: only the current
        holder may queue, and the place dies with the lease (reducer purge
        on release, reconciler sweep on abandonment). Acquisition order is
        journal order, never poll timing."""
        def build(state: model.State):
            t = self._fence(state, tid, worker, lease_epoch)
            if not t.session:
                raise Rejection(f"ticket {tid} has no worker session")
            e = res_mod.entry(state.resource_ledger, resource)
            if any(w.get("ticket") == str(tid)
                   for w in e["windows"].values()):
                raise Rejection(f"ticket {tid} already holds a window on "
                                f"{resource}")
            q = list(e.get("window_queue") or [])
            for i, x in enumerate(q):
                if x.get("ticket") == str(tid) \
                        and x.get("session") == t.session:
                    raise Rejection(
                        f"ticket {tid} is already queued #{i + 1} for "
                        f"window on {resource}")
            return ({"ticket": str(tid), "resource": resource,
                     "session": t.session,
                     "lease_epoch": int(lease_epoch)},
                    {"ticket": str(tid), "resource": resource,
                     "position": len(q) + 1})
        return self._transact(op_id, "window.enqueue", str(tid), actor, build)

    def window_dequeue(self, op_id, tid, *, resource, actor,
                       lease_epoch=None, worker=None, reason="") -> Outcome:
        """#277: surrender a queue place. With `lease_epoch` the call is the
        lease holder cancelling its own wait (fenced like window_close);
        without it the call is reconciliation dropping an abandoned place
        (lease superseded, session changed, ticket no longer implementing)."""
        def build(state: model.State):
            e = res_mod.entry(state.resource_ledger, resource)
            q = list(e.get("window_queue") or [])
            mine = [x for x in q if x.get("ticket") == str(tid)]
            if not mine:
                raise Rejection(f"ticket {tid} has no queued window wait on "
                                f"{resource}")
            if lease_epoch is not None:
                t = self._fence(state, tid, worker, lease_epoch)
                mine = [x for x in mine if x.get("session") == t.session
                        and int(x.get("epoch", -1)) == int(lease_epoch)]
                if not mine:
                    raise Rejection(
                        f"ticket {tid} has no queued window wait on "
                        f"{resource} for lease epoch {lease_epoch}")
            x = mine[0]
            return ({"ticket": str(tid), "resource": resource,
                     "session": x["session"],
                     "lease_epoch": int(x.get("epoch", 0)),
                     "reason": str(reason or "")},
                    {"ticket": str(tid), "resource": resource,
                     "session": x["session"]})
        return self._transact(op_id, "window.dequeue", str(tid), actor, build)

    def resource_resume(self, op_id, resource, *, actor) -> Outcome:
        """Lift an admission suspension. A quarantined resource cannot be
        resumed directly: it must pass verified restoration first."""
        def build(state: model.State):
            e = res_mod.entry(state.resource_ledger, resource)
            if e["phase"] == res_mod.QUARANTINED:
                raise Rejection(
                    f"resource {resource!r} is quarantined; run "
                    f"`codic resource resume` with configured restore/health hooks "
                    f"to verify safe state first")
            return {"resource": resource}, {"resource": resource, "drained": False}
        return self._transact(op_id, "resource.resume", resource, actor, build)

    def resource_free(self, op_id, resource, *, actor, resume: bool = False) -> Outcome:
        """Release ONLY after restoration + health verification succeed."""
        def build(state: model.State):
            e = res_mod.entry(state.resource_ledger, resource)
            if e["phase"] != res_mod.DRAINING:
                raise Rejection(f"resource {resource!r} is {e['phase']}, not draining")
            return ({"resource": resource, "resume": bool(resume)},
                    {"resource": resource, "phase": "free"})
        return self._transact(op_id, "resource.free", resource, actor, build)

    def resource_quarantine(self, op_id, resource, *, reason, actor) -> Outcome:
        """Uncertain resource state (crash mid-hook, hook failure, recovery
        deadline exceeded): fence it and stop admitting until a maintainer."""
        def build(state: model.State):
            res_mod.entry(state.resource_ledger, resource)
            return ({"resource": resource, "reason": reason},
                    {"resource": resource, "phase": "quarantined", "reason": reason})
        return self._transact(op_id, "resource.quarantine", None, actor, build)

    def resource_drain(self, op_id, resource, *, actor) -> Outcome:
        """Suspend admission: no NEW reservations, current holders finish."""
        def build(state: model.State):
            res_mod.entry(state.resource_ledger, resource)
            return {"resource": resource}, {"resource": resource, "drained": True}
        return self._transact(op_id, "resource.drain", None, actor, build)

    # -- verification / integration ---------------------------------------
    def _check_self_certification(self, role, actor_identity,
                                  t: model.Ticket) -> None:
        """Core's authority floor: self-review / self-approval is ALWAYS
        refused, regardless of configuration. An agent may never review or
        approve its own implementation, and an approver may never approve its
        own review. Identity is the agent name, distinct from the model and
        the session. Model-family and pairing independence is execution
        policy and runs in Fleet (codic_fleet.exec_admission.stage_policy).
        """
        if actor_identity:
            if t.impl_worker and actor_identity == t.impl_worker:
                raise Rejection(f"{role} independence violated: refuses to review "
                                f"its own implementation (agent {actor_identity!r})")
            if (role == "approver" and t.review.get("reviewer")
                    and actor_identity == t.review["reviewer"]):
                raise Rejection(f"{role} independence violated: refuses to approve "
                                f"its own review (agent {actor_identity!r})")
            resolver = str((t.integration or {}).get("resolver") or "")
            if resolver and actor_identity == resolver:
                # Issue #142: the resolution is new engineering; whoever
                # produced it cannot certify it.
                raise Rejection(f"{role} independence violated: the integration "
                                f"resolver cannot {role} its own resolution "
                                f"(agent {actor_identity!r})")
    def _resolve_family(self, model_id, family) -> str:
        """The family a verdict/delta records: what the caller stated, else
        what Fleet's family map resolves (self.family_of), else nothing."""
        if family:
            return family
        if self.family_of is not None and model_id:
            return str(self.family_of(model_id) or "")
        return ""

    def verdict(self, op_id, tid, *, reviewer, decision, findings, review_of, actor,
                model_id=None, family=None) -> Outcome:
        def build(state: model.State):
            t = state.get(tid)
            if t is None:
                raise Rejection(f"no ticket {tid}")
            if t.status != "review_ready":
                raise Rejection(f"ticket {tid} is {t.status}, not review_ready")
            if review_of != t.commit:
                raise Rejection(f"verdict is bound to {review_of!r} but the submitted "
                                f"commit is {t.commit!r}; review the exact revision")
            if t.pinned_contract is None:
                raise Rejection(f"ticket {tid} has no pinned contract to bind")
            fam = self._resolve_family(model_id, family)
            self._check_self_certification("reviewer", reviewer, t)
            if self.stage_policy is not None:
                fam = self.stage_policy("reviewer", model_id, fam, t, "review") or fam
            payload = {"reviewer": reviewer, "decision": decision,
                       "findings": list(findings or []), "review_of": review_of,
                       "contract_digest": t.pinned_contract, "evidence_digest": t.evidence,
                       "model": model_id, "family": fam}
            status = "approval_ready" if decision == "accept" else "proposed"
            result = {"ticket": str(tid), "status": status}
            if decision != "accept":
                # A reviewer reject is by construction a substantive failure
                # of the work product; bounded profile escalation applies to
                # the NEXT attempt, never preempting anything active.
                # #223: do NOT clip each finding to a short prefix. Review
                # findings open with a gate-verification preamble, so a prefix
                # clip lands inside it and hides the real objection. Keep the
                # full findings (bounded downstream by _escalation's cap) and
                # reference the verdict event so the complete text is traceable.
                esc = self._escalation(
                    t, "review-reject",
                    "; ".join(str(x) for x in (findings or []))
                    or "reviewer rejected without findings")
                if esc:
                    esc["source_op"] = op_id
                    payload["escalation"] = esc
                    result["profile_escalated"] = esc
            return payload, result
        return self._transact(op_id, "verdict.record", str(tid), actor, build)

    def approve(self, op_id, tid, *, approver, decision, findings, review_of, actor,
                model_id=None, family=None) -> Outcome:
        """Final approval, independent of review. Binds the exact reviewed
        revision; refuses if the source, contract or evidence changed since the
        accepted review (a stale verdict cannot be approved)."""
        def build(state: model.State):
            t = state.get(tid)
            if t is None:
                raise Rejection(f"no ticket {tid}")
            if t.status != "approval_ready":
                raise Rejection(f"ticket {tid} is {t.status}, not approval_ready")
            if not t.review:
                raise Rejection(f"ticket {tid} has no accepted review to approve")
            # #243: a MECHANICAL integration delta carries the accepted
            # implementation verdict forward (the CLI computed equivalence
            # whitespace-insensitively inside the validated resolution). The
            # carried review binds to the implementation commit, not the
            # resolution tree, so the staleness checks below would deadlock
            # the carry-forward the maintainer ruling demands. The contract
            # check stays unconditional either way.
            if not self._mech_carried(t):
                if review_of != t.commit:
                    raise Rejection(f"approval bound to {review_of!r} but current commit is "
                                    f"{t.commit!r}")
                if t.review.get("commit") != t.commit:
                    raise Rejection(f"reviewed commit {t.review.get('commit')!r} no longer "
                                    f"current ({t.commit!r}); re-review required")
                if t.review.get("evidence") != t.evidence:
                    raise Rejection("evidence changed since review; verdict invalidated")
            elif review_of != t.review.get("commit"):
                raise Rejection(
                    f"approval must bind the carried review revision "
                    f"{t.review.get('commit')!r} (mechanical delta)")
            if t.review.get("contract") != t.pinned_contract:
                raise Rejection("contract changed since review; verdict invalidated")
            fam = self._resolve_family(model_id, family)
            self._check_self_certification("approver", approver, t)
            if self.stage_policy is not None:
                fam = self.stage_policy("approver", model_id, fam, t, "approve") or fam
            payload = {"approver": approver, "decision": decision,
                       "findings": list(findings or []), "review_of": review_of,
                       "contract_digest": t.pinned_contract, "evidence_digest": t.evidence,
                       "model": model_id, "family": fam}
            status = "merge_ready" if decision == "accept" else "proposed"
            result = {"ticket": str(tid), "status": status}
            if decision != "accept":
                # #223: keep the full findings (no prefix clip) and reference
                # the approval event; see the verdict path for rationale.
                esc = self._escalation(
                    t, "approval-reject",
                    "; ".join(str(x) for x in (findings or []))
                    or "approver rejected without findings")
                if esc:
                    esc["source_op"] = op_id
                    payload["escalation"] = esc
                    result["profile_escalated"] = esc
            return payload, result
        return self._transact(op_id, "ticket.approve", str(tid), actor, build)

    @staticmethod
    def _mech_carried(t) -> bool:
        """#243: the ticket holds a carried-forward accepted review over a
        MECHANICAL integration delta: the reducer recorded resolved +
        substantive False and the review still binds the implementation
        commit the delta was proven whitespace-equivalent to. Narrow by
        construction - any substantive delta or fresh review clears it."""
        integ = t.integration or {}
        return bool(integ.get("resolved")
                    and integ.get("substantive") is False
                    and t.review.get("commit")
                    == integ.get("impl_commit"))

    def merge_start(self, op_id, tid, *, actor) -> Outcome:
        """Move an approved ticket into merging after re-checking that the
        reviewed revision is still current. Merge intent is persisted by the
        runner before the external Git action."""
        def build(state: model.State):
            t = self._need(state, tid)
            if t.status != "merge_ready":
                raise Rejection(f"ticket {tid} is {t.status}, not merge_ready")
            # #243: a mechanical delta's carried review is the accepted
            # verdict on the implementation commit, so the reviewed-revision
            # and evidence checks are satisfied BY THE CARRY PROOF, not by
            # the resolution tree; the contract check stays unconditional.
            if not self._mech_carried(t):
                if t.review.get("commit") != t.commit:
                    raise Rejection(f"reviewed commit {t.review.get('commit')!r} no longer "
                                    f"current ({t.commit!r}); re-review before merge")
                if t.review.get("evidence") != t.evidence:
                    raise Rejection("evidence changed since approval; re-review before merge")
            if t.review.get("contract") != t.pinned_contract:
                raise Rejection("contract changed since approval; re-review before merge")
            return {}, {"ticket": str(tid), "status": "merging"}
        return self._transact(op_id, "ticket.merge_start", str(tid), actor, build)

    def merge_verified(self, op_id, tid, *, commit, merge_commit, base, evidence,
                       actor) -> Outcome:
        """Record durable gate verification for the exact integration
        transaction. Completion/recovery may only use this evidence, never Git
        ancestry alone."""
        def build(state: model.State):
            t = self._need(state, tid)
            if t.status != "merging":
                raise Rejection(f"ticket {tid} is {t.status}, not merging")
            if str(commit or "") != str(t.commit or ""):
                raise Rejection(f"integration evidence is for {commit!r}, "
                                f"not current commit {t.commit!r}")
            if not str(merge_commit or ""):
                raise Rejection("integration verification needs a merge commit")
            digest = evstore.store(self.f.evidence_dir, str(evidence or ""))
            payload = {"commit": str(commit), "merge_commit": str(merge_commit),
                       "base": str(base or ""), "evidence": digest}
            return payload, {"ticket": str(tid),
                             "merge_commit": str(merge_commit),
                             "evidence_digest": digest}
        return self._transact(op_id, "ticket.merge_verified", str(tid),
                              actor, build)

    def merge_complete(self, op_id, tid, *, merge_commit, actor) -> Outcome:
        """Only after the integration is VERIFIED against actual external state
        does the ticket become done and its dependents become satisfied."""
        def build(state: model.State):
            t = self._need(state, tid)
            if t.status != "merging":
                raise Rejection(f"ticket {tid} is {t.status}, not merging")
            want = str((t.merge_verification or {}).get("merge_commit") or "")
            if want and str(merge_commit) != want:
                # #242 review: a cached merge job from before a concurrent
                # publish must not record a done-merge that matches neither
                # the durable verification nor the target. Re-verify against
                # the current target instead.
                raise Rejection(
                    f"stale completion for {tid}: integration verified "
                    f"{want[:12]}, completion names {str(merge_commit)[:12]}; "
                    "re-verify against the current target")
            return ({"merge_commit": merge_commit},
                    {"ticket": str(tid), "status": "done", "merge_commit": merge_commit})
        return self._transact(op_id, "ticket.merge_complete", str(tid), actor, build)

    def merge_fail(self, op_id, tid, *, reason, evidence="", actor) -> Outcome:
        def build(state: model.State):
            t = self._need(state, tid)
            if t.status != "merging":
                raise Rejection(f"ticket {tid} is {t.status}, not merging")
            digest = evstore.store(self.f.evidence_dir, str(evidence)) if evidence else ""
            return ({"reason": reason, "evidence": digest},
                    {"ticket": str(tid), "status": "proposed",
                     "evidence_digest": digest})
        return self._transact(op_id, "ticket.merge_fail", str(tid), actor, build)

    # -- integration recovery (issue #142) ----------------------------------

    def integration_conflict(self, op_id, tid, *, classification, reason,
                             evidence="", base="", conflict_paths=None,
                             actor) -> Outcome:
        """Integration failed RECOVERABLY: a Git conflict against the accepted
        commit, or an integration gate red on the candidate. The ticket enters
        its own recovery stage with its own attempt counter; the accepted
        implementation and its review history are preserved and no
        implementation attempt or repair is charged. A substantive defect
        goes through `merge_fail`; infrastructure failures record nothing and
        retry."""
        def build(state: model.State):
            t = self._need(state, tid)
            if t.status != "merging":
                raise Rejection(f"ticket {tid} is {t.status}, not merging")
            cls = str(classification or "conflict")
            if cls not in ("conflict", "gate"):
                raise Rejection(f"unknown integration failure classification {cls!r}")
            digest = (evstore.store(self.f.evidence_dir, str(evidence))
                      if evidence else "")
            impl = str((t.integration or {}).get("impl_commit") or t.commit or "")
            if not impl:
                raise Rejection(f"ticket {tid} has no accepted commit to preserve")
            return ({"classification": cls, "reason": str(reason),
                     "evidence": digest, "base": str(base or ""),
                     "conflict_paths": [str(p) for p in (conflict_paths or [])],
                     "impl_commit": impl},
                    {"ticket": str(tid), "status": "integration_conflict"})
        return self._transact(op_id, "ticket.integration_conflict", str(tid),
                              actor, build)

    def recover_claim(self, op_id, tid, *, integrator, base="", actor) -> Outcome:
        """Take (or re-take) the integration resolver role. The current
        resolver is whoever claimed last: a superseded integrator's later
        submission is refused as stale, so re-dispatch after a dead resolver
        is deterministic. Fenced or held tickets cannot be recovered."""
        def build(state: model.State):
            t = self._need(state, tid)
            if t.status != "integration_conflict":
                raise Rejection(f"ticket {tid} is {t.status}, "
                                "not integration_conflict")
            if t.quarantined:
                raise Rejection(f"ticket {tid} is quarantined; integration "
                                "recovery waits for the maintainer")
            if t.held:
                raise Rejection(f"ticket {tid} is held")
            epoch = int((t.integration or {}).get("resolve_epoch")
                        or t.lease_epoch) + 1
            return ({"integrator": str(integrator), "resolve_epoch": epoch,
                     "base": str(base or "")},
                    {"ticket": str(tid), "resolver": str(integrator),
                     "resolve_epoch": epoch})
        return self._transact(op_id, "ticket.recover_claim", str(tid),
                              actor, build)

    def resolve_submit(self, op_id, tid, *, integrator, commit, evidence,
                       model="", substantive=None, actor) -> Outcome:
        """Submit an integration resolution: a commit whose parents are the
        current integration target and the accepted implementation. The
        resolved tree is a NEW tree: the original acceptance never authorizes
        it, so the ticket re-enters review for a focused delta review. The
        runner enforces the mechanical rules (both parents, resolution scope,
        conflict markers gone, objects fetched) before calling this; a manual
        maintainer submission is itself an authority act.

        #243: the resolving identity is recorded as durable provenance
        (`delta_model`/`delta_family`), together with whether the delta is
        SUBSTANTIVE. The CLI (owner of git) computed that call: mechanical
        only when the two accepted sides auto-merge cleanly and the
        resolution tree equals that auto-merge modulo whitespace. Under
        the maintainer ruling's
        `[pairing] scope = "implementation+deltas"` a substantively-unchanged
        (mechanical-only) resolution carries the prior independent review
        forward and goes straight to a fresh approval binding; everything
        else - and every project without the knob - keeps the full focused
        review round."""
        def build(state: model.State):
            t = self._need(state, tid)
            integ = t.integration or {}
            if t.status != "integration_conflict":
                raise Rejection(f"ticket {tid} is {t.status}, "
                                "not integration_conflict")
            if t.quarantined:
                raise Rejection(f"ticket {tid} is quarantined")
            if not integ.get("resolver"):
                raise Rejection(f"ticket {tid} has no integration resolver; "
                                "claim recovery first")
            if str(integ["resolver"]) != str(integrator):
                raise Rejection(
                    f"integration recovery for {tid} is leased to "
                    f"{integ['resolver']!r}, not {integrator!r}")
            sha = str(commit or "").strip()
            if not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha):
                raise Rejection(f"resolution commit {commit!r} is not an "
                                "object id")
            digest = evstore.store(self.f.evidence_dir,
                                   str(evidence or "integration resolution"))
            delta_fam = self._resolve_family(str(model), "") if model else ""
            payload = {"integrator": str(integrator), "commit": sha,
                       "evidence": digest, "model": str(model or ""),
                       "delta_family": delta_fam,
                       "substantive": True if substantive is None
                       else bool(substantive)}
            if (substantive is False and delta_fam
                    and self.policy.pairing_covers_deltas and t.review):
                # maintainer ruling: mechanical-only integration (the accepted
                # implementation semantics provably unchanged, target content
                # preserved) does not invalidate the prior independent review;
                # the approval rebinds to the carried review revision and the
                # delta author's family still cannot bless it.
                payload["review_status"] = "approval_ready"
            return (payload, {"ticket": str(tid), "commit": sha,
                              "status": payload.get("review_status",
                                                    "review_ready")})
        return self._transact(op_id, "ticket.resolution_submit", str(tid),
                              actor, build)

    def resolve_escalate(self, op_id, tid, *, integrator, reason, actor) -> Outcome:
        """The resolver established the failure is NOT mechanical: resolving
        it would change product behavior beyond reconciling the conflict. The
        affected work returns to implementation with the finding as a
        substantive repair - the one charged transition of the recovery path,
        made by engineering evidence rather than by default."""
        def build(state: model.State):
            t = self._need(state, tid)
            integ = t.integration or {}
            if t.status != "integration_conflict":
                raise Rejection(f"ticket {tid} is {t.status}, "
                                "not integration_conflict")
            if t.quarantined:
                raise Rejection(f"ticket {tid} is quarantined")
            if not integ.get("resolver"):
                raise Rejection(f"ticket {tid} has no integration resolver")
            if str(integ["resolver"]) != str(integrator):
                raise Rejection(
                    f"integration recovery for {tid} is leased to "
                    f"{integ['resolver']!r}, not {integrator!r}")
            if not str(reason or "").strip():
                raise Rejection("escalation needs the engineering reason")
            return ({"integrator": str(integrator), "reason": str(reason)},
                    {"ticket": str(tid), "status": "proposed", "repairs": 1})
        return self._transact(op_id, "ticket.integration_escalate", str(tid),
                              actor, build)

    # -- maintainer lifecycle ---------------------------------------------
    def producer_clear(self, op_id, tid, *, actor) -> Outcome:
        """#232: drop a PROPOSED ticket's producer lineage - the stale commit
        and the rejected_commit finding pointer the #175 divergence gate
        reads. When the producer's diff touches a path the amended contract
        no longer declares the gate blocks every claim forever, and neither
        requeue (refuses proposed), attempt-fail (needs a lease) nor amend
        (files union-only) has an escape. Textual findings survive; the
        mechanical pointer goes."""
        def build(state: model.State):
            t = self._need(state, tid)
            if t.status != "proposed":
                raise Rejection(f"ticket {tid} is {t.status}; producer clear is "
                                "only for proposed tickets")
            if not t.commit and not any(isinstance(x, dict)
                                        and "rejected_commit" in x
                                        for x in t.findings):
                raise Rejection(f"ticket {tid}: no producer lineage to clear")
            return ({"by": str(actor.get("id", ""))},
                    {"ticket": str(tid), "cleared": True})
        return self._transact(op_id, "ticket.producer_clear", str(tid), actor,
                              build)

    def requeue(self, op_id, tid, *, reason, actor) -> Outcome:
        def build(state: model.State):
            t = self._need(state, tid)
            if t.status not in ("implementing", "review_ready", "approval_ready",
                                "merge_ready"):
                raise Rejection(f"ticket {tid} is {t.status}; nothing to requeue")
            return {"reason": reason}, {"ticket": str(tid), "status": "proposed",
                                        "lease_epoch": t.lease_epoch + 1}
        return self._transact(op_id, "ticket.requeue", str(tid), actor, build)

    def hold(self, op_id, tid, *, reason, actor) -> Outcome:
        def build(state: model.State):
            t = self._need(state, tid)
            if t.status in ("done", "cancelled"):
                raise Rejection(f"ticket {tid} is {t.status}; cannot hold")
            return {"reason": reason}, {"ticket": str(tid), "held": True}
        return self._transact(op_id, "ticket.hold", str(tid), actor, build)

    def resume(self, op_id, tid, *, actor) -> Outcome:
        def build(state: model.State):
            t = self._need(state, tid)
            if not t.held:
                raise Rejection(f"ticket {tid} is not held")
            return {}, {"ticket": str(tid), "held": False}
        return self._transact(op_id, "ticket.resume", str(tid), actor, build)

    def cancel(self, op_id, tid, *, reason, actor) -> Outcome:
        def build(state: model.State):
            t = self._need(state, tid)
            if t.status == "done":
                raise Rejection(f"ticket {tid} is done; cannot cancel")
            return {"reason": reason}, {"ticket": str(tid), "status": "cancelled"}
        return self._transact(op_id, "ticket.cancel", str(tid), actor, build)

    def amend_ticket(self, op_id, tid, *, question=None, acceptance=None,
                     files=None, deps=None, priority=None, actor,
                     resources=None, kind=None, workload=None,
                     workload_timeout=None, profile=None,
                     replace_files=False, requires_device=None,
                     evidence_only=None, procedural=False,
                     labels=None) -> Outcome:
        """Amend a ticket contract. A maintainer may always amend; any other
        actor needs standing in-scope amendment authority (policy.toml), else
        the amendment is refused as an out-of-authority decision. The new
        contract is stored as a new revision, the prior one is kept in history,
        and any verdict bound to the superseded contract is invalidated (the
        ticket returns to proposed if it had advanced). A priority-only
        amendment is routed through set_priority and a profile-only amendment
        through set_profile, so neither fences active work or invalidates a
        verdict.

        #175: `files` ADDS to the declared scope by default. An amendment
        naming new paths silently dropping every previously listed file made
        a strictly-worse contract that then fenced the very edit the next
        rejection demanded. Replacing the list is explicit: replace_files."""
        if (question is None and acceptance is None and files is None
                and deps is None and resources is None and kind is None
                and workload is None and workload_timeout is None
                and requires_device is None and evidence_only is None
                and labels is None):
            if priority is not None and profile is None:
                return self.set_priority(op_id, tid, priority=priority, actor=actor)
            if profile is not None and priority is None:
                return self.set_profile(op_id, tid, profile=profile, actor=actor)

        def build(state: model.State):
            priority_value, priority_class = (
                self._priority(priority) if priority is not None else (None, None))
            profile_name = (self._profile(profile) if profile is not None
                            else None)
            t = self._need(state, tid)
            if t.status in ("done", "cancelled"):
                raise Rejection(f"ticket {tid} is {t.status}; cannot amend")
            if str(t.contract.get("kind", "")) == "acceptance":
                raise Rejection("acceptance gates are immutable; amend the objective "
                                "acceptance criteria and let a new gate be created")
            if files is None:
                new_files = list(t.contract.get("files", []))
            elif replace_files:
                new_files = list(files)
            else:
                # union: prior scope is never lost by naming new paths;
                # an already-covered pattern is not duplicated
                new_files = list(t.contract.get("files", []))
                for p in files:
                    p = str(p)
                    if not any(planning.patterns_overlap(p, h)
                               for h in new_files):
                        new_files.append(p)
            if actor.get("role") != "maintainer":
                ok, why = self.policy.authorize_amend(new_files)
                if not ok:
                    raise Rejection(f"amendment authority: {why}")
            contract = {
                "question": question if question is not None else t.contract.get("question", ""),
                "acceptance": acceptance if acceptance is not None else t.contract.get("acceptance", ""),
                "files": new_files, "role": t.role,
                "resources": (list(resources) if resources is not None
                              else list(t.contract.get("resources", []))),
                "kind": (str(kind) if kind is not None
                         else str(t.contract.get("kind", ""))),
                "workload": (str(workload) if workload is not None
                             else str(t.contract.get("workload", ""))),
                "workload_timeout": (int(workload_timeout) if workload_timeout is not None
                                     else int(t.contract.get("workload_timeout", 0) or 0))}
            # #210: the device obligation, tri-state amend (None keeps,
            # True/False sets). Key absent when false keeps old digests.
            rd = (requires_device if requires_device is not None
                  else bool(t.contract.get("requires_device")))
            if rd:
                dev = self.capacity.device_resource
                if not dev or dev not in self.capacity.resources:
                    raise Rejection(
                        "requires_device needs [harness] device_resource "
                        "naming a defined [resources.*] lane (refusing a "
                        "device ticket that no lane can serialize)")
                contract["requires_device"] = True
            # #242: verification-only obligation, tri-state amend like the
            # device flag (None keeps, True/False sets, key absent when false).
            eo = (evidence_only if evidence_only is not None
                  else bool(t.contract.get("evidence_only")))
            if eo:
                contract["evidence_only"] = True
            # Labels amend: None keeps, [] clears, a list replaces. They
            # are not part of the digest/core projections, so a label-only
            # amendment changes neither identity nor substance.
            _new_labels = _clean_labels(
                labels if labels is not None
                else (t.contract.get("labels") or []))
            if _new_labels:
                contract["labels"] = _new_labels
            if contract["kind"] == "validation":
                if not contract["workload"] or not contract["resources"]:
                    raise Rejection("a validation ticket needs a workload and a resource")
            dep_ids = ([str(d) for d in deps] if deps is not None else list(t.deps))
            eligibility.check_deps(state, dep_ids)
            if deps is not None:
                # #244: an amended dep can close a cycle through a stored
                # qualification blocker (A blocked-by B; amend B deps [A]).
                # The override below drops tid's own stored edges, so carry
                # its surviving blockers along.
                self._check_plan_acyclic(state, {str(tid): dep_ids + [
                    str(b) for b in (t.qualification or {}).get("blockers") or []]})
            digest = contracts.store(self.f.contracts_dir, str(tid), contract)
            # #269: a procedural amendment carries the same authority rules as
            # any other, but it is a promise that the SUBSTANCE is unchanged:
            # acceptance, scope, role, kind, gate definition, resource
            # requirements, and dependencies must be byte-identical. The
            # reducer honours the promise by keeping the active lease and
            # re-binding the digest-keyed qualification, so a clarification
            # (evidence pointers, timing discipline) no longer burns a
            # re-scope cycle or fences an in-flight worker. Anything that
            # moves the substance must take the invalidation path.
            if procedural:
                old_core = contracts.core_digest(t.contract)
                new_core = contracts.core_digest(contract)
                if old_core != new_core:
                    raise Rejection(
                        f"procedural amendment refused for {tid}: it changes "
                        "acceptance, scope, role, kind, gate definition, or "
                        "resource requirements; amend without --procedural "
                        "to invalidate and re-scope")
                if deps is not None and [str(d) for d in deps] != \
                        [str(d) for d in t.deps]:
                    raise Rejection(
                        f"procedural amendment refused for {tid}: dependencies "
                        "are substantive; amend without --procedural")
            payload = {"contract": contract, "contract_digest": digest,
                       "contract_rev": t.contract_rev + 1, "by": actor.get("id", ""),
                       "deps": dep_ids,
                       "priority": priority_value,
                       "priority_class": priority_class,
                       "profile": profile_name}
            # journal-compatibility (#242 precedent): an optional payload key
            # is written only when set, so journals from before the feature
            # - and journals that never use it - replay on older readers.
            if procedural:
                payload["procedural"] = True
            return payload, {"ticket": str(tid), "contract_rev": t.contract_rev + 1,
                             "contract_digest": digest,
                             "procedural": bool(procedural),
                             "priority": t.priority if priority_value is None else priority_value,
                             "priority_class": t.priority_class if priority_class is None else priority_class,
                             "profile": t.profile if profile_name is None else profile_name,
                             "verdict_invalidated": (not procedural)
                             and (bool(t.review) or t.status != "proposed")}
        return self._transact(op_id, "ticket.amend", str(tid), actor, build)

    def set_priority(self, op_id, tid, *, priority, actor) -> Outcome:
        """Maintainer prioritization. The new class/value affects future
        scheduling only; an active lease, review or merge is never preempted."""

        def build(state: model.State):
            priority_value, priority_class = self._priority(priority)
            t = self._need(state, tid)
            if t.status in ("done", "cancelled"):
                raise Rejection(f"ticket {tid} is {t.status}; cannot reprioritize")
            return ({"priority": priority_value, "priority_class": priority_class},
                    {"ticket": str(tid), "priority": priority_value,
                     "priority_class": priority_class})
        return self._transact(op_id, "ticket.priority", str(tid), actor, build)

    def set_profile(self, op_id, tid, *, profile, actor) -> Outcome:
        """Maintainer reassignment of the execution profile. Prospective and
        non-preemptive: future stages use the new profile, an active lease,
        review or merge is never interrupted, and the maintainer declaration
        supersedes any automatic escalation."""

        def build(state: model.State):
            profile_name = self._profile(profile)
            t = self._need(state, tid)
            if t.status in ("done", "cancelled"):
                raise Rejection(f"ticket {tid} is {t.status}; cannot reprofile")
            return ({"profile": profile_name, "by": actor.get("id", "")},
                    {"ticket": str(tid), "profile": profile_name,
                     "profile_effective": profile_name})
        return self._transact(op_id, "ticket.profile", str(tid), actor, build)

    # -- planning / adaptation (SPEC 8) -----------------------------------
    def propose(self, op_id, *, adds, amends, actor) -> Outcome:
        """Apply a planner/architect proposal atomically. Every new ticket and
        amendment is validated for dependency existence, acyclicity and
        write-scope conflicts against open work. A maintainer may propose
        anything; any other actor needs standing in-scope amendment authority
        for every touched file, else the whole batch is refused with the
        out-of-scope items listed so they go to the maintainer."""
        adds = list(adds or [])
        amends = list(amends or [])

        def build(state: model.State):
            if not adds and not amends:
                raise Rejection("empty proposal")
            is_maint = actor.get("role") == "maintainer"
            add_ids = {str(a["id"]) for a in adds}
            out_of_scope: list[str] = []
            new_deps: dict[str, list[str]] = {}
            for a in adds:
                tid = str(a["id"])
                if tid in state.tickets:
                    raise Rejection(f"proposal adds existing ticket {tid}")
                if str(a.get("kind", "")) == "acceptance":
                    raise Rejection("acceptance gates are created by the controller")
                if (self.capacity.enabled and a.get("role") not in self.capacity.roles
                        and str(a.get("kind", "")) not in ("validation", "acceptance")):
                    raise Rejection(
                        f"proposal ticket {tid} has unknown role {a.get('role')!r} "
                        f"(configured: {sorted(self.capacity.roles)})")
                files = list(a.get("files", []))
                dep_ids = [str(d) for d in a.get("deps", [])]
                eligibility.check_deps(state, [d for d in dep_ids if d not in add_ids])
                conflict = planning.write_conflict(state, files)
                if conflict:
                    raise Rejection(f"proposal ticket {tid} write-conflicts with open "
                                    f"ticket {conflict[0]} on {conflict[1]}")
                if not is_maint and not self.policy.authorize_amend(files)[0]:
                    out_of_scope.append(tid)
                new_deps[tid] = dep_ids
            for m in amends:
                t = self._need(state, str(m["id"]))
                if t.status in ("done", "cancelled"):
                    raise Rejection(f"proposal amends {t.id} which is {t.status}")
                if str(t.contract.get("kind", "")) == "acceptance":
                    raise Rejection("acceptance gates are immutable")
                if m.get("files") is None:
                    new_files = list(t.contract.get("files", []))
                else:
                    # #175: same union rule as `ticket amend` - a partial
                    # amendment never silently drops the prior scope
                    new_files = list(t.contract.get("files", []))
                    for p in m["files"]:
                        p = str(p)
                        if not any(planning.patterns_overlap(p, h)
                                   for h in new_files):
                            new_files.append(p)
                dep_ids = ([str(d) for d in m["deps"]] if m.get("deps") is not None
                           else list(t.deps))
                eligibility.check_deps(state, dep_ids)
                if m.get("deps") is not None:
                    # #244: amended deps are candidate edges too - without
                    # this the acyclic check below only saw the adds, and
                    # "amend B deps [A]" closed cycles through stored
                    # blockers. Surviving blockers ride along (the override
                    # in _check_plan_acyclic drops the ticket's old edges).
                    new_deps[str(t.id)] = dep_ids + [
                        str(b) for b in (t.qualification or {}).get("blockers") or []]
                conflict = planning.write_conflict(state, new_files, exclude=t.id)
                if conflict:
                    raise Rejection(f"proposal amend of {t.id} write-conflicts with open "
                                    f"ticket {conflict[0]} on {conflict[1]}")
                if not is_maint and not self.policy.authorize_amend(new_files)[0]:
                    out_of_scope.append(str(m["id"]))
            if out_of_scope:
                raise Rejection(f"proposal out of standing authority for "
                                f"{sorted(set(out_of_scope))}; needs a maintainer decision")
            self._check_plan_acyclic(state, new_deps)
            p_adds = []
            for a in adds:
                prio_value, prio_class = self._priority(a.get("priority"))
                prof_name = self._profile(a.get("profile"))
                contract = {"question": a.get("question", ""),
                            "acceptance": a.get("acceptance", ""),
                            "files": list(a.get("files", [])), "role": a["role"],
                            "resources": list(a.get("resources", []) or []),
                            "kind": str(a.get("kind", "")),
                            "workload": str(a.get("workload", "")),
                            "workload_timeout": int(a.get("workload_timeout", 0) or 0)}
                digest = contracts.store(self.f.contracts_dir, str(a["id"]), contract)
                p_adds.append({"id": str(a["id"]), "title": a.get("title", str(a["id"])),
                               "role": a["role"], "priority": prio_value,
                               "priority_class": prio_class, "profile": prof_name,
                               "objective": str(a.get("objective", "")),
                               "deps": [str(d) for d in a.get("deps", [])],
                               "contract": contract, "contract_digest": digest})
            p_amends = []
            for m in amends:
                t = state.tickets[str(m["id"])]
                contract = {
                    "question": m.get("question") if m.get("question") is not None else t.contract.get("question", ""),
                    "acceptance": m.get("acceptance") if m.get("acceptance") is not None else t.contract.get("acceptance", ""),
                    "files": (list(m["files"]) if m.get("files") is not None
                              else list(t.contract.get("files", []))),
                    "role": t.role,
                    "resources": (list(m["resources"]) if m.get("resources") is not None
                                  else list(t.contract.get("resources", []))),
                    "kind": (str(m["kind"]) if m.get("kind") is not None
                             else str(t.contract.get("kind", ""))),
                    "workload": (str(m["workload"]) if m.get("workload") is not None
                                 else str(t.contract.get("workload", ""))),
                    "workload_timeout": (int(m["workload_timeout"])
                                         if m.get("workload_timeout") is not None
                                         else int(t.contract.get("workload_timeout", 0) or 0))}
                digest = contracts.store(self.f.contracts_dir, str(m["id"]), contract)
                prio_value, prio_class = (
                    self._priority(m["priority"]) if m.get("priority") is not None
                    else (None, None))
                prof_name = (self._profile(m["profile"])
                             if m.get("profile") is not None else None)
                p_amends.append({"id": str(m["id"]), "contract": contract,
                                 "contract_digest": digest, "contract_rev": t.contract_rev + 1,
                                 "deps": ([str(d) for d in m["deps"]] if m.get("deps") is not None else None),
                                 "priority": prio_value,
                                 "priority_class": prio_class,
                                 "profile": prof_name,
                                 "by": actor.get("id", "")})
            return ({"adds": p_adds, "amends": p_amends},
                    {"added": [a["id"] for a in p_adds],
                     "amended": [m["id"] for m in p_amends]})
        return self._transact(op_id, "plan.apply", None, actor, build)

    def needs_planning(self, state: model.State | None = None):
        """(needs, signature): planning is needed only when the fleet is
        genuinely exhausted AND the exhaustion context differs from the last
        recorded trigger — so the same unmet state never re-fires a planner."""
        state = state if state is not None else self.state()
        report = obj_mod.report(state, obj_mod.load(self.f.objectives_path))
        if not planning.exhausted(state, report):
            return False, ""
        sig = planning.trigger_signature(state, report)
        return (sig != state.plan_sig), sig

    def plan_trigger(self, op_id, *, sig, actor) -> Outcome:
        """Record that a planning pass ran for this exhaustion signature, so an
        identical state without new evidence does not loop the planner."""
        def build(state: model.State):
            return {"sig": sig}, {"sig": sig, "previous": state.plan_sig}
        return self._transact(op_id, "plan.trigger", None, actor, build)

    # -- policy / fleet ----------------------------------------------------
    # -- human decisions / notifications ----------------------------------
    def decision_open(self, op_id, decision, *, actor) -> Outcome:
        did = str(decision.get("id") or "")
        if not did:
            raise Rejection("a decision needs a stable id")
        def build(state: model.State):
            rec = state.decisions.get(did)
            if rec is not None and rec.get("status") == "open":
                raise Rejection(f"decision {did} is already open")
            gen = int(rec.get("generation", 0)) + 1 if rec is not None else 1
            payload = {
                "id": did, "kind": str(decision.get("kind", "")),
                "severity": str(decision.get("severity", "warning")),
                "subject": str(decision.get("subject", "")),
                "reason": str(decision.get("reason") or decision.get("detail") or ""),
                "tickets": list(decision.get("tickets", [])),
                "resources": list(decision.get("resources", [])),
                "evidence": decision.get("evidence", {}),
                "actions": list(decision.get("actions", [])),
                "blocker": bool(decision.get("blocker")),
                "generation": gen}
            return payload, {"id": did, "generation": gen}
        return self._transact(op_id, "decision.open", None, actor, build)

    def decision_ack(self, op_id, decision_id, *, action, actor) -> Outcome:
        def build(state: model.State):
            rec = state.decisions.get(str(decision_id))
            if rec is None or rec.get("status") != "open":
                raise Rejection(f"decision {decision_id} is not open")
            return ({"id": str(decision_id), "action": str(action)},
                    {"id": str(decision_id), "acknowledged": True})
        return self._transact(op_id, "decision.ack", None, actor, build)

    def decision_resolve(self, op_id, decision_id, *, resolution, actor) -> Outcome:
        def build(state: model.State):
            rec = state.decisions.get(str(decision_id))
            if rec is None or rec.get("status") != "open":
                raise Rejection(f"decision {decision_id} is not open")
            return ({"id": str(decision_id), "resolution": str(resolution)},
                    {"id": str(decision_id), "resolved": True})
        return self._transact(op_id, "decision.resolve", None, actor, build)

    def notification_intent(self, op_id, key, *, kind, payload, actor) -> Outcome:
        def build(state: model.State):
            if str(key) in state.notifications:
                raise Rejection(f"notification {key} already recorded")
            return ({"key": str(key), "kind": str(kind), "payload": payload},
                    {"key": str(key), "recorded": True})
        return self._transact(op_id, "notification.intent", None, actor, build)

    def apply_law(self, op_id, *, law_rev, digest, actor, laws_summary=None) -> Outcome:
        def build(state: model.State):
            if int(law_rev) <= state.law_rev:
                raise Rejection(f"law revision {law_rev} is not newer than {state.law_rev}")
            return ({"law_rev": int(law_rev), "digest": digest,
                     "laws": list(laws_summary or [])},
                    {"law_rev": int(law_rev), "laws": list(laws_summary or [])})
        return self._transact(op_id, "law.apply", None, actor, build)

    def fleet_control(self, op_id, *, admission, actor) -> Outcome:
        def build(state: model.State):
            return {"admission": admission}, {"admission": admission}
        return self._transact(op_id, "fleet.control", None, actor, build)

    def lease_expire(self, op_id, tid, *, lease_epoch, actor) -> Outcome:
        def build(state: model.State):
            t = self._need(state, tid)
            if t.status != "implementing":
                raise Rejection(f"ticket {tid} is {t.status}; no lease to expire")
            if t.lease_epoch != int(lease_epoch):
                raise Rejection(f"lease already superseded on ticket {tid}")
            return {"lease_epoch": int(lease_epoch)}, {"ticket": str(tid),
                    "status": "proposed", "lease_epoch": t.lease_epoch + 1}
        return self._transact(op_id, "lease.expire", str(tid), actor, build)

    # -- reconciliation ----------------------------------------------------
    def reconcile(self, *, now: str | None = None, actor=None) -> dict:
        """Restart-safe reconciliation of the resources M0 owns: the journal
        and worker leases. Replays (fail closed on a gap), expires leases
        whose recorded time is older than the TTL using a deterministic op_id
        so it is idempotent, and reports projection drift. External resources
        (Herdr sessions, git, devices) are reconciled in their own milestones
        with the same intent-before-action discipline."""
        actor = actor or {"role": "controller", "id": "reconcile"}
        now_dt = _parse(now) if now else datetime.now(timezone.utc)
        state = self.state()
        expired: list[str] = []
        for t in state.tickets.values():
            if t.status == "implementing" and t.updated_at:
                age = (now_dt - _parse(t.updated_at)).total_seconds()
                if age > self.lease_ttl:
                    op_id = f"lease-expire-{t.id}-{t.lease_epoch}"
                    try:
                        out = self.lease_expire(op_id, t.id, lease_epoch=t.lease_epoch, actor=actor)
                    except Rejection:
                        continue  # superseded by a concurrent transition; nothing to do
                    if not out.deduped:
                        expired.append(t.id)
        drift = projections.verify(self.f, self.state(), capacity=self.capacity)
        return {"seq": self.state().seq, "expired_leases": expired, "projection_drift": drift}

    # -- helpers -----------------------------------------------------------
    def _need(self, state: model.State, tid) -> model.Ticket:
        t = state.get(tid)
        if t is None:
            raise Rejection(f"no ticket {tid}")
        return t

    def _fence(self, state: model.State, tid, worker, lease_epoch) -> model.Ticket:
        t = self._need(state, tid)
        if t.status != "implementing":
            raise Rejection(f"ticket {tid} is {t.status}; not accepting a submission")
        if t.lease_epoch != int(lease_epoch):
            raise Rejection(f"stale lease: presented epoch {lease_epoch}, current is "
                            f"{t.lease_epoch}; this worker's lease was superseded")
        if t.leased_to != worker:
            raise Rejection(f"ticket {tid} is leased to {t.leased_to!r}, not {worker!r}")
        return t

    def _check_plan_acyclic(self, state: model.State, new_deps: dict) -> None:
        """DFS over existing tickets plus the proposed tickets' deps; refuse a
        proposal that introduces a dependency cycle (including among new ones).
        A recorded qualification's named blockers act as wait-for edges too:
        they gate re-qualification exactly like deps, so a cycle through them
        is the same deadlock. Unknown ids stay terminal."""
        graph = {tid: [str(d) for d in t.deps] + [
                     str(b) for b in (getattr(t, "qualification", None) or {}).get("blockers") or []]
                 for tid, t in state.tickets.items()}
        graph.update({str(k): [str(d) for d in v] for k, v in new_deps.items()})
        seen: set[str] = set()
        stack: set[str] = set()

        def visit(n: str) -> None:
            if n in stack:
                raise Rejection(f"proposal introduces a dependency cycle at {n}")
            if n in seen:
                return
            seen.add(n)
            stack.add(n)
            for d in graph.get(n, []):
                visit(d)
            stack.discard(n)
        for n in graph:
            visit(n)

    # -- Phase 4: knowledge and continuity (docs/design/knowledge-model.md) --
    # Additive verbs only: none of these touch ticket lifecycle semantics.

    def _knowledge_role_granted(self, roles: list, actor: dict, what: str):
        if str(actor.get("role", "")) not in roles:
            raise Rejection(
                f"{what} requires a role in {sorted(roles)} "
                f"(policy [knowledge]); actor role is {actor.get('role')!r}")

    def knowledge_add(self, op_id, entry, *, actor) -> Outcome:
        try:
            entry = knowledge.validate_entry(entry)
        except knowledge.KnowledgeError as e:
            raise Rejection(str(e))

        def build(state: model.State):
            if str(entry["id"]) in state.knowledge:
                raise Rejection(f"knowledge entry {entry['id']} already exists")
            for link in entry.get("links") or []:
                tgt = state.knowledge.get(str(link["target"]))
                if tgt is None:
                    raise Rejection(f"link target {link['target']!r} does not exist")
                if link["type"] == "answers" and tgt.kind != "question":
                    raise Rejection(
                        f"answers link target {tgt.id} is a {tgt.kind}, "
                        "not a question")
            e = dict(entry)
            e["asserted_by"] = {"role": str(actor.get("role", "")),
                                "id": str(actor.get("id", "")),
                                "op_id": op_id}
            return ({"entry": e},
                    {"entry": str(entry["id"]), "kind": entry["kind"],
                     "standing": "asserted", "scope": entry.get("scope", "project")})
        return self._transact(op_id, "knowledge.add", None, actor, build)

    def knowledge_validate(self, op_id, entry_id, *, standing, evidence="",
                           actor) -> Outcome:
        self._knowledge_role_granted(self.policy.knowledge_validate_roles,
                                     actor, "setting standing")
        if standing not in ("accepted", "refuted"):
            raise Rejection("knowledge validate sets accepted or refuted; "
                            "disputes go through knowledge dispute")

        def build(state: model.State):
            e = state.knowledge.get(str(entry_id))
            if e is None:
                raise Rejection(f"no knowledge entry {entry_id!r}")
            if e.lifecycle != "active":
                raise Rejection(f"{entry_id} is {e.lifecycle}; standings move "
                                "only on active entries")
            try:
                knowledge.validate_standing_change(e.standing, standing)
            except knowledge.KnowledgeError as ex:
                raise Rejection(str(ex))
            return ({"entry_id": str(entry_id), "standing": standing,
                     "by": str(actor.get("id", "")),
                     "evidence": str(evidence or "")},
                    {"entry": str(entry_id), "standing": standing})
        return self._transact(op_id, "knowledge.validate", None, actor, build)

    def knowledge_dispute(self, op_id, entry_id, *, reason, evidence="",
                          actor) -> Outcome:
        if not str(reason).strip():
            raise Rejection("a dispute needs a reason")

        def build(state: model.State):
            e = state.knowledge.get(str(entry_id))
            if e is None:
                raise Rejection(f"no knowledge entry {entry_id!r}")
            if e.lifecycle != "active":
                raise Rejection(f"{entry_id} is {e.lifecycle}; nothing to dispute")
            try:
                knowledge.validate_standing_change(e.standing, "disputed")
            except knowledge.KnowledgeError as ex:
                raise Rejection(str(ex))
            return ({"entry_id": str(entry_id), "reason": str(reason),
                     "by": str(actor.get("id", "")),
                     "evidence": str(evidence or "")},
                    {"entry": str(entry_id), "standing": "disputed"})
        return self._transact(op_id, "knowledge.dispute", None, actor, build)

    def knowledge_withdraw(self, op_id, entry_id, *, reason, actor) -> Outcome:
        if not str(reason).strip():
            raise Rejection("a withdrawal needs a reason")

        def build(state: model.State):
            e = state.knowledge.get(str(entry_id))
            if e is None:
                raise Rejection(f"no knowledge entry {entry_id!r}")
            if e.lifecycle != "active":
                raise Rejection(f"{entry_id} is already {e.lifecycle}")
            author = str((e.asserted_by or {}).get("id", ""))
            if str(actor.get("id", "")) != author and \
                    str(actor.get("role", "")) != "maintainer":
                raise Rejection(
                    f"only the author ({author!r}) or a maintainer may "
                    f"withdraw {entry_id}")
            return ({"entry_id": str(entry_id), "reason": str(reason),
                     "by": str(actor.get("id", ""))},
                    {"entry": str(entry_id), "lifecycle": "withdrawn"})
        return self._transact(op_id, "knowledge.withdraw", None, actor, build)

    def knowledge_supersede(self, op_id, new_id, old_id, *, reason,
                            actor) -> Outcome:
        if not str(reason).strip():
            raise Rejection("a supersession needs a reason")
        self._knowledge_role_granted(self.policy.knowledge_supersede_roles,
                                     actor, "supersession")

        def build(state: model.State):
            try:
                knowledge.supersession_check(state, str(new_id), str(old_id))
            except knowledge.KnowledgeError as ex:
                raise Rejection(str(ex))
            return ({"new_id": str(new_id), "old_id": str(old_id),
                     "reason": str(reason), "by": str(actor.get("id", ""))},
                    {"superseded": str(old_id), "by": str(new_id)})
        return self._transact(op_id, "knowledge.supersede", None, actor, build)

    def knowledge_link(self, op_id, entry_id, *, link_type, target,
                       actor) -> Outcome:
        def build(state: model.State):
            e = state.knowledge.get(str(entry_id))
            if e is None:
                raise Rejection(f"no knowledge entry {entry_id!r}")
            if e.lifecycle != "active":
                raise Rejection(f"{entry_id} is {e.lifecycle}; link active entries")
            tgt = state.knowledge.get(str(target))
            if tgt is None:
                raise Rejection(f"link target {target!r} does not exist")
            if str(entry_id) == str(target):
                raise Rejection("an entry cannot link to itself")
            try:
                knowledge.check_link({"type": link_type, "target": target})
            except knowledge.KnowledgeError as ex:
                raise Rejection(str(ex))
            if link_type == "answers" and tgt.kind != "question":
                raise Rejection(
                    f"answers link target {tgt.id} is a {tgt.kind}, not a question")
            if any(l.get("type") == link_type and l.get("target") == str(target)
                   for l in e.links):
                raise Rejection(f"{entry_id} already links {link_type} -> {target}")
            return ({"entry_id": str(entry_id), "link_type": str(link_type),
                     "target": str(target), "by": str(actor.get("id", ""))},
                    {"entry": str(entry_id), "link": f"{link_type}:{target}"})
        return self._transact(op_id, "knowledge.link", None, actor, build)

    # -- session continuity: notes and checkpoints --------------------------

    @staticmethod
    def _cont_id(prefix: str, op_id: str) -> str:
        import re as _re
        return f"{prefix}-{_re.sub(r'[^0-9a-zA-Z]', '', str(op_id))[:12]}"

    def _continuity_fence(self, state, ticket, worker, lease_epoch):
        if ticket is None:
            return None
        if worker is None or lease_epoch is None:
            raise Rejection("ticket-bound notes and checkpoints must carry "
                            "--worker and --epoch (fencing)")
        return self._fence(state, ticket, str(worker), int(lease_epoch))

    def note_add(self, op_id, *, session, text, ticket=None, worker=None,
                 lease_epoch=None, actor) -> Outcome:
        if not str(text).strip():
            raise Rejection("a session note needs text")
        if len(text) > 65536:
            raise Rejection("session note text exceeds 64 KiB; split it or "
                            "attach evidence and reference the digest")
        nid = self._cont_id("note", op_id)

        def build(state: model.State):
            self._continuity_fence(state, ticket, worker, lease_epoch)
            return ({"id": nid, "session": str(session), "text": str(text),
                     "ticket": str(ticket) if ticket else None,
                     "lease_epoch": int(lease_epoch) if lease_epoch is not None
                     else None},
                    {"note": nid, "session": str(session),
                     "ticket": str(ticket) if ticket else ""})
        return self._transact(op_id, "note.add", None, actor, build)

    def checkpoint_record(self, op_id, *, session, wip, sha="", artifacts=None,
                          ticket=None, worker=None, lease_epoch=None,
                          actor) -> Outcome:
        if not str(wip).strip():
            raise Rejection("a checkpoint needs a wip description")
        if len(wip) > 65536:
            raise Rejection("checkpoint wip exceeds 64 KiB; attach evidence "
                            "and reference the digest")
        cid = self._cont_id("ckpt", op_id)

        def build(state: model.State):
            self._continuity_fence(state, ticket, worker, lease_epoch)
            return ({"id": cid, "session": str(session), "wip": str(wip),
                     "sha": str(sha or ""),
                     "artifacts": [str(a) for a in (artifacts or [])],
                     "ticket": str(ticket) if ticket else None,
                     "lease_epoch": int(lease_epoch) if lease_epoch is not None
                     else None},
                    {"checkpoint": cid, "session": str(session),
                     "ticket": str(ticket) if ticket else ""})
        return self._transact(op_id, "checkpoint.record", None, actor, build)

    def checkpoint_verify(self, op_id, checkpoint_id, *, ok, reason="",
                          actor) -> Outcome:
        def build(state: model.State):
            e = state.knowledge.get(str(checkpoint_id))
            if e is None or e.kind != "checkpoint":
                raise Rejection(f"no checkpoint {checkpoint_id!r}")
            return ({"checkpoint_id": str(checkpoint_id), "ok": bool(ok),
                     "reason": str(reason or ""),
                     "by": str(actor.get("id", ""))},
                    {"checkpoint": str(checkpoint_id),
                     "verified": bool(ok)})
        return self._transact(op_id, "checkpoint.verify", None, actor, build)

    # -- Phase 5: policy identity, authority, recorded facts ---------------
    # docs/design/policy-authority.md. Declared-mode transitions are gated by
    # the precondition evaluator; v2-compat mode keeps the V2 code paths.

    def _bound(self, t) -> dict:
        return {"contract_digest": t.contract_digest,
                "commit": t.commit or "", "evidence": t.evidence or ""}

    def _require(self, actor, verb, kind=None):
        ok, _via = self.policy.authorize(actor, verb, kind)
        if not ok:
            raise Rejection(
                f"{verb} refused for actor {actor.get('id')!r} "
                f"({actor.get('role')}): no grant (default deny)")

    def policy_apply(self, op_id, *, digest, reason, actor) -> Outcome:
        self._require(actor, "policy.apply")
        if not str(digest).strip() or not str(reason).strip():
            raise Rejection("policy apply needs the new digest and a reason")

        def build(state: model.State):
            old = state.policy_rev
            return ({"old_rev": old, "new_rev": old + 1, "digest": str(digest),
                     "reason": str(reason), "by": str(actor.get("id", ""))},
                    {"policy_rev": old + 1, "digest": str(digest)})
        return self._transact(op_id, "policy.apply", None, actor, build)

    def policy_revoke(self, op_id, *, scope, reason, actor) -> Outcome:
        self._require(actor, "policy.revoke")
        if not str(scope).strip() or not str(reason).strip():
            raise Rejection("policy revoke needs a scope and a reason")

        def build(state: model.State):
            return ({"scope": str(scope), "reason": str(reason),
                     "by": str(actor.get("id", "")),
                     "rev": state.policy_rev},
                    {"revoked": str(scope), "policy_rev": state.policy_rev})
        return self._transact(op_id, "policy.revoke", None, actor, build)

    def _fact(self, op_id, tid, etype, payload, actor, *, lease_check=True):
        def build(state: model.State):
            t = self._need(state, tid)
            if lease_check and t.leased_to and \
                    str(actor.get("id", "")) == str(t.leased_to):
                raise Rejection(
                    f"an actor may not record {etype} on ticket {tid} whose "
                    "current lease they hold (self-certification)")
            payload["bound"] = self._bound(t)
            return (payload, {"ticket": str(tid), **{
                k: v for k, v in payload.items() if k != "bound"}})
        return self._transact(op_id, etype, str(tid), actor, build)

    def verdict_record(self, op_id, tid, *, kind, decision, findings="",
                       evidence="", actor) -> Outcome:
        self._require(actor, "verdict.record", kind)
        if decision not in ("accept", "reject"):
            raise Rejection("verdict decision must be accept or reject")
        return self._fact(op_id, tid, "verdict.fact",
                          {"kind": str(kind), "decision": decision,
                           "by": str(actor.get("id", "")),
                           "findings": str(findings or ""),
                           "evidence": str(evidence or "")}, actor)

    def integration_record(self, op_id, tid, *, target, commit,
                           target_commit="", actor) -> Outcome:
        self._require(actor, "integration.record")

        def build(state: model.State):
            t = self._need(state, tid)
            return ({"target": str(target), "commit": str(commit),
                     "target_commit": str(target_commit or ""),
                     "by": str(actor.get("id", "")),
                     "bound": self._bound(t)},
                    {"ticket": str(tid), "target": str(target)})
        return self._transact(op_id, "integration.fact", str(tid), actor, build)

    def target_record(self, op_id, tid, *, name, commit, actor) -> Outcome:
        """Record the current integration-target commit (revision-binding
        design §3): Core never touches git, so target freshness is a
        recorded fact the evaluator can demand. The newest target fact for
        a branch names what is current; integration facts bound to anything
        else are stale-bound and stop counting."""
        self._require(actor, "integration.record")
        return self._fact(op_id, tid, "target.fact",
                          {"name": str(name), "commit": str(commit),
                           "by": str(actor.get("id", ""))},
                          actor, lease_check=False)

    def scope_check_record(self, op_id, tid, *, ok, paths=None, actor) -> Outcome:
        self._require(actor, "scope_check.record")
        return self._fact(op_id, tid, "scope_check.fact",
                          {"result": "pass" if ok else "fail",
                           "by": str(actor.get("id", "")),
                           "paths": [str(p) for p in (paths or [])]},
                          actor, lease_check=False)

    def attestation_record(self, op_id, tid, *, attestation_kind, subject,
                           actor) -> Outcome:
        self._require(actor, "attestation.record")
        return self._fact(op_id, tid, "attestation.fact",
                          {"attestation_kind": str(attestation_kind),
                           "subject": str(subject),
                           "by": str(actor.get("id", ""))},
                          actor, lease_check=False)

    def check_record(self, op_id, tid, *, name, ok, actor) -> Outcome:
        self._require(actor, "check.record")
        return self._fact(op_id, tid, "check.fact",
                          {"name": str(name),
                           "result": "pass" if ok else "fail",
                           "by": str(actor.get("id", ""))},
                          actor, lease_check=False)

    def override_record(self, op_id, tid, *, precondition, reason,
                        actor) -> Outcome:
        self._require(actor, "override.record")
        if not str(precondition).strip() or not str(reason).strip():
            raise Rejection("an override must name the precondition it "
                            "bypasses and carry a reason")
        return self._fact(op_id, tid, "override.record",
                          {"precondition": str(precondition),
                           "reason": str(reason),
                           "by": str(actor.get("id", ""))},
                          actor, lease_check=False)

    def work_complete(self, op_id, tid, *, actor) -> Outcome:
        """Declared-mode generic completion: the evaluator decides. With no
        declared done-preconditions, completion needs no verdict,
        qualification, or integration fact (policy-authority §4)."""
        if self.policy.precond_mode != "declared":
            raise Rejection("generic completion is available in declared "
                            "policy mode; v2-compat mode keeps the V2 flow")

        def build(state: model.State):
            t = self._need(state, tid)
            if t.status in ("done", "cancelled"):
                raise Rejection(f"ticket {tid} is {t.status}")
            ok, refusals = preconditions.evaluate(
                state, t, "done", self.policy.precond_rules)
            if not ok:
                raise Rejection(
                    f"ticket {tid} cannot complete (policy rev "
                    f"{state.policy_rev}): " + "; ".join(refusals))
            return ({"by": str(actor.get("id", "")), "bound": self._bound(t)},
                    {"ticket": str(tid), "status": "done"})
        return self._transact(op_id, "work.complete", str(tid), actor, build)
