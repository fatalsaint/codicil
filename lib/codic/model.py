"""codic.model — in-memory state and the deterministic reducer.

The journal is the truth; this module turns an ordered event list into the
current State. The reducer is a pure fold: given the same events it always
produces the same State. It reads the recorded `at` on each event and never
calls the clock, so replay after a restart is byte-identical to the original
run. Eligibility (ready vs blocked) is derived here, never stored, so a
projection can never disagree with the journal about what is claimable.
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields
import re

from . import budgets, contracts, resources
from .events import Event

# Lifecycle stages (stored). `held` is an orthogonal flag; `blocked` and
# `ready` are derived, not stored. review_ready = submitted awaiting review;
# approval_ready = review accepted awaiting final approval; merge_ready =
# approved awaiting integration; merging = merge intent persisted, in flight.
STAGES = ("proposed", "implementing", "review_ready", "approval_ready",
          "merge_ready", "merging", "integration_conflict", "done", "cancelled")

# Generic work states (V3 kernel lifecycle): methodology-agnostic. The
# stored STAGES are the v2-compat profile's METHODOLOGY view; the kernel
# state of a ticket is one of these six. Nothing rewrites stored history:
# work_state() maps any historical stage to the generic state, so old
# journals map to the generic model by derivation and replay-equivalence
# is untouched (the fold is unchanged; the state is a view).
WORK_STATES = ("proposed", "active", "done", "held", "blocked", "cancelled")

# Integration recovery attempts before the fleet stops re-dispatching
# resolvers and raises a human decision. Implementation attempts and repair
# allowances are NEVER charged for a recoverable integration conflict; this
# counter is the separate integration-recovery metric (issue #142).
RECOVER_CAP = 3

# Consecutive agent-launch failures after which a ticket's claims pause and
# a visible blocker replaces the claim/attempt loop (issue #140). One retry
# absorbs a transient; the second proves the environment, not the agent, is
# at fault, and every further claim would burn an attempt for nothing.
LAUNCH_LIMIT = 2


@dataclass
class Ticket:
    id: str
    title: str
    role: str
    priority: int
    contract: dict
    contract_digest: str
    priority_class: str = ""
    profile: str = ""                    # declared execution profile
    profile_active: str = ""             # escalated profile ("" = declared)
    escalations: int = 0                 # substantive-failure escalations (bounded)
    escalation_reason: str = ""          # last escalation reason (journalled)
    deps: list = field(default_factory=list)
    status: str = "proposed"
    held: bool = False
    lease_epoch: int = 0
    leased_to: str | None = None
    attempts: int = 0
    repairs: int = 0                       # unsuccessful repair cycles (law-bounded)
    # #158 consecutive attempt-failure chain, DERIVED from the journal
    # (attempt.fail / attempt.chain_clear folds), never a side file:
    # {"count": n, "digest": contract_digest, "reason": str, "at": str}.
    # The bound and the dispatch pause that consume it are Fleet policy
    # (codic_fleet.attloop); Core only records and folds the facts.
    fail_chain: dict = field(default_factory=dict)
    objective: str = ""                    # objective this ticket advances (optional)
    contract_rev: int = 1                  # bumped by a maintainer amendment
    contract_history: list = field(default_factory=list)  # {rev, digest, at, by}
    findings: list = field(default_factory=list)
    commit: str | None = None
    evidence: str | None = None
    pinned_contract: str | None = None
    pinned_law: int | None = None
    model: str | None = None
    provider: str | None = None
    resources: list = field(default_factory=list)
    resource_restore: dict = field(default_factory=dict)  # name -> needs restore
    session: str = ""
    impl_family: str = ""
    impl_model: str | None = None
    scoped_digest: str = ""    # contract digest the architect scoped
    guidance: str = ""         # evidence digest of the implementation plan
    qualification: dict = field(default_factory=dict)  # explicit architect
                                                       # verdict (#179)
    qual_override: dict = field(default_factory=dict)  # maintainer override
    qual_bypass: dict = field(default_factory=dict)    # bounded stage-death
                                                       # escape (#181)
    # Declared-mode advisory scoping accounting (approved plan), DERIVED
    # from the journal only (worker.start scope / attempt.chain_clear /
    # ticket.qualified folds), keyed by FULL contract digest and retained
    # for the ticket's life: {digest: journal_seq}. Consumption survives
    # restarts and A->B->A digest round trips; absence is fail-closed.
    advisory_launches: dict = field(default_factory=dict)
    advisory_retries: dict = field(default_factory=dict)
    advisory_verdicts: dict = field(default_factory=dict)  # {digest: {op_id, seq}}
    impl_worker: str | None = None
    degraded: dict = field(default_factory=dict)
    scope_fail: dict = field(default_factory=dict)
    orphaned: dict = field(default_factory=dict)
    review: dict = field(default_factory=dict)   # accepted review binding
    merge_commit: str | None = None
    lease_deadline: str = ""
    cap_locks: dict = field(default_factory=dict)  # cap name -> claim reservation
    # dynamic write reservations granted during implementation (issue #138):
    # lease-bound path patterns that extend the contract's initial estimate
    # without amending the engineering contract. Effective write scope is
    # contract.files + res_paths.
    res_paths: list = field(default_factory=list)
    quarantined: bool = False
    gate_ok: bool = False                  # deterministic acceptance evidence passed
    acceptance_epoch: int = 0              # lease epoch the evidence applies to
    merge_evidence: str | None = None      # failed integration evidence digest
    merge_verification: dict = field(default_factory=dict)
    # integration recovery state (issue #142): a recoverable conflict or gate
    # failure keeps the accepted implementation and runs its own recovery.
    # Keys: classification, reason, evidence, base (target head), conflict_paths,
    # impl_commit (the accepted implementation to preserve), attempts, resolver,
    # resolve_epoch, resolved, resolution, accepted ({commit, review, evidence}
    # snapshot of the original acceptance before the first resolution).
    integration: dict = field(default_factory=dict)
    checkpoints: list = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    assess_since: str = ""   # #277: when the ticket entered the assessment
                             # pipeline (submit/window result); survives
                             # review->approval->merge stage transitions so
                             # fairness aging measures total wait, not the
                             # last stage hop. "" outside the pipeline.
    created_seq: int = 0

    def projection(self) -> dict:
        return {
            "id": self.id, "title": self.title, "role": self.role,
            "question": self.contract.get("question", ""),
            "acceptance": self.contract.get("acceptance", ""),
            "labels": list(self.contract.get("labels") or []),
            "files": list(self.contract.get("files", [])),
            "reservations": list(self.res_paths),
            "write_scope": effective_scope(self),
            "priority": self.priority, "priority_class": self.priority_class,
            "profile": self.profile, "profile_effective": effective_profile(self),
            "escalations": self.escalations,
            "escalation_reason": self.escalation_reason,
            "status": self.status, "held": self.held,
            "deps": list(self.deps), "lease_epoch": self.lease_epoch,
            "leased_to": self.leased_to, "attempts": self.attempts,
            "repairs": self.repairs, "objective": self.objective,
            "findings": list(self.findings),
            "contract_rev": self.contract_rev,
            "contract_digest": self.contract_digest, "commit": self.commit,
            "evidence": self.evidence, "pinned_contract": self.pinned_contract,
            "pinned_law": self.pinned_law, "lease_deadline": self.lease_deadline,
            "model": self.model, "provider": self.provider,
            "resources": list(self.resources),
            "impl_family": self.impl_family, "review": dict(self.review),
            "impl_model": self.impl_model, "impl_worker": self.impl_worker,
            "model_degraded": dict(self.degraded),
            "scope_fail": dict(self.scope_fail),
            "orphaned_commit": dict(self.orphaned),
            "scoped": self.scoped_digest, "guidance": self.guidance,
            "qualification": dict(self.qualification),
            "qual_override": dict(self.qual_override),
            "qual_bypass": dict(self.qual_bypass),
            "merge_commit": self.merge_commit,
            "quarantined": self.quarantined, "gate_ok": self.gate_ok,
            "acceptance_epoch": self.acceptance_epoch,
            "merge_evidence": self.merge_evidence,
            "merge_verification": dict(self.merge_verification),
            "integration": dict(self.integration),
            "kind": str(self.contract.get("kind", "")),
            "gate_for": str(self.contract.get("gate_for", "")),
            "checkpoints": list(self.checkpoints),
            "created_at": self.created_at, "updated_at": self.updated_at,
        }


@dataclass
class KnowledgeEntry:
    """A curated continuity record (docs/design/knowledge-model.md).

    Six orthogonal axes, deliberately flat: kind, record lifecycle, validation
    standing, authority/provenance, applicability, relationships. Core records
    and enforces who may set what; it never judges engineering truth.
    """
    id: str
    kind: str
    lifecycle: str = "active"          # active | withdrawn | superseded
    standing: str = "asserted"         # asserted | accepted | disputed | refuted
    title: str = ""
    body: str = ""
    scope: str = "project"             # project | objective:<id> | ticket:<id>
    conditions: dict = field(default_factory=dict)   # str -> str, literal
    generalization: str = ""           # mandatory for negative_result
    links: list = field(default_factory=list)        # [{type, target}]
    evidence: list = field(default_factory=list)     # content digests
    # provenance: who says
    asserted_by: dict = field(default_factory=dict)  # {role, id, op_id, at}
    validated_by: list = field(default_factory=list)  # [{standing, by, at, evidence}]
    disputes: list = field(default_factory=list)      # [{by, reason, at, evidence}]
    # session continuity payloads (session_note / checkpoint kinds)
    session: str = ""
    ticket: str = ""
    lease_epoch: int = 0
    sha: str = ""
    artifacts: list = field(default_factory=list)
    verified: dict = field(default_factory=dict)      # {ok, reason, by, at}
    created_at: str = ""
    updated_at: str = ""
    created_seq: int = 0
    updated_seq: int = 0

    def projection(self) -> dict:
        return {"id": self.id, "kind": self.kind, "lifecycle": self.lifecycle,
                "standing": self.standing, "title": self.title,
                "body": self.body, "scope": self.scope,
                "conditions": dict(self.conditions),
                "generalization": self.generalization,
                "links": [dict(l) for l in self.links],
                "evidence": list(self.evidence),
                "asserted_by": dict(self.asserted_by),
                "validated_by": [dict(v) for v in self.validated_by],
                "disputes": [dict(d) for d in self.disputes],
                "session": self.session, "ticket": self.ticket,
                "lease_epoch": self.lease_epoch, "sha": self.sha,
                "artifacts": list(self.artifacts),
                "verified": dict(self.verified),
                "created_at": self.created_at, "updated_at": self.updated_at,
                "created_seq": self.created_seq, "updated_seq": self.updated_seq}


@dataclass
class State:
    tickets: dict = field(default_factory=dict)   # id -> Ticket
    knowledge: dict = field(default_factory=dict)  # entry id -> KnowledgeEntry
    facts: dict = field(default_factory=dict)   # fact id -> recorded fact
    policy_rev: int = 0                         # policy identity in effect
    revocations: list = field(default_factory=list)  # audited revocation acts
    reservations: dict = field(default_factory=dict)  # session -> slot record
    resource_ledger: dict = field(default_factory=dict)  # resource -> lifecycle
    budgets: dict = field(default_factory=dict)  # cap instance key -> spend ledger
    law_rev: int = 0
    law_set: list = field(default_factory=list)   # last applied law summary (audit)
    plan_sig: str = ""                            # last planning trigger (loop guard)
    decisions: dict = field(default_factory=dict)  # id -> journaled human decision
    notifications: dict = field(default_factory=dict)  # key -> recorded intent
    admission: str = "running"
    seq: int = 0
    op_results: dict = field(default_factory=dict)  # op_id -> recorded result

    def get(self, tid: str) -> Ticket | None:
        return self.tickets.get(str(tid))


def deps_satisfied(state: State, deps) -> bool:
    return all(state.tickets.get(str(d)) is not None
               and state.tickets[str(d)].status == "done" for d in deps)


def deps_done(state: State, t: Ticket) -> bool:
    return deps_satisfied(state, t.deps)


def is_ready(state: State, t: Ticket) -> bool:
    """Claimable: proposed, not held, not cancelled, all deps integrated."""
    return (t.status == "proposed" and not t.held and deps_done(state, t))


def is_blocked(state: State, t: Ticket) -> bool:
    return t.status == "proposed" and not t.held and not deps_done(state, t)


def work_state(state: State, t: Ticket) -> str:
    """The generic lifecycle state of a ticket, derived from stored facts.
    Every V2 methodology stage between claim and integration is `active`:
    review/approval/merge are methodology, not kernel states."""
    if t.status == "cancelled":
        return "cancelled"
    if t.status == "done":
        return "done"
    if t.held:
        return "held"
    if t.status == "proposed":
        return "blocked" if is_blocked(state, t) else "proposed"
    return "active"


def stage_view(state: State, t: Ticket, mode: str) -> dict:
    """Derived stage view for display and continuity. A v2-compat project
    sees its methodology stage (the stored stage IS the V2 view). A
    declared project sees the generic state plus a stage derived from
    recorded facts bound to the CURRENT revision: what the facts say has
    actually been done for this work, never a stored assumption."""
    ws = work_state(state, t)
    if mode != "declared":
        return {"state": ws, "stage": t.status}
    stage = ws
    if ws == "active":
        stage = "implementing" if not t.commit else "submitted"
        for f in state.facts.values():
            if f.get("type") != "verdict" or f.get("decision") != "accept":
                continue
            b = f.get("bound") or {}
            if b.get("commit") != (t.commit or "") or \
                    b.get("contract_digest") != t.contract_digest:
                continue          # stale-bound facts never move the view
            if f.get("kind") == "review":
                stage = "reviewed"
            elif f.get("kind") == "approval":
                stage = "approved"
    return {"state": ws, "stage": stage}


def effective_scope(t: Ticket) -> list[str]:
    """The write scope in force: the contract's declared file estimate plus
    dynamic reservations granted during the assignment. Verification and
    contention checks use this; the engineering contract itself never changes
    (issue #138)."""
    out = [str(x) for x in t.contract.get("files", [])]
    for x in t.res_paths:
        if str(x) not in out:
            out.append(str(x))
    return out


def effective_profile(t: Ticket, default: str = "standard") -> str:
    """The profile in force: an escalation override wins over the declared
    profile; the default applies when neither is set (legacy journals)."""
    return t.profile_active or t.profile or default


def rejected_revisions(t: Ticket) -> set[str]:
    """Commits that review or approval explicitly rejected for this ticket.
    The reject reducers leave a `rejected_commit` marker with each decision;
    the set is commit-only because a verdict is about the code - new evidence
    cannot change a CODE-based verdict. An EVIDENCE-based rejection is the
    narrow exception (#252): see `evidence_rebased_resubmit`."""
    return {str(f.get("rejected_commit")) for f in t.findings
            if isinstance(f, dict) and f.get("rejected_commit")}


#: A rejection of the evidence bundle names what it rejected in evidence
#: terms; #252 classifies rejections with this so a code-based verdict
#: ("the handler races the sweeper") keeps the submit door closed while an
#: evidence verdict ("this manifest relabels bundle 40fd...") can be
#: re-bound by submitting a fresh bundle at the same commit.
_EVIDENCE_TERMS = re.compile(
    r"\b(evidence|run[ -]?logs?|manifests?|bundles?|digests?|raw hashes?)\b",
    re.I)

#: #255: the stricter wording accepted when a marker carries no bundle
#: pointer - a pointer-less rejection opens the door only if its findings
#: name the defect in evidence-bundle terms. "raw evidence hashes" is the
#: fleet's phrase (ninox T17); bare "evidence" alone is not enough here.
_LEGACY_EVIDENCE_PHRASES = re.compile(
    r"evidence\s+bundles?|bundles?\s+of\s+evidence|manifests?\b|\brelabel"
    r"|raw\s+(?:evidence\s+)?hashes?\b|\brun[ -]?logs?\b", re.I)


def evidence_rebased_resubmit(t: Ticket, commit: str, evidence: str) -> bool:
    """May rejected revision `commit` be re-submitted with `evidence`?
    #252: only when the newest rejection of this commit was EVIDENCE-BASED
    - its findings reference the rejected bundle (they quote its digest,
    in full or as a prefix, or name it in evidence terms) - and the new
    submission's evidence digest is genuinely new. That re-binds the
    verdict to (commit, new evidence): the review/approval op ids are
    keyed on exactly that triple, so the fresh bundle earns a real
    decision, not the spent duplicate op the #154 door refuses. A
    code-based rejection keeps the door closed. The incident: an
    approver rejected f2b71748 because the acceptance manifest relabeled
    an older bundle; re-running the acceptance chain changed nothing in
    the tree, so the collection finalized the SAME commit with a NEW
    evidence digest - and the door refused the only corrective action
    the finding asked for.

    #255 pointer-less arm: rejections journaled before evidence tagging
    carry no bundle pointer. They open the door only on the strict text
    the fleet's incident shows - findings citing a hex digest (12+ chars,
    the digest display form; short commit shas stay below the bar) or a
    strong evidence phrase (evidence bundle / manifest / relabel / raw
    hashes) - AND a recorded evidence digest to call the new one against
    (the reject reducers leave the rejected submission's digest on the
    ticket), which the submission must differ from. Tagged behavior is
    unchanged."""
    if not evidence.strip():
        return False
    last = next((f for f in reversed(t.findings)
                 if isinstance(f, dict) and f.get("rejected_commit")), None)
    if not last or str(last.get("rejected_commit")) != commit:
        return False    # a later rejection of another revision supersedes it
    old = str(last.get("rejected_evidence") or "")
    if old:
        return old != evidence and _rejection_names_bundle(t, old)
    # #255: pointer-less marker. t.evidence is the rejected submission's
    # bundle: the reject reducers keep it until a newer submission lands.
    recorded = str(t.evidence or "")
    if not recorded or recorded == evidence:
        return False
    for f in t.findings:
        if not isinstance(f, str) or not f.strip():
            continue
        if re.search(r"[0-9a-f]{12,64}", f.lower()):
            return True
        if _LEGACY_EVIDENCE_PHRASES.search(f):
            return True
    return False


def _rejection_names_bundle(t: Ticket, old: str) -> bool:
    """The #252 tagged arm: findings referencing the rejected bundle by
    digest (full or prefix) or in evidence terms."""
    for f in t.findings:
        if not isinstance(f, str) or not f.strip():
            continue
        cited = re.findall(r"[0-9a-f]{8,64}", f.lower())
        if any(tok.startswith(old) or old.startswith(tok) for tok in cited):
            return True
        if _EVIDENCE_TERMS.search(f):
            return True
    return False


def _apply_escalation(t: "Ticket", p: dict) -> None:
    """Apply the controller-computed escalation embedded in a substantive
    failure event (review reject, approval reject, substantive attempt
    failure). The bound check already happened at record time; replay just
    applies the journalled transition."""
    esc = p.get("escalation") or {}
    if not esc:
        return
    t.profile_active = str(esc.get("to") or "")
    t.escalations += 1
    t.escalation_reason = f"{esc.get('cause', '')}: {esc.get('reason', '')}"[:400]


def _release(state: "State", t: "Ticket", *, restored: bool = False) -> None:
    """Free the worker slot held by a ticket's current assignment and release
    the external resources it held. A resource that needs restoration is not
    freed: it enters draining (still fenced, capacity held) until the runner
    verifies safe restoration; a resource with no restoration frees now.
    ``restored=True`` means an independent supervisor already verified
    restoration, so the resource is freed and its automatic drain lifted."""
    if t.session:
        r = state.reservations.pop(t.session, None)
        held = list((r or {}).get("resources", [])) or list(t.resources)
        for name in held:
            e = state.resource_ledger.get(name)
            if not e:
                continue
            e["holders"].pop(t.session, None)
            if not e["holders"] and e.get("phase") != resources.QUARANTINED:
                if restored:
                    e["phase"] = resources.FREE
                    e["sup"] = None
                    e["deadline"] = ""
                elif t.resource_restore.get(name):
                    e["phase"] = resources.DRAINING
                    e["sup"] = None
                    e["deadline"] = ""
                else:
                    e["phase"] = resources.FREE
                    e["sup"] = None
                    e["deadline"] = ""
        t.session = ""
    # cap reservations follow the claim lifecycle exactly: when the
    # assignment ends by any transition, its reservations free.
    if getattr(t, "cap_locks", None):
        budgets.release(state.budgets, t.cap_locks)
        t.cap_locks = {}
    _drop_window_queue(state, t.id)
    t.assess_since = ""   # #277: leaving an assignment leaves the pipeline


def _drop_window_queue(state: "State", tid) -> None:
    """#277: a ticket whose lease ended (released, failed, expired,
    requeued, submitted) can no longer wait for a window: its durable
    queue places die with the lease generation that requested them."""
    for e in state.resource_ledger.values():
        q = e.get("window_queue") or []
        if q:
            e["window_queue"] = [x for x in q
                                 if str(x.get("ticket")) != str(tid)]


def _amend(state: "State", t: "Ticket", contract: dict, digest: str, rev: int,
           deps, priority, priority_class, by: str, at: str,
           profile=None, procedural=False) -> None:
    """Apply a contract amendment. Only a contract or dependency change
    invalidates bound verdicts and fences active work; a priority-only change
    is prospective and non-preemptive. A profile change is prospective too:
    it replaces the declared profile for future stages and clears any
    escalation override, never fencing active work by itself.

    #269: a procedural amendment is one the controller verified leaves the
    SUBSTANTIVE core (acceptance, scope, role, kind, gate definition,
    resource requirements, deps) byte-identical - a clarification of
    guidance only. It updates the contract text and revision without
    invalidating verdicts, without fencing the active lease, and with the
    digest-keyed qualification re-bound to the new digest."""
    old_digest = t.contract_digest
    old_deps = list(t.deps)
    # #210: resources and the device obligation are NOT in the digest
    # (identity stays question/acceptance/files/role), so an amendment
    # that only declares a device re-hashed to the same digest and
    # invalidated nothing: the ticket kept its lane-less lease and the
    # operator's `--resource <lane>` was a silent no-op. A change in the
    # execution requirements fences and requeues exactly like a content
    # change - the next claim reserves the lane.
    old_res = sorted(str(r) for r in (t.contract.get("resources") or []))
    old_dev = bool(t.contract.get("requires_device"))
    old_eo = bool(t.contract.get("evidence_only"))
    invalidate = (digest != old_digest
                  or (deps is not None and list(deps) != old_deps)) and not procedural
    t.contract = contract
    t.contract_digest = digest
    t.contract_rev = int(rev)
    if deps is not None:
        t.deps = list(deps)
    if priority is not None:
        t.priority = int(priority)
    if priority_class is not None:
        t.priority_class = str(priority_class)
    if profile is not None:
        t.profile = str(profile)
        t.profile_active = ""
    t.contract_history.append({"rev": int(rev), "digest": digest, "at": at, "by": by})
    if procedural and digest != old_digest:
        # #269: the qualification (and any maintainer override or recorded
        # bypass) was written against the old digest but judges the same
        # substance, so it re-binds instead of dying. Evidence integrity is
        # untouched: verdicts bound to COMMITS (reviews, rejected-commit
        # pointers) are verdict state, not qualification state, and a
        # procedural amend never clears or re-binds them.
        for attr in ("qualification", "qual_override", "qual_bypass"):
            rec = getattr(t, attr, None)
            if isinstance(rec, dict) and rec.get("digest") == old_digest:
                rec["digest"] = digest
    req_exec = not procedural and (
        sorted(str(r) for r in (contract.get("resources") or [])) != old_res
        or bool(contract.get("requires_device")) != old_dev
        # #242: the verification-only obligation is an execution requirement
        # too. An accepted zero-diff verdict must not survive silently under
        # a retracted flag: the flip fences, invalidates the verdict and
        # requeues, exactly like the #210 device-obligation change.
        or bool(contract.get("evidence_only")) != old_eo)
    if invalidate or req_exec:
        t.review = {}
        # #247: the rejected-commit pointers ARE verdict state - the submit
        # dedup refuses work purely because of them. A digest/dependency
        # amendment invalidates verdicts recorded under the old contract
        # (the review reruns against the new one and re-binds), so the
        # pointers must die with the verdicts they derive from; otherwise a
        # rejection of a ruling-invalidated shape deadlocks every future
        # attempt on the same sha (fleet T17, revision 9308a701).
        t.findings = [x for x in t.findings
                      if not (isinstance(x, dict)
                              and x.get("rejected_commit"))]
        if t.status in ("implementing", "review_ready", "approval_ready",
                        "merge_ready", "merging"):
            t.status = "proposed"
            t.lease_epoch += 1    # fence any in-flight worker on the old contract
            t.leased_to = None
            t.lease_deadline = ""
            t.model = t.provider = None
            t.resources = []
            _release(state, t)
    t.updated_at = at


def apply(state: State, ev: Event) -> State:
    """Apply one event. Assumes the controller already validated the
    transition; the reducer records the effect deterministically."""
    p = ev.payload
    at = ev.at
    if ev.type == "ticket.add":
        cid = str(ev.ticket)
        c = p["contract"]
        state.tickets[cid] = Ticket(
            id=cid, title=p["title"], role=p["role"], priority=int(p.get("priority", 0)),
            priority_class=str(p.get("priority_class", "")),
            profile=str(p.get("profile") or ""),
            contract=c, contract_digest=contracts.digest(c), deps=list(p.get("deps", [])),
            objective=str(p.get("objective", "")),
            status="proposed", created_at=at, updated_at=at, created_seq=ev.seq)
    elif ev.type == "ticket.claim":
        t = state.tickets[str(ev.ticket)]
        t.status = "implementing"
        t.lease_epoch = int(p["lease_epoch"])
        t.leased_to = p["worker"]
        t.pinned_contract = p["contract_digest"]
        t.pinned_law = int(p["law_rev"])
        t.lease_deadline = p.get("lease_deadline", "")
        t.model = p.get("model")
        t.provider = p.get("provider")
        t.resources = list(p.get("resources", []))
        t.resource_restore = dict(p.get("resource_restore", {}))
        t.impl_family = p.get("family", "") or ""
        t.impl_model = p.get("model")
        t.session = p.get("session", "")
        t.cap_locks = dict(p.get("cap_locks") or {})
        if t.cap_locks:
            budgets.reserve(state.budgets, t.cap_locks, t.id)
        for name in p.get("drains", []) or []:
            if (state.resource_ledger.get(name) or {}).get("drained"):
                continue    # #276: never claim a drain already in force
            resources.mark_drained(state.resource_ledger, name,
                                   by=str(t.id), reason=p.get("drain_reason")
                                   or f"window {t.id}")
        if t.session:
            state.reservations[t.session] = {
                # #173: the slot is counted against the pool the claim was
                # ADMITTED to (the implement stage), not the ticket's role;
                # admission and accounting must agree or the limit is
                # enforced against one pool and spent from another.
                "role": p.get("charge_role") or t.role,
                "model": t.model, "provider": t.provider,
                "resources": list(t.resources), "ticket": t.id,
                "kind": p.get("kind", "implement"),
                # #210: worker.end reads the reservation's restore map;
                # without it a claim-held device freed straight to free
                # and the restore/health hooks never ran
                "restore": dict(p.get("resource_restore", {}))}
            resources.reserve(state.resource_ledger, t.resources, t.session, t.id)
        t.attempts += 1
        t.updated_at = at
    elif ev.type == "ticket.heartbeat":
        t = state.tickets[str(ev.ticket)]
        if t.status == "implementing" and t.lease_epoch == int(p["lease_epoch"]):
            t.lease_deadline = p["deadline"]
            t.updated_at = at
    elif ev.type == "ticket.checkpoint":
        t = state.tickets[str(ev.ticket)]
        if t.status == "implementing" and t.lease_epoch == int(p["lease_epoch"]):
            t.checkpoints.append({"at": at, "worker": p["worker"], "note": p["note"]})
            t.updated_at = at
            # Phase 5 checkpoint unification: the knowledge layer is the
            # single authoritative recoverable work state. A V2
            # ticket.checkpoint folds into it here, so recovery reads one
            # place (context bundles) and there are no competing sources.
            e = KnowledgeEntry(id=f"ckpt-{ev.seq:010d}", kind="checkpoint",
                               title="checkpoint", body=str(p["note"]),
                               scope=f"ticket:{ev.ticket}",
                               session=str(p["worker"]),
                               ticket=str(ev.ticket),
                               lease_epoch=int(p["lease_epoch"]),
                               asserted_by={"role": "implementer",
                                            "id": str(p["worker"]),
                                            "op_id": ev.op_id, "at": at})
            e.created_at = e.updated_at = at
            e.created_seq = e.updated_seq = ev.seq
            state.knowledge[e.id] = e
    elif ev.type == "ticket.quarantine":
        t = state.tickets[str(ev.ticket)]
        t.quarantined = True
        t.held = True
        t.leased_to = None
        _drop_window_queue(state, t.id)   # #277: fenced attempts cannot wait
        t.findings.append({"quarantine": p["reason"], "at": at})
        t.updated_at = at
    elif ev.type == "ticket.submit":
        t = state.tickets[str(ev.ticket)]
        t.status = "review_ready"
        t.fail_chain = {}   # a productive attempt ends any #158 chain
        t.commit = p["commit"]
        t.evidence = p["evidence"]
        t.impl_worker = p["worker"]
        t.leased_to = None
        t.lease_deadline = ""
        t.model = t.provider = None
        t.resources = []
        _release(state, t)
        t.assess_since = at   # #277: assessment pipeline entry
        t.updated_at = at
    elif ev.type == "ticket.scoped":
        t = state.tickets[str(ev.ticket)]
        t.scoped_digest = str(p["contract_digest"])
        if p.get("guidance"):
            t.guidance = str(p["guidance"])
        t.scope_fail = {}     # a fresh success ends the failure narrative
        t.updated_at = at
    elif ev.type == "ticket.qualified":
        t = state.tickets[str(ev.ticket)]
        t.qualification = {"by": str(p["by"]), "digest": str(p["contract_digest"]),
                           "outcome": str(p["outcome"]),
                           "reason": str(p.get("reason", "")),
                           "revision": str(p.get("source_revision", "")),
                           "at": at}
        if p.get("blocked_by"):
            # #244: the architect names its blocker STRUCTURALLY. Blockers
            # live on the qualification, NOT in ticket deps: declared
            # prerequisites must never be erased by an architect verdict,
            # and each re-qualification replaces its own blockers cleanly.
            # deps_done for re-qualification reads both sets.
            t.qualification["blockers"] = list(dict.fromkeys(
                str(d) for d in p["blocked_by"]
                if str(d) and str(d) != t.id))
        t.scoped_digest = str(p["contract_digest"])   # display compat
        # Declared-mode advisory settlement identity (approved plan):
        # the exact qualify op that produced this verdict, per digest.
        # Settlement matches this op id, never timestamps.
        t.advisory_verdicts = {
            **(t.advisory_verdicts or {}),
            str(p["contract_digest"]): {"op_id": ev.op_id, "seq": ev.seq}}
        if p.get("guidance"):
            t.guidance = str(p["guidance"])
        t.scope_fail = {}
        t.updated_at = at
    elif ev.type == "ticket.qual_override":
        t = state.tickets[str(ev.ticket)]
        t.qual_override = {"by": str(p["by"]), "digest": str(p["contract_digest"]),
                           "reason": str(p["reason"]), "at": at}
        t.updated_at = at
    elif ev.type == "ticket.qual_bypass":
        t = state.tickets[str(ev.ticket)]
        t.qual_bypass = {"by": str(p["by"]), "digest": str(p["contract_digest"]),
                         "reason": str(p["reason"]), "count": int(p["count"]),
                         "at": at}
        t.updated_at = at
    elif ev.type == "model.degraded":
        t = state.tickets[str(ev.ticket)]
        t.degraded = {"session": p["session"], "model": p["model"],
                      "requested": p["requested"], "effective": p["effective"]}
        t.updated_at = at
    elif ev.type == "scope.launch_failed":
        t = state.tickets[str(ev.ticket)]
        t.scope_fail = {"session": p["session"], "model": p["model"],
                        "reason": p["reason"]}
        t.updated_at = at
    elif ev.type == "work.orphaned":
        t = state.tickets[str(ev.ticket)]
        t.orphaned = {"lease_epoch": int(p["lease_epoch"]),
                      "commit": str(p["commit"]), "cwd": str(p.get("cwd", "")),
                      "reason": str(p.get("reason", ""))}
        t.updated_at = at
    elif ev.type == "verdict.record":
        t = state.tickets[str(ev.ticket)]
        if p["decision"] == "accept":
            t.status = "approval_ready"
            t.review = {"commit": p["review_of"], "contract": p["contract_digest"],
                        "evidence": p.get("evidence_digest", ""),
                        "family": p.get("family", ""), "model": p.get("model", ""),
                        "reviewer": p["reviewer"]}
        else:
            t.status = "proposed"
            t.repairs += 1
            # #252: the marker records the bundle the verdict was bound to,
            # so the submit door can recognise a fresh-bundle resubmission.
            t.findings = list(p.get("findings", [])) + [
                {"rejected_commit": t.commit,
                 "rejected_evidence": str(p.get("evidence_digest") or "")}]
            t.lease_epoch += 1        # fence the rejected attempt
            t.leased_to = None
            t.lease_deadline = ""
            t.model = t.provider = None
            t.resources = []
            _release(state, t)
            _apply_escalation(t, p)
        t.updated_at = at
    elif ev.type == "ticket.acceptance_evidence":
        t = state.tickets[str(ev.ticket)]
        t.evidence = p["evidence"]
        t.commit = str(p.get("commit") or "")
        t.gate_ok = bool(p.get("ok"))
        t.acceptance_epoch = int(p.get("lease_epoch") or 0)
        if "restored" in p:
            if p["restored"]:
                for name in p.get("drains", []) or []:
                    resources.undrain(state.resource_ledger, name, by=str(t.id))
            _release(state, t, restored=bool(p["restored"]))
        t.updated_at = at
    elif ev.type == "ticket.acceptance":
        t = state.tickets[str(ev.ticket)]
        if p["decision"] == "accept":
            t.status = "done"
            t.commit = str(p.get("commit") or t.commit or "")
            t.merge_commit = t.commit
            t.evidence = p["evidence"]
            t.review = {"decision": "accept", "commit": t.commit,
                        "evidence": p["evidence"], "gate_for": t.contract.get("gate_for", ""),
                        "scope_digest": p.get("scope_digest", "")}
        else:
            t.status = "cancelled"
            t.findings = list(t.findings) + [{"acceptance_rejected": p["reason"],
                                              "stale": bool(p.get("stale"))}]
            t.evidence = p["evidence"]
        t.leased_to = None
        t.lease_deadline = ""
        t.model = t.provider = None
        t.resources = []
        _release(state, t)
        t.updated_at = at
    elif ev.type == "ticket.approve":
        t = state.tickets[str(ev.ticket)]
        if p["decision"] == "accept":
            t.status = "merge_ready"
        else:
            t.status = "proposed"
            t.repairs += 1
            # #252: the marker records the bundle the verdict was bound to,
            # so the submit door can recognise a fresh-bundle resubmission.
            t.findings = list(p.get("findings", [])) + [
                {"rejected_commit": t.commit,
                 "rejected_evidence": str(p.get("evidence_digest") or "")}]
            t.lease_epoch += 1
            t.leased_to = None
            t.lease_deadline = ""
            t.model = t.provider = None
            t.resources = []
            t.review = {}
            _release(state, t)
            _apply_escalation(t, p)
        t.updated_at = at
    elif ev.type == "ticket.merge_start":
        t = state.tickets[str(ev.ticket)]
        t.status = "merging"
        t.merge_verification = {}
        t.updated_at = at
    elif ev.type == "ticket.merge_verified":
        t = state.tickets[str(ev.ticket)]
        t.merge_verification = {"commit": p["commit"],
                                "merge_commit": p["merge_commit"],
                                "base": p["base"],
                                "evidence": p["evidence"]}
        t.updated_at = at
    elif ev.type == "ticket.merge_complete":
        t = state.tickets[str(ev.ticket)]
        t.status = "done"
        t.merge_commit = p["merge_commit"]
        t.merge_evidence = None
        t.assess_since = ""   # #277: pipeline exit
        t.updated_at = at
    elif ev.type == "ticket.merge_fail":
        t = state.tickets[str(ev.ticket)]
        t.status = "proposed"
        t.assess_since = ""   # #277: pipeline exit (rework)
        t.repairs += 1
        t.merge_evidence = p.get("evidence") or None
        t.merge_verification = {}
        t.findings = list(t.findings) + [{"merge_failure": p["reason"],
                                          "evidence": t.merge_evidence,
                                          "rejected_commit": t.commit}]
        t.lease_epoch += 1
        t.review = {}
        t.updated_at = at
    elif ev.type == "ticket.integration_conflict":
        # Issue #142: integration failed recoverably (merge conflict or gate
        # red on the candidate). The accepted implementation and its review
        # history survive; recovery runs in its own stage with its own
        # counters - no implementation attempt, no repair charged.
        t = state.tickets[str(ev.ticket)]
        prev = dict(t.integration or {})
        impl = prev.get("impl_commit") or t.commit
        accepted = prev.get("accepted") or {"commit": t.commit,
                                            "review": dict(t.review),
                                            "evidence": t.evidence}
        if prev.get("resolved"):
            # a resolution is being reworked: restore the accepted tip so the
            # next cycle always starts from reviewed engineering, and drop the
            # unreviewed resolution binding
            t.commit = impl
            t.evidence = accepted.get("evidence") or t.evidence
            t.review = dict(accepted.get("review") or {})
        t.status = "integration_conflict"
        t.merge_verification = {}
        t.integration = {
            "classification": str(p.get("classification") or "conflict"),
            "reason": str(p.get("reason") or ""),
            "evidence": p.get("evidence") or "",
            "base": str(p.get("base") or ""),
            "conflict_paths": list(p.get("conflict_paths") or []),
            "impl_commit": impl,
            "accepted": accepted,
            "attempts": int(prev.get("attempts") or 0) + 1,
            "resolver": None,
            "resolved": False,
            "resolve_epoch": int(prev.get("resolve_epoch") or t.lease_epoch),
        }
        t.findings = list(t.findings) + [
            {"integration_failure": str(p.get("reason") or ""),
             "classification": t.integration["classification"],
             "evidence": t.integration["evidence"] or None,
             "commit": t.integration["impl_commit"]}]
        t.updated_at = at
    elif ev.type == "ticket.recover_claim":
        t = state.tickets[str(ev.ticket)]
        if t.status == "integration_conflict":
            t.integration = {**(t.integration or {}),
                             "resolver": str(p["integrator"]),
                             "resolve_epoch": int(p["resolve_epoch"])}
            if p.get("base"):
                t.integration["recover_base"] = str(p["base"])
        t.updated_at = at
    elif ev.type == "ticket.resolution_submit":
        t = state.tickets[str(ev.ticket)]
        t.commit = str(p["commit"])
        t.evidence = str(p["evidence"])
        # #243: the resolution's authorship is durable provenance: which
        # model/identity authored the delta, and whether it was substantive.
        # Keys are added ONLY when the payload carries them: a pre-#243
        # journal must replay with byte-identical integration state.
        upd = {"resolved": True, "resolution": str(p["commit"])}
        if "model" in p:
            upd["delta_model"] = str(p.get("model") or "")
        if "delta_family" in p:
            upd["delta_family"] = str(p.get("delta_family") or "")
        if "substantive" in p:
            upd["substantive"] = bool(p["substantive"])
        t.integration = {**(t.integration or {}), **upd}
        # The resolved tree is a NEW tree, so it normally re-enters review
        # for the focused delta round and the old verdict is dropped.
        # Mechanical-only deltas under [pairing] scope =
        # "implementation+deltas" carry the prior verdict forward (the
        # maintainer ruling): the controller computed `review_status` from
        # the whitespace-insensitive diff; the approval step still binds
        # freshly to the resolution commit.
        status = str(p.get("review_status") or "review_ready")
        t.status = status
        t.assess_since = at   # #277: re-enters the assessment pipeline
        if status == "review_ready":
            t.review = {}          # the resolved tree earns a fresh verdict
        # approval_ready (mechanical carry): t.review stays as the accepted
        # verdict on the implementation commit; Controller.approve admits it
        # through the mechanical carve-out and rebinds the approval itself.
        t.updated_at = at
    elif ev.type == "ticket.integration_escalate":
        # The resolver proved the conflict is not mechanical: the affected
        # work returns to implementation as a substantive engineering
        # finding (this is the one charged transition of the recovery path).
        t = state.tickets[str(ev.ticket)]
        t.status = "proposed"
        t.repairs += 1
        t.review = {}
        t.integration = {**(t.integration or {}), "resolver": None,
                         "resolved": False}
        t.lease_epoch += 1
        t.findings = list(t.findings) + [
            {"integration_defect": str(p.get("reason") or ""),
             "escalated_by": str(p.get("integrator") or ""),
             "commit": t.commit}]
        t.updated_at = at
    elif ev.type == "ticket.requeue":
        t = state.tickets[str(ev.ticket)]
        t.status = "proposed"
        t.lease_epoch += 1
        t.leased_to = None
        t.lease_deadline = ""
        t.model = t.provider = None
        t.resources = []
        t.review = {}   # any accepted verdict is invalidated by a new attempt
        _release(state, t)
        t.updated_at = at
    elif ev.type == "ticket.hold":
        state.tickets[str(ev.ticket)].held = True
        state.tickets[str(ev.ticket)].updated_at = at
    elif ev.type == "ticket.resume":
        t = state.tickets[str(ev.ticket)]
        t.held = False
        t.quarantined = False   # maintainer resolved the quarantine
        t.updated_at = at
    elif ev.type == "ticket.producer_clear":
        t = state.tickets[str(ev.ticket)]
        # #232: drop the producer lineage - the stale commit and the
        # rejected_commit pointer the #175 divergence gate reads. Textual
        # findings stay; only the mechanical pointer goes.
        t.commit = ""
        t.findings = [x for x in t.findings
                      if not (isinstance(x, dict) and "rejected_commit" in x)]
        t.updated_at = at
    elif ev.type == "ticket.amend":
        t = state.tickets[str(ev.ticket)]
        _amend(state, t, p["contract"], p["contract_digest"], int(p["contract_rev"]),
               p.get("deps"), p.get("priority"), p.get("priority_class"),
               p.get("by", ""), at, p.get("profile"),
               procedural=bool(p.get("procedural")))
    elif ev.type == "ticket.priority":
        t = state.tickets[str(ev.ticket)]
        t.priority = int(p["priority"])
        if "priority_class" in p:
            t.priority_class = str(p.get("priority_class") or "")
        t.updated_at = at
    elif ev.type == "ticket.profile":
        t = state.tickets[str(ev.ticket)]
        t.profile = str(p["profile"])
        t.profile_active = ""   # a maintainer declaration supersedes escalation
        t.updated_at = at
    elif ev.type == "ticket.cancel":
        t = state.tickets[str(ev.ticket)]
        t.status = "cancelled"
        t.leased_to = None
        t.assess_since = ""
        _drop_window_queue(state, t.id)   # #277
        t.updated_at = at
    elif ev.type == "attempt.chain_clear":
        # maintainer re-arm: retry the unchanged contract (#158 "attempts
        # clear"). The chain restarts at the next failure.
        t = state.tickets[str(ev.ticket)]
        t.fail_chain = {}
        # Declared-mode advisory retry authorization (approved plan):
        # positive, durable, per current full digest as of this fold.
        t.advisory_retries = {**(t.advisory_retries or {}),
                              t.contract_digest: ev.seq}
    elif ev.type == "attempt.fail":
        t = state.tickets[str(ev.ticket)]
        t.status = "proposed"
        t.repairs += 1
        # #158/#169: chain every attempt failure per contract digest,
        # derived from the journal itself. A productive submission or a
        # maintainer clear resets the chain; an amendment changes the digest
        # and the next bump restarts at 1.
        # #293: a session-model-mismatch fence is a launcher startup
        # race (infra), not ticket work-product failure: it records the
        # attempt above but must not charge the consecutive-failure
        # chain that pauses dispatch behind dec-attempt_loop.
        prev = t.fail_chain or {}
        if not str(p.get("reason", "")).startswith(
                "protocol failure: session model mismatch"):
            count = (int(prev.get("count") or 0) + 1
                     if prev.get("digest") == t.contract_digest else 1)
            t.fail_chain = {"count": count, "digest": t.contract_digest,
                            "reason": str(p.get("reason", ""))[:400], "at": at}
        # #169: this counter also bounds attempts (max_attempts law), so
        # infrastructure losses must increment it. What must NOT follow is
        # the rework narrative in the implementer prompt: the prompt now
        # renders only after an ENGINEERING rejection (see
        # agent_worker._build_impl_prompt), never from a quarantine note.
        t.lease_epoch += 1
        t.leased_to = None
        t.lease_deadline = ""
        t.model = t.provider = None
        t.resources = []
        _release(state, t)
        _apply_escalation(t, p)
        t.updated_at = at
    elif ev.type == "lease.expire":
        t = state.tickets[str(ev.ticket)]
        if t.status == "implementing" and t.lease_epoch == int(p["lease_epoch"]):
            t.status = "proposed"
            t.lease_epoch += 1
            t.leased_to = None
            t.lease_deadline = ""
            t.model = t.provider = None
            t.resources = []
            _release(state, t)
            t.updated_at = at
    elif ev.type == "ticket.lease_reclaim":
        t = state.tickets[str(ev.ticket)]
        # #227: re-attach the CURRENT attempt's lease onto a zombie
        # (implementing + lease None + unfenced). quarantine fenced the
        # lease and resume lifted only the fence; with a live pane the
        # liveness sweep cannot expire what no longer exists, and _fence
        # refused every finalize of the attempt forever. The controller
        # build pinned this to the same epoch and the ticket's own pane
        # session before the event was accepted.
        t.leased_to = str(p["worker"])
        t.lease_deadline = str(p.get("deadline") or t.lease_deadline)
        t.updated_at = at
    elif ev.type == "worker.start":
        state.reservations[p["session"]] = {
            "role": p["role"], "model": p.get("model"), "provider": p.get("provider"),
            "resources": list(p.get("resources", [])), "ticket": str(ev.ticket),
            "kind": p["kind"], "restore": dict(p.get("resource_restore", {}))}
        # Declared-mode advisory accounting (approved plan): a scope
        # launch consumes the automatic attempt for the ticket's digest
        # as of this fold. Attribution by fold-time digest means a
        # claim/amend racing the reservation can never debit the
        # candidate digest the scheduler selected.
        if p.get("kind") == "scope":
            _wt = state.tickets.get(str(ev.ticket))
            if _wt is not None:
                _wt.advisory_launches = {
                    **(_wt.advisory_launches or {}),
                    _wt.contract_digest: ev.seq}
        resources.reserve(state.resource_ledger, p.get("resources", []),
                          p["session"], str(ev.ticket))
    elif ev.type == "worker.end":
        r = state.reservations.pop(p["session"], None)
        if r:
            for name in r.get("resources", []) or []:
                e = state.resource_ledger.get(name)
                if not e:
                    continue
                e["holders"].pop(p["session"], None)
                if not e["holders"] and e.get("phase") != resources.QUARANTINED:
                    if (r.get("restore") or {}).get(name):
                        e["phase"] = resources.DRAINING
                        e["sup"] = None
                        e["deadline"] = ""
                    else:
                        e["phase"] = resources.FREE
                        e["sup"] = None
                        e["deadline"] = ""
    elif ev.type == "ticket.window_complete":
        t = state.tickets[str(ev.ticket)]
        t.status = "review_ready"
        t.commit = p["commit"]
        t.evidence = p["evidence"]
        t.impl_worker = p["worker"]
        t.leased_to = None
        t.lease_deadline = ""
        t.model = t.provider = None
        for name in p.get("drains", []) or []:
            resources.undrain(state.resource_ledger, name, by=str(t.id))
        _release(state, t, restored=True)
        t.resources = []
        t.assess_since = at   # #277: assessment pipeline entry
        t.updated_at = at
    elif ev.type == "ticket.window_fail":
        t = state.tickets[str(ev.ticket)]
        # A window runs exactly once; the failure is a result, not a loss.
        # It lands review_ready with its captured output so an independent
        # reviewer - not the retry loop - decides what the outcome means.
        t.status = "review_ready"
        if p.get("evidence"):
            t.evidence = p["evidence"]
        if p.get("commit"):
            t.commit = str(p["commit"])
        t.repairs += 1
        t.findings = list(t.findings) + [{"window_failure": p["reason"],
                                          "phase": str(p.get("phase", "")),
                                          "at": at}]
        t.lease_epoch += 1
        t.review = {}
        t.leased_to = None
        t.lease_deadline = ""
        t.model = t.provider = None
        if p.get("restored"):
            for name in p.get("drains", []) or []:
                resources.undrain(state.resource_ledger, name, by=str(t.id))
            _release(state, t, restored=True)
        else:
            _release(state, t, restored=False)
        t.resources = []
        t.assess_since = at   # #277: assessment pipeline entry
        t.updated_at = at
    elif ev.type == "ticket.scope_grant":
        t = state.tickets[str(ev.ticket)]
        cur = list(t.res_paths)
        for x in p.get("add", []):
            if str(x) not in cur:
                cur.append(str(x))
        drops = {str(x) for x in p.get("drop", [])}
        t.res_paths = [x for x in cur if x not in drops]
        t.updated_at = at
    elif ev.type == "budget.spend":
        budgets.spend(state.budgets, str(p["key"]), float(p.get("usd", 0)),
                      int(p.get("tokens", 0)),
                      p.get("report_usd"), p.get("report_tokens"))
    elif ev.type == "resource.acquire":
        e = resources.entry(state.resource_ledger, p["resource"])
        e["phase"] = resources.ACQUIRING
        e["sup"] = p["session"]
        e["deadline"] = p["deadline"]
        e["reason"] = ""
        # #210: acquisition round counter. The supervisor name is fixed
        # per resource+phase (sup-<name>-acq), so reconcile's result ops
        # deduped against the PREVIOUS round's op id: the second holder
        # of a resource never reached ready and got quarantined.
        e["gen"] = int(e.get("gen", 0)) + 1
    elif ev.type == "resource.ready":
        e = resources.entry(state.resource_ledger, p["resource"])
        e["phase"] = resources.READY
        e["sup"] = None
        e["deadline"] = ""
    elif ev.type == "resource.busy":
        # #210 addendum: hook exit 6 - a payload window owns the device.
        # Back off for retry: acquisition returns to free (the acquire
        # pass re-runs when the lock drops); restoration keeps draining
        # with the supervisor cleared (the release pass relaunches).
        e = resources.entry(state.resource_ledger, p["resource"])
        e["reason"] = p.get("reason", "")
        if e["phase"] == resources.ACQUIRING:
            e["phase"] = resources.FREE
            e["sup"] = None
            e["deadline"] = ""
        else:
            # keep the deadline: the busy retry is bounded by the drain's
            # original recovery deadline, not reset by each relaunch
            e["sup"] = ""
    elif ev.type == "resource.release":
        e = resources.entry(state.resource_ledger, p["resource"])
        e["holders"].pop(p["session"], None)
        if not e["holders"]:
            if p.get("deadline"):
                e["phase"] = resources.DRAINING
                e["sup"] = p.get("sup") or p["session"]
                e["deadline"] = p["deadline"]
                e["gen"] = int(e.get("gen", 0)) + 1   # #210, see acquire
            elif p.get("drain"):
                # #225: fence abort of an opened-but-unrun window. The
                # reconciler's verdict is that restoration is REQUIRED (the
                # pre-exec hook already raised the device-side window
                # marker) while no supervisor is attached: drain now, let
                # the restore/health pass run the hooks and free only on a
                # verified result. Mirrors the worker.end drain branch.
                e["phase"] = resources.DRAINING
                e["sup"] = None
                e["deadline"] = ""
            else:
                e["phase"] = resources.FREE
                e["sup"] = None
                e["deadline"] = ""
    elif ev.type == "resource.restore":
        e = resources.entry(state.resource_ledger, p["resource"])
        e["phase"] = resources.DRAINING
        e["sup"] = p["session"]
        e["deadline"] = p["deadline"]
        e["gen"] = int(e.get("gen", 0)) + 1   # #210, see acquire
    elif ev.type == "resource.free":
        e = resources.entry(state.resource_ledger, p["resource"])
        e["phase"] = resources.FREE
        e["holders"] = {}
        e["sup"] = None
        e["deadline"] = ""
        e["verify"] = False
        # #289: verified restoration is the endpoint for any window
        # records still listed (holders removed by window_fail/_release
        # or by this free): retire the RECORDS so a queued ticket
        # cannot acquire under an orphan and the orphaned ticket is
        # not locked out of reopening by its own stale entry.
        # #290: their marked drains are NOT lifted here. Pre-RC17
        # journals emitted later window.open events with drains
        # omitted precisely because these providers were still drained
        # in live state; lifting at free would make RC17+ replay drop
        # drain protection for a still-active window. Drains stay
        # drained and listed (fail-closed) until the owner's
        # reopen+close moves them through the normal deferred lift,
        # a maintainer resumes the drain target, or replay
        # reconstruction below re-marks them for an active window.
        if e.get("windows"):
            e["windows"] = {}
        # #276: this is the verified-restoration endpoint; lift the drains
        # a closed execution window deferred until the lane is provably clean.
        for dname in list(e.get("drain_lift") or []):
            if (state.resource_ledger.get(dname) or {}).get("drain_auto"):
                resources.undrain(state.resource_ledger, dname, by=None)
        e["drain_lift"] = []
        if p.get("resume"):
            e["drained"] = False
            e["drain_by"] = ""
            e["drain_reason"] = ""
            e["drain_auto"] = False
    elif ev.type == "resource.quarantine":
        e = resources.entry(state.resource_ledger, p["resource"])
        e["phase"] = resources.QUARANTINED
        e["reason"] = p["reason"]
        e["sup"] = None
        e["deadline"] = ""
    elif ev.type == "resource.recover":
        e = resources.entry(state.resource_ledger, p["resource"])
        e["phase"] = resources.DRAINING
        e["sup"] = p["session"]
        e["deadline"] = p["deadline"]
        e["verify"] = True
        # #279: a recovery attempt is a new round (#210), exactly like
        # acquire/restore. Without the bump the reconciler's quarantine
        # op id (scoped by gen) deduped the second failed round against
        # the first and the resource wedged in draining forever.
        e["gen"] = int(e.get("gen", 0)) + 1
    elif ev.type == "resource.verify":
        e = resources.entry(state.resource_ledger, p["resource"])
        e["phase"] = resources.DRAINING
        e["sup"] = p["session"]
        e["deadline"] = p["deadline"]
        e["reason"] = ""
        e["verify"] = True
        e["gen"] = int(e.get("gen", 0)) + 1   # #279, see resource.recover
    elif ev.type == "window.open":
        # #267/#268: execution-scoped acquisition. The reservation reuses the
        # ordinary holder machinery (capacity, fencing, hooks all apply); the
        # windows map additionally binds the hold to one lease generation so
        # a stale attempt can be identified and fenced.
        for name in p["closure"]:
            resources.entry(state.resource_ledger, name)
        resources.reserve(state.resource_ledger, p["closure"],
                          p["session"], p["ticket"])
        e = resources.entry(state.resource_ledger, p["resource"])
        # #276: suspend the lane's declared drain targets in the same event,
        # exactly as a claim-time window does. Only drains that are not
        # already in force are marked and recorded on the lane, so a
        # pre-existing manual drain is never claimed or lifted by this
        # window; the lane keeps the list until its last window releases.
        marked: list[str] = []
        for dname in p.get("drains") or []:
            en = resources.entry(state.resource_ledger, str(dname))
            if en.get("drained"):
                continue
            resources.mark_drained(state.resource_ledger, str(dname),
                                   by=str(p["ticket"]),
                                   reason=f"window {p['ticket']} on {p['resource']}")
            marked.append(str(dname))
        if marked:
            cur = list(e.get("window_drains") or [])
            for dname in marked:
                if dname not in cur:
                    cur.append(dname)
            e["window_drains"] = cur
        # #289: a resumed orphan record (same ticket, holder removed)
        # is replaced, never duplicated under a second session key.
        for s2 in [s for s, w in e["windows"].items()
                   if str(w.get("ticket")) == str(p["ticket"])
                   and s != p["session"]]:
            e["windows"].pop(s2, None)
        e["windows"][p["session"]] = {"ticket": str(p["ticket"]),
                                      "epoch": int(p["lease_epoch"]),
                                      "at": at, "closure": list(p["closure"])}
        # #277: opening consumes the opener's durable queue place (the
        # controller only admits the queue head; replay stays exact).
        e["window_queue"] = [q for q in (e.get("window_queue") or [])
                             if q.get("session") != p["session"]]
    elif ev.type == "window.enqueue":
        # #277: durable FIFO waiter place, bound to one lease generation.
        e = resources.entry(state.resource_ledger, p["resource"])
        q = list(e.get("window_queue") or [])
        if not any(x.get("session") == p["session"] for x in q):
            q.append({"ticket": str(p["ticket"]), "session": p["session"],
                      "epoch": int(p["lease_epoch"]), "at": at})
        e["window_queue"] = q
    elif ev.type == "window.dequeue":
        e = resources.entry(state.resource_ledger, p["resource"])
        e["window_queue"] = [q for q in (e.get("window_queue") or [])
                             if q.get("session") != p["session"]]
    elif ev.type == "window.close":
        e = resources.entry(state.resource_ledger, p["resource"])
        e.get("windows", {}).pop(p["session"], None)
        # #277: the fairness gate measures the provider-recovery gap from
        # the last close on this lane.
        e["window_closed_at"] = at
        for name in p.get("closure", [p["resource"]]):
            en = resources.entry(state.resource_ledger, name)
            en["holders"].pop(p["session"], None)
            if not en["holders"] and en["phase"] != resources.QUARANTINED:
                if p.get("restore"):
                    en["phase"] = resources.DRAINING
                    en["sup"] = None
                    en["deadline"] = ""
                else:
                    en["phase"] = resources.FREE
                    en["sup"] = None
                    en["deadline"] = ""
        # #276: a lane's window drains belong to its last closing window.
        # Lift them immediately when the lane needs no restoration; when it
        # does, keep them fenced and lift only at verified resource.free
        # (never on ledger close alone).
        if not e.get("windows"):
            pending = list(e.get("window_drains") or [])
            if pending:
                e["window_drains"] = []
                if p.get("restore"):
                    e["drain_lift"] = sorted(
                        set(list(e.get("drain_lift") or []) + pending))
                else:
                    for dname in pending:
                        if (state.resource_ledger.get(dname) or {}).get(
                                "drain_auto"):
                            resources.undrain(state.resource_ledger, dname,
                                              by=None)
    elif ev.type == "resource.drain":
        e = resources.entry(state.resource_ledger, p["resource"])
        e["drained"] = True
        if p.get("by"):
            e["drain_by"] = p["by"]
            e["drain_auto"] = bool(p.get("auto"))
            e["drain_reason"] = p.get("reason", "")
        else:
            # manual maintainer drain: own it explicitly so an automatic
            # window drain can never mistake or lift it (#276)
            e["drain_by"] = ""
            e["drain_auto"] = False
            e["drain_reason"] = str(p.get("reason", "") or "")
    elif ev.type == "resource.resume":
        e = resources.entry(state.resource_ledger, p["resource"])
        # Clearing admission suspension is safe; clearing an unsafe phase is
        # not. A quarantined resource must be verified first (resource.verify).
        e["drained"] = False
        e["drain_by"] = ""
        e["drain_reason"] = ""
        e["drain_auto"] = False
    elif ev.type == "decision.open":
        state.decisions[p["id"]] = {
            "id": p["id"], "kind": p["kind"], "severity": p["severity"],
            "subject": p["subject"], "reason": p["reason"],
            "tickets": list(p.get("tickets", [])),
            "resources": list(p.get("resources", [])),
            "evidence": p.get("evidence", {}),
            "actions": list(p.get("actions", [])),
            "blocker": bool(p.get("blocker")),
            "generation": int(p.get("generation", 1)),
            "status": "open", "created_at": at, "opened_at": at,
            "resolved_at": "",
            "resolution": "", "acked_at": "", "ack_action": ""}
    elif ev.type == "decision.ack":
        rec = state.decisions.get(p["id"])
        if rec is not None:
            rec["acked_at"] = at
            rec["ack_action"] = p["action"]
    elif ev.type == "decision.resolve":
        rec = state.decisions.get(p["id"])
        if rec is not None:
            rec["status"] = "resolved"
            rec["resolved_at"] = at
            rec["resolution"] = p["resolution"]
    elif ev.type == "notification.intent":
        state.notifications[p["key"]] = {
            "key": p["key"], "kind": p["kind"], "payload": p["payload"],
            "at": at}
    elif ev.type == "law.apply":
        state.law_rev = int(p["law_rev"])
        state.law_set = list(p.get("laws", []))
    elif ev.type == "fleet.control":
        state.admission = p["admission"]
    elif ev.type == "plan.apply":
        for a in p["adds"]:
            cid = str(a["id"])
            c = a["contract"]
            state.tickets[cid] = Ticket(
                id=cid, title=a["title"], role=a["role"],
                priority=int(a.get("priority", 0)),
                priority_class=str(a.get("priority_class", "")),
                profile=str(a.get("profile") or ""), contract=c,
                contract_digest=contracts.digest(c), deps=list(a.get("deps", [])),
                objective=str(a.get("objective", "")), status="proposed",
                created_at=at, updated_at=at, created_seq=ev.seq)
        for m in p["amends"]:
            t = state.tickets[str(m["id"])]
            _amend(state, t, m["contract"], m["contract_digest"],
                   int(m["contract_rev"]), m.get("deps"), m.get("priority"),
                   m.get("priority_class"), m.get("by", ""), at, m.get("profile"))
    elif ev.type == "plan.trigger":
        state.plan_sig = p["sig"]
    elif ev.type == "knowledge.add":
        fields_ = {k: v for k, v in p["entry"].items()
                   if k in {f.name for f in fields(KnowledgeEntry)}}
        e = KnowledgeEntry(**fields_)
        e.created_at = e.created_at or at
        e.updated_at = e.updated_at or at
        e.created_seq = ev.seq
        e.updated_seq = ev.seq
        state.knowledge[e.id] = e
    elif ev.type == "knowledge.validate":
        e = state.knowledge[str(p["entry_id"])]
        e.standing = str(p["standing"])
        e.validated_by.append({"standing": str(p["standing"]),
                               "by": str(p.get("by", "")), "at": at,
                               "evidence": str(p.get("evidence", ""))})
        e.updated_at, e.updated_seq = at, ev.seq
    elif ev.type == "knowledge.dispute":
        e = state.knowledge[str(p["entry_id"])]
        e.standing = "disputed"
        e.disputes.append({"by": str(p.get("by", "")),
                           "reason": str(p.get("reason", "")), "at": at,
                           "evidence": str(p.get("evidence", ""))})
        e.updated_at, e.updated_seq = at, ev.seq
    elif ev.type == "knowledge.withdraw":
        e = state.knowledge[str(p["entry_id"])]
        e.lifecycle = "withdrawn"
        e.updated_at, e.updated_seq = at, ev.seq
        # a retracted correction re-activates the entry it superseded: the
        # chain stays linear per entry (knowledge-model §7.1), so an entry
        # with no remaining active superseder is current again
        for other in state.knowledge.values():
            if other.lifecycle != "superseded":
                continue
            if not any(x.lifecycle == "active" and any(
                    l.get("type") == "supersedes" and l.get("target") == other.id
                    for l in x.links)
                    for x in state.knowledge.values()):
                other.lifecycle = "active"
                other.updated_at, other.updated_seq = at, ev.seq
    elif ev.type == "knowledge.supersede":
        old = state.knowledge[str(p["old_id"])]
        new = state.knowledge[str(p["new_id"])]
        old.lifecycle = "superseded"
        old.updated_at, old.updated_seq = at, ev.seq
        new.links.append({"type": "supersedes", "target": old.id})
        new.updated_at, new.updated_seq = at, ev.seq
    elif ev.type == "knowledge.link":
        e = state.knowledge[str(p["entry_id"])]
        e.links.append({"type": str(p["link_type"]), "target": str(p["target"])})
        e.updated_at, e.updated_seq = at, ev.seq
    elif ev.type == "note.add":
        e = KnowledgeEntry(id=str(p["id"]), kind="session_note",
                           title="session note", body=str(p["text"]),
                           scope=(f"ticket:{p['ticket']}" if p.get("ticket")
                                  else f"session:{p['session']}"),
                           session=str(p["session"]),
                           ticket=str(p.get("ticket", "")),
                           lease_epoch=int(p.get("lease_epoch") or 0),
                           asserted_by={"role": ev.actor.get("role", ""),
                                        "id": str(ev.actor.get("id", "")),
                                        "op_id": ev.op_id, "at": at})
        e.created_at = e.updated_at = at
        e.created_seq = e.updated_seq = ev.seq
        state.knowledge[e.id] = e
    elif ev.type == "checkpoint.record":
        e = KnowledgeEntry(id=str(p["id"]), kind="checkpoint",
                           title="checkpoint", body=str(p["wip"]),
                           scope=(f"ticket:{p['ticket']}" if p.get("ticket")
                                  else f"session:{p['session']}"),
                           session=str(p["session"]),
                           ticket=str(p.get("ticket", "")),
                           lease_epoch=int(p.get("lease_epoch") or 0),
                           sha=str(p.get("sha", "")),
                           artifacts=list(p.get("artifacts") or []),
                           asserted_by={"role": ev.actor.get("role", ""),
                                        "id": str(ev.actor.get("id", "")),
                                        "op_id": ev.op_id, "at": at})
        e.created_at = e.updated_at = at
        e.created_seq = e.updated_seq = ev.seq
        state.knowledge[e.id] = e
    elif ev.type == "checkpoint.verify":
        e = state.knowledge[str(p["checkpoint_id"])]
        e.verified = {"ok": bool(p["ok"]), "reason": str(p.get("reason", "")),
                      "by": str(p.get("by", "")), "at": at}
        e.updated_at, e.updated_seq = at, ev.seq
    elif ev.type == "policy.apply":
        state.policy_rev = int(p["new_rev"])
    elif ev.type == "policy.revoke":
        state.revocations.append({"scope": str(p["scope"]),
                                  "reason": str(p["reason"]),
                                  "by": str(p.get("by", "")), "at": at,
                                  "seq": ev.seq,
                                  "rev": int(p.get("rev") or state.policy_rev)})
    elif ev.type == "work.complete":
        t = state.tickets[str(ev.ticket)]
        t.status = "done"
        t.assess_since = ""
        t.updated_at, t.updated_seq = at, ev.seq
    elif ev.type in ("verdict.fact", "integration.fact", "scope_check.fact",
                     "attestation.fact", "check.fact", "target.fact",
                     "override.record"):
        short = {"verdict.fact": "verdict", "integration.fact": "integration",
                 "scope_check.fact": "scope_check", "target.fact": "target",
                 "attestation.fact": "attestation", "check.fact": "check",
                 "override.record": "override"}[ev.type]
        fid = f"{short}-{ev.seq:010d}"
        fact = {"type": short, "ticket": str(ev.ticket or ""), "at": at,
                "seq": ev.seq}
        fact.update(p)
        state.facts[fid] = fact
    else:  # events.from_dict already rejects unknown types; belt and braces
        raise ValueError(f"reducer: unhandled event type {ev.type}")
    state.op_results[ev.op_id] = ev.result
    state.seq = max(state.seq, ev.seq)
    return state


def replay(events: list[Event]) -> State:
    state = State()
    for ev in events:
        apply(state, ev)
    return state
