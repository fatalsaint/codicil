# Pre-cutover architectural acceptance

Status: all architectural seams complete, full validation program green,
migration rehearsed. **No live production cutover has been performed or is
authorized here.** This is the review boundary described in
`docs/design/migration-validation.md` §1: everything that must pass before a
maintainer can authorize live migration is done and green. Live cutover still
requires the maintainer's separate decision (§1 item 5).

Baseline: `v2-final` (tag). Branch: `phase5-policy-lifecycle`. 25 commits since
baseline. Test suite: 89/89 green.

## 1. Architectural end state

Core (`lib/codic`) is a generic control plane: reservations, ownership,
leases, transactions, durable journaled facts, knowledge, context
reconstruction, and authority. It contains no monetary accounting, no provider
quota semantics, no model selection, no capacity management, no
execution-specific admission, and no attloop semantics.

Fleet (`lib/codic_fleet`) supplies the methodology on top of Core through
installed hooks and is the only composition point (`codic_fleet.install`).
Core never imports Fleet; the dependency is one-directional.

A project's methodology is data: a policy pack (`packs/ninox/`) declares the
gates, and `capacity.toml` configures the Fleet-side behavior. New projects
default to generic declared mode; V2 behavior is an available profile
(`v2-compat`), not the default.

## 2. Seams completed

| Seam | Where it moved | Evidence |
|---|---|---|
| Monetary budgets / costing | `codic_fleet/spend.py` (`spend_admission` hook); Core keeps only the generic reservation fold | `test_budget_caps.py` |
| Execution admission (model/provider/resource/concurrency/family/drain) | `codic_fleet/exec_admission.py` claim-time hook; Core claim owns only the lease | `test_m3b.py`, `test_pools.py` |
| Policy methods (model selection, cost, family, pairing) | `codic_fleet/fleet_capacity.py` free functions; Core keeps generic slot counting | `test_capacity_sweep_173.py` |
| Independence (model-family, pairing) | Fleet `stage_policy` hook; Core compares actor identity only | `test_ninox_pack.py`, `test_approver_independent_of_231.py` |
| attloop (repeated-failure state) | journal-derived `Ticket.fail_chain` fold; policy (LOOP_LIMIT, blocked) in `codic_fleet/attloop.py` | `test_attempt_loop.py` |
| Context reconstruction | Core context builder; budget validated against the whole assembled prompt; `ContextIncomplete` fails launch closed | `test_context_reconstruction.py` |
| Revision-bound facts | facts pin the binding tuple; eligibility computed at evaluation; stale-bound facts refused and counted | `test_revision_binding.py` |
| Generic lifecycle states | `model.work_state` / `stage_view` derived views over the unchanged fold | `test_lifecycle_states.py` |
| CLI/package surface split | `codic` (Core) and `codic-fleet` (Fleet) disjoint verb sets; `codic-fleet` builds its own parser | `test_surface_split.py` |

## 3. Validation program (migration-validation §6)

| # | Item | Status | Evidence |
|---|---|---|---|
| 6.1 | Historical replay-equivalence | PASS | `REPLAY-EQUIV.md` (byte-identical 7542 events / 56 tickets on the live journal copy) |
| 6.2 | Fresh execution under the Ninox pack | PASS | `test_ninox_pack.py::t_fresh_lifecycle_cli` |
| 6.3 | Concurrency (claim storms, dup op-ids, simultaneous verdicts) | PASS | `test_validation_concurrency.py` (real OS process storms) |
| 6.4 | Crash injection incl. I10 kill matrix | PASS | `test_validation_crash.py` (real SIGKILL storm + boundary crashes + I10) |
| 6.5 | Unrelated-project validation (Core-only; Core+Fleet generic) | PASS | `test_validation_unrelated.py` |
| 6.6 | Policy-authority tests | PASS | `test_policy_authority.py`, `test_fleet_context.py` (doctor shows revocations) |
| 6.7 | Revision-binding tests | PASS | `test_revision_binding.py` |
| 6.8 | Context reconstruction tests | PASS | `test_context_reconstruction.py` |
| 6.9 | Ninox effectiveness audit | PASS | `NINOX-EFFECTIVENESS.md` (22 requirements, none unmapped) |
| 6.10 | Unattended sustained operation | PASS (automated) | `test_validation_sustained.py` (rotation + crash recovery to done) |

## 4. Migration rehearsal

`scripts/rehearse_migration.py` rehearses the quiesced cutover (§3) and both
rollback regimes (§4) on a representative disposable V2 fixture. The live
Ninox state tree is never read or copied. Result: replay-equivalence V2->V3
PASS, pre-production rollback PASS, post-production rollback PASS. Timings and
checksums in `MIGRATION-RECORD.md`. The live-state-copy rehearsal and re-timing
remain part of the authorized cutover, not this rehearsal.

## 5. Release candidate

- Version `3.0.0rc1` (tag `rc-3.0.0rc1`).
- `codicil-3.0.0rc1-py3-none-any.whl` sha256
  `d82f249830271da120182d38ae51001b291223906e9d0f4cc59d791c11f8fb6d`
- `codicil-3.0.0rc1.tar.gz` sha256
  `7a943f6e35c0701615b259cba611b19fae7205cd71221fab971a567a0b9688f2`
- Built with setuptools 84.2.1 / wheel 0.48.0, Python 3.14.10. Both console
  scripts (`codic`, `codic-fleet`) install and run from the wheel.

## 6. Real-agent Herdr validation

The Herdr path is proven to spawn real worker panes and dispatch real
processes on an isolated named session. The deterministic worker completes the
full autonomous loop, session rotation, and crash recovery in the mock-backed
sustained test. A real-LLM agent run through Herdr panes on a disposable
project remains a manual step to run in a clean window (no GPU contention with
the inference services); it does not gate this review per the standing
directive that a blocked heavy validation does not block the assignment.

## 7. What remains before live cutover

1. Maintainer review and approval of this report and `NINOX-EFFECTIVENESS.md`.
2. Re-run the cutover rehearsal on the live-state copy and record the measured
   duration (the fixture timing is a lower bound).
3. The separate maintainer decision authorizing production migration
   (migration-validation §1 item 5, §8).

No destructive step against live state has been taken or is implied by this
report.
