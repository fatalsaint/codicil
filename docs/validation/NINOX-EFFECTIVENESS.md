# Ninox effectiveness audit (validation 6.9)

Every engineering and operational requirement today's hardcoded Ninox pipeline
enforces is mapped to a policy-pack declaration (`packs/ninox/policy.toml`) or
a Fleet behavior configured by `packs/ninox/capacity.toml`, each with a passing
test. An unmapped requirement blocks migration. Core carries no Ninox
vocabulary: the kernel provides generic reservations, ownership, transactions,
durable facts, and authority; the pack supplies the methodology.

Status: all requirements mapped and green.

| # | Ninox requirement | Today (V2 kernel) | V3 mapping | Test |
|---|---|---|---|---|
| 1 | Claim requires a qualified contract | hardcoded claim check | `claim: qualification_recorded(outcomes=[qualified, self_sufficient], bound=current_contract)` | `test_ninox_pack.py::t_claim_gate_qualification` |
| 2 | Independent review accept | hardcoded review gate | `done: verdict_recorded(kind=review, decision=accept, bound=current_evidence_pair, independent=true)` | `t_done_gate_requires_all_facts`, `t_actor_identity_independence` |
| 3 | Independent approval accept | hardcoded approval gate | `done: verdict_recorded(kind=approval, decision=accept, bound=current_revision, independent=true)` | `t_done_gate_requires_all_facts` |
| 4 | Changed-path scope check passed | hardcoded scope gate | `done: scope_check_passed(bound=current_revision)` | `t_done_gate_requires_all_facts` |
| 5 | Integrated to main | hardcoded merge gate | `done: integration_recorded(target=main)` | `t_done_gate_requires_all_facts` |
| 6 | #252 evidence-rebased resubmission re-reviews | hardcoded evidence check | `bound=current_evidence_pair` on the review verdict | `t_evidence_rebind_252`, `test_revision_binding.py::t_evidence_pair_rebind` |
| 7 | Amendment re-opens bound verdicts | hardcoded digest compare | `bound=current_contract` / `current_revision` (facts pin the binding tuple; eligibility computed at evaluation) | `test_revision_binding.py::t_amendment_invalidates_contract_bound`, `t_new_commit_invalidates_revision_bound` |
| 8 | Stale integration target refused | (new capability) | `integration_recorded` refuses facts bound to a superseded target commit; Fleet records the current target via `codic fact target` | `test_revision_binding.py::t_stale_integration_target` |
| 9 | Refusals explain counted vs stale facts | silent | every fact predicate refusal names stale-bound fact count | `test_revision_binding.py::t_refusal_names_counted_vs_stale` |
| 10 | Model-family independence (impl family may not review/approve its own work) | hardcoded family map | Fleet `stage_policy` hook + `capacity.toml` `[policy].strict_family_separation` + `[roles.*].independent_of`; Core is model-agnostic (ADR 0001 A.1) | `test_ninox_pack.py::t_family_independence_fleet`, `test_approver_independent_of_231.py` |
| 11 | Separation of duty (reviewer/approver is not the implementer) | hardcoded identity check | `independent=true` on the verdict declarations (Core compares actor identity only) | `t_actor_identity_independence` |
| 12 | No self-certification (lease holder cannot record a verdict on its own ticket) | hardcoded | Core `_fact` lease check (authority rule, stays in Core) | `test_policy_authority.py::t_self_certification` |
| 13 | Agents cannot apply/revoke policy or self-grant | hardcoded role checks | Core default-deny grants; `policy.apply`/`policy.revoke`/`authority.delegate` are maintainer verbs | `test_policy_authority.py` |
| 14 | Overrides require maintainer and are audited | hardcoded | `override.record` maintainer-only, journaled | `test_policy_authority.py::t_override` |
| 15 | Monetary budget caps (metered spend bounded by caps) | hardcoded spend guard | Fleet `spend` admission + `policy.toml` `[budget]` caps; Core holds only the generic ledger | `test_budget_caps.py` |
| 16 | Device windows drain the serving provider | hardcoded GPU gate | Fleet `exec_admission` drains + `capacity.toml` `[providers.*].drains` / `[resources]` | `test_pools.py`, `test_m3c_windows.py` |
| 17 | Repair bound (repeated-failure loop limit) | hardcoded attempt counter | Fleet `attloop` (journal-derived `fail_chain` fold; `LOOP_LIMIT` policy in Fleet) | `test_attempt_loop.py` |
| 18 | Protected scope (policy/capacity/objectives/SPEC not writable by a reservation) | hardcoded globs | `policy.toml` `[scope].protected` | `test_scope_slot_195.py` |
| 19 | Concurrency safety (single owner, single accepted result) | journal lock | unchanged generic journal single-writer | `test_validation_concurrency.py` |
| 20 | Replaceability / crash recovery (I10) | journal durability | unchanged durable append (fsync + O_EXCL publish) | `test_validation_crash.py` |
| 21 | Context reconstruction survives session death | notes/checkpoints journaled | unchanged incremental notes + checkpoints + context bundle | `test_session_continuity.py`, `test_context_reconstruction.py` |
| 22 | Restart preserves reservations and fail-chain state | journal replay | deterministic journal folds (budget ledger, fail_chain) | `test_validation_crash.py`, `test_attempt_loop.py` |

## Notes on the two mechanisms that moved out of the kernel

Model-family independence (#10) and monetary budget caps (#15) are the two
requirements that could not be pure Core declarations without putting
model/provider/money knowledge in the kernel. Both are Fleet behaviors driven
by pack configuration:

- Family independence runs in the Fleet `stage_policy` hook on the verdict and
  approve path (v2-compat profile). In declared mode the design routes it
  through a Fleet-produced, revision-bound `attestation_recorded` fact so a
  declared project can demand it as a precondition; the kernel still only asks
  "does an authorized, correctly bound attestation exist".
- Monetary admission runs in the Fleet `spend_admission` hook; Core keeps only
  the generic reservation fold and never interprets a currency or a quota.

Both keep the kernel free of Ninox vocabulary while reproducing the observable
accept/refuse behavior exactly.
