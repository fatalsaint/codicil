# Phase 5 acceptance: policy, authority, and the precondition evaluator

Status: complete, awaiting review. Recorded 2026-12-15.
Branch `phase5-policy-lifecycle`, implementation commit `66d3a71`
(base: Phase 4 tip `e840b05`, on `v2-final` lineage).
Contract: `docs/design/policy-authority.md`, `docs/design/implementation-phases.md`
Phase 5, ADR 0001 Amendment B, `docs/design/migration-validation.md` 6.6.

## 1. Scope conformance

Core imposes no undeclared engineering methodology, while state integrity
(fencing, digests, transaction validity, revision-bound facts) is untouched.
No workflow engine, no generalized policy language, no new frameworks or
databases: a closed grammar evaluated by fixed code, a verb table, and an
HMAC guardrail inside the documented OS-account trust boundary. V2 behavior
is the default (`v2-compat` mode) and is reproduced unchanged: the full
V2-lineage suite is green, the v2 journal fixture replays byte-identical,
and live Ninox is untouched (pinned `62decf7`, no tracked modifications,
last journal write 2026-12-14 23:04). Production cutover is not authorized
and none was performed.

## 2. What was built

Core:

| Piece | Where | Contract point |
| --- | --- | --- |
| Policy identity: journaled `policy.apply`/`policy.revoke` (revision, digest, actor, reason), `codic policy history`; claims pin the policy revision | `controller.py`, `cli.py`, `model.py` | policy-authority §2 |
| Authority verb table, kind-scoped `verdict.record` grants, default deny, grant validation at load (invented verbs refused) | `policy.py` | §3, Amendment A.2 |
| Self-certification refusals: verdict actor may not hold the ticket's current lease; independence re-checked at evaluation (defense in depth) | `controller.py`, `preconditions.py` | §3 |
| Closed-grammar precondition evaluator: conjunction only, fixed v1 predicate allowlist, typed args, fail-closed, refusals name predicate + policy revision; audited single-transition maintainer overrides | `preconditions.py` | §4 |
| Recorded-fact verbs (`verdict/integration/scope_check/attestation/check`) + generic `work.complete`, replacing hardcoded stage enforcement in declared mode | `controller.py`, `events.py` | §4, §5 |
| Revocation: marks a fact class ineligible going forward (journal-seq ordered), never edits facts, visible in doctor | `model.py`, `preconditions.py`, Fleet `cli.py` | §2, 6.6 |
| Launch-issued actor identity tokens: HMAC, per-project `launch.key` (0600), bound to ticket+attempt, expiring; `--token` overrides self-asserted `--by/--role`; verification never creates the key | `identity.py`, `cli.py` | core-fleet-interface §3 |
| Amendment B scope semantics: `[scope] enforce` (default follows mode) and `protected` globs; declared mode reports overlap as coordination metadata on the claim result | `policy.py`, `controller.py` | Amendment B |
| Checkpoint unification: `ticket.checkpoint` folds into the knowledge layer in the reducer; one authoritative recoverable work state | `model.py` | Phase 4 seam criterion |

Fleet:

| Piece | Where |
| --- | --- |
| Context reconstruction at implement, corrective, and recovery launches; prompt-assembly reserve (`[harness] context_reserve_tokens`, Fleet-side because the Core estimator is not a tokenizer bound) | `runner.py` |
| Incomplete mandatory context blocks launch with the remedy named; no silent fallback | `runner.py` |
| Launch token issued per attempt and delivered in the launch prompt | `runner.py` |
| Role skill pack: `policies/skills/<role>.md` appended to implement/review/approve launches when present; generic default pack vendored (MIT attribution per file) | `runner.py`, `policies/skills/` |
| Doctor: policy revision, precondition mode, declared-rule count, grant source, full revocation list | Fleet `cli.py` |

## 3. Acceptance evidence

Suite: 81/81 standalone scripts green (77 pre-existing, all untouched and
passing under the default `v2-compat` profile, plus 4 new files).
`tests/test_journal_compat_v2.py` green (board byte-identical; old journals
carry no knowledge state). `tests/test_import_boundary.py` green (Core never
imports Fleet).

| Acceptance requirement | Evidence |
| --- | --- |
| 6.6: agents cannot apply/revoke policy | `test_policy_authority.py`: implementer/reviewer refusals |
| 6.6: cannot self-grant; invented verbs refused | `t_grants_from_policy_file`, `t_invalid_grants_refused` |
| 6.6: cannot record verdicts on tickets they lease | `t_self_certification` (lease-holder actor refused regardless of role-grant) |
| 6.6: overrides maintainer-only, named, audited | `t_override`; bypass in `t_override_bypass` |
| 6.6: revocation effects visible in doctor | `t_doctor_shows_policy_state` (scope, actor, reason) |
| Impersonation attempts within the OS-account boundary | `t_cli_token_overrides_self_asserted_identity`: token overrides `--role reviewer --by sneaky`; foreign-ticket token refused; forged token refused |
| Evaluator refuses out-of-grammar declarations | `t_grammar_closed`: invented predicate, `or`/`any`/`not`, bad transition, bad bound, unknown args, bad mode all refused at load |
| Zero declared preconditions: proposed→active→done with no verdict/qualification/integration | `t_zero_rules_free_lifecycle` |
| Refusals name predicate and policy revision | `t_declared_done_requires_verdict` ("verdict_recorded", "policy rev 1") |
| Fleet restart preserves consumed budget and reservations | Budget state is the deterministic fold of the journal (`budget.spend` events + claim `cap_locks`), replayed on every controller load; `test_budget_caps.py` and the budget-cap V2 suite green |
| V2 behavior reproducible | default mode `v2-compat`; 77 V2-lineage scripts green unmodified |
| Cross-file engineering changes supported | `t_scope_violation_respects_policy`: declared mode accepts a commit outside the declared file list; v2-compat still refuses |
| Overlap is coordination, not dependency | `t_overlap_is_coordination` (claim succeeds, coordination note names paths); `t_overlap_still_refused_in_v2compat` |
| Fleet consumes context at launch/recovery; incomplete context blocks launch | `test_fleet_context.py`: blocked-launch tick (ticket stays proposed, nothing launched, remedy named), context section carries active constraints into every launch |
| Session replacement preserves intent/knowledge/constraints | context section appended to implement, corrective, and recovery prompts; `t_context_section_carries_constraints` |

## 4. Implementation decisions within the approved intent

1. **Two modes, one default.** `[preconditions] mode = "v2-compat"` (default)
   runs the V2 code paths unchanged; `mode = "declared"` makes the evaluator
   the only methodology gate. `V2_COMPAT_DECLARATIONS` records the V2 gates
   as equivalent declarations for audit and diffing, so a project can copy
   them when moving to declared mode.
2. **New event types are additive** (`policy.apply`, `policy.revoke`,
   `verdict.fact`, `integration.fact`, `scope_check.fact`,
   `attestation.fact`, `check.fact`, `override.record`, `work.complete`);
   `SCHEMA_VERSION` stays 1; old readers still reject unknown types
   fail-closed.
3. **Revocation orders by journal seq, not wall clock.** Event `at` stamps
   are second-precision, which made fact-vs-revocation comparisons flaky;
   facts and revocations now carry `seq` and eligibility uses seq ordering.
   Revocation never rewrites facts.
4. **Checkpoint semantics unified.** `ticket.checkpoint` now also folds into
   the knowledge layer (`kind=checkpoint`, bound to ticket and lease epoch).
   The knowledge layer is the authoritative recoverable work state that
   context bundles read; `t.checkpoints` remains for V2 board rendering.
   There are no competing recoverable-work sources.
5. **Budget seam: quarantined, not deleted** (flagged for review). The seam
   table's literal wording was removal; the Phase 5 acceptance criterion
   "V2 behavior reproducible via the compatibility policy" takes precedence.
   In declared mode Core performs zero budget gating or reservation
   (accounting is Fleet via journaled `budget.spend` facts and the ledger
   fold); the V2 reservation path survives only inside the named `v2-compat`
   profile. `budgets`/`costing` are now reachable only through that profile.
6. **Tokens are a guardrail, not a PKI.** HMAC-SHA256 over a canonical
   payload, per-project key created only by the issuing side (Fleet),
   24h expiry, bound to ticket and attempt. `--token` replaces self-asserted
   identity on the new Phase 5 verbs; V2 agent verbs keep epoch fencing.
   The documented OS-account trust boundary is unchanged.
7. **Write-scope enforcement lives where the diff is visible**: Fleet's
   `_scope_violation` consults `[scope] enforce` (default: enforced in
   v2-compat, not in declared) and `protected` globs (enforced in every
   mode). Core itself imposes nothing.
8. **Role skills: both open questions resolved.** Vendored adapted text in
   `policies/skills/` (self-contained launches; per-file attribution carries
   provenance); the user-invoked/model-invoked split does not survive as a
   mechanism because Fleet launches are already role-scoped. Pack text is
   original, derived from the mapping in `docs/design/role-skills.md`, with
   no file-scope or workflow-prescriptive language (Amendment B).

## 5. Unresolved / follow-ups

- The Ninox policy pack (reproducing today's gates as declarations) is
  Phase 6 work per `policy-authority.md` §6; declared mode is exercised here
  by tests, not yet by a live project.
- Real-agent validation in declared mode (a session working a ticket with
  zero declared preconditions) is a Phase 6/7 guardrail item.
- `codic policy apply` hashes the policy file (or the empty defaults);
  digest pinning at boot (refusing to run on a policy that drifted from the
  last applied digest) is a candidate hardening for review.
- Production migration remains unauthorized; nothing here touched
  `/home/fatal/ninox`.
