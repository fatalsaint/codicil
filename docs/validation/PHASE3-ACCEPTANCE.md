# Phase 3 acceptance: Core/Fleet package split

Status: complete, awaiting review. Recorded 2026-12-15.
Scope guard (docs/design/implementation-phases.md Phase 3): strictly
behavior-preserving. No lifecycle relaxation, journal semantic change, policy
replacement, or knowledge-model implementation was made.

## 1. Commit identities

| Item | Identity |
| --- | --- |
| Baseline | tag `v2-final` = `922dba1` (code baseline `62decf7`) |
| Branch | `phase3-package-split` |
| Docs commits on branch | `45cf7d1` (ADR Amendment B), `75775cd` (role-skills design input) |
| Split commit | `67be200` `refactor: split Core (codic) from Fleet (codic_fleet) packages` |
| Post-split wheel | `codicil-2.0.0-py3-none-any.whl` sha256 `b1e00868980354ac2eff76ff3aefb424965346d97be2d9bdde7bf875ce9d8897` |
| Baseline wheel (pinned) | sha256 `927504fa...` (docs/validation/MIGRATION-RECORD.md) |

## 2. Package boundaries

`lib/codic/` (Core, coordination and state; 22 modules, 7791 lines):
`__init__`, `fs`, `journal`, `events`, `model`, `projections`, `paths`,
`contracts`, `evidence`, `eligibility`, `controller`, `objectives`,
`blockers`, `planning`, `policy`, `laws`, `capacity`, `budgets`, `resources`,
`attloop`, `costing`, `cli`.

`lib/codic_fleet/` (Fleet, execution; 18 modules, 9539 lines):
`__init__`, `__main__`, `cli`, `runner`, `agent_worker`, `mock_worker`,
`backend`, `harness`, `reconciler`, `worktree`, `supervisor`, `handoff`,
`cache_gc`, `attachments`, `intents`, `merge`, `legacy`, `migration`.

`lib/codicil_cli/` (composition shim, 1 module): builds the Core parser and,
when `codic_fleet` is importable, calls `codic_fleet.cli.register(sub, mut)`.

Dependency direction is one-way: Fleet imports Core; Core never imports Fleet.
Core launches no processes (no `subprocess` import anywhere under
`lib/codic/`).

## 3. Temporary seams, removal phases, and removal criteria

All seams are removed no later than Phase 7. Phase 8 (final offline
validation and migration authorization) contains no architectural
refactoring; production migration must not include any of these removals.
This matches the approved sequence in `docs/design/implementation-phases.md`
(budgets seam removal listed under Phase 5, capacity under Phase 6, attloop
under Phase 7).

| Seam | Location now | Removal phase | Removal criteria (all must hold) |
| --- | --- | --- | --- |
| `budgets` (controller reserves budget at claim) | Core | Phase 5 | Precondition evaluator owns claim gating; Fleet records spend via recorded facts; `verdict.record`-style generic verb carries budget events; budget-cap tests pass with the accounting path in Fleet |
| `costing` (used by the budgets seam) | Core | Phase 5, with budgets | Moves with `budgets`; no Core module imports it after the budgets seam is gone |
| `capacity` (reducer fold entanglement) | Core | Phase 6 | Model selection, pairings, and family maps live in the Ninox policy pack / project configuration; independence attestations replace kernel capacity checks; capacity-sweep and device-lane tests pass against the relocated configuration |
| `attloop` (repeated-failure state in reducer) | Core | Phase 7 | Repeated-failure state is a recorded fact consumed via derived views; reducer no longer folds attempt-loop state; attempt-loop tests pass on the recorded-fact path |
| `resources` ledger | Core (permanent home: ledger of recorded facts per core-fleet-interface.md §2; execution window verbs moved to Fleet with `cmd_resource`) | n/a (not a seam) | n/a |
| `codicil_cli` shim | top-level | Phase 5 | `codic` and `codic-fleet` ship as separate surfaces; every verb is registered by exactly one package; surface-split tests replace the composition check |
| `codic_fleet/__main__.py` (`codic-fleet` entry) | Fleet | Phase 5 | `codic-fleet` console script carries only execution verbs; `python -m codic_fleet` composes nothing from the Core parser |
| Fleet-side read verbs (`status`, `doctor`, `plan`, `blockers`, `decisions`, `query`, `serve`) | `codic_fleet/cli.py` (they call fleet helpers) | Phase 5 surface decision | Each verb is assigned to one package after the surface split; no verb needs the other package's internals at call time |

## 4. Import-boundary verification

`tests/test_import_boundary.py` (new, runs as part of the suite):

- L1: no module under `lib/codic/` imports `codic_fleet` or `codicil_cli`. Pass.
- L2: no module under `lib/codic/` imports `subprocess`. Pass.
- L3: Fleet imports Core freely (structural; asserted by the package layout).
- L4: only the shim composes both; no Core module imports the shim. Pass.

Core-only runtime proof: with `codic_fleet` deleted from the path, `codic`
imports, builds its 30 core commands, and completes init → ticket add → board
(see §7).

## 5. Full regression results

70/70 standalone scripts pass: the 69 baseline scripts
(docs/validation/baseline-v2-final-tests.txt) plus the new import-boundary
lint. Per-script evidence: `docs/validation/phase3-post-split-tests.txt`.

Test migration: 56 test files had imports rewritten (`codic.X` →
`codic_fleet.X` for moved modules); no test was deleted or weakened. Incident
regression coverage (argv E2BIG #229, lease #161, fence window #225, claim
arbitration #259, dead holder #177, orphan collection #208, handoff #248,
etc.) all pass.

One flake observed: `test_m1.py` "worker fail then repair" failed once in the
acceptance run with the ticket still `implementing` (timing-sensitive
subprocess settle), passed on immediate rerun and in the prior full run.
Pre-existing sensitivity, not introduced by the split. Handling policy per
review: the failure stays on record; no automatic retry is added to the suite
and no assertion is weakened; if it recurs it gets investigated as its own
issue.

## 6. Baseline vs post-split comparison

- CLI surface: sorted command list byte-identical between `v2-final`
  `codic.cli.build_parser()` and post-split `codicil_cli.build()` (53
  commands).
- `scripts/demo_pilot.py`: output byte-identical to the v2-final worktree run
  (PILOT OK, same 9 lines).
- Journal compatibility: a journal written entirely by the v2-final CLI
  (init, ticket add, mock run to done, 14 events) replays under the split CLI
  with byte-identical `board`, `status`, and `events --limit 0` output. No
  journal format or replay change was made, so compatibility is by
  construction; this check confirms it empirically.

## 7. Core-only validation

With `lib/codic_fleet` removed from a copy of the tree:

- `codic.cli.build_parser()` imports and registers 30 core commands.
- `init`, `ticket add`, and `board` run correctly end to end.
- `import codic_fleet` fails, and nothing in Core notices.

## 8. Live-state confirmation

- Deployed source at `/home/fatal/ninox/.codic/lib/codic` is identical to the
  `v2-final` worktree (diff -rq excluding `__pycache__`): the live Ninox fleet
  still runs the pinned V2 deployment.
- No file under `/home/fatal/ninox/.codic/state` was modified on 2026-12-15.
  All Phase 3 test and validation runs used temporary directories or the
  read-only v2-final git worktree.
- Production cutover was not performed and remains unauthorized.

## 9. Unresolved issues

1. `test_m1.py` timing flake (§5): worth a settle-loop fix in Phase 4 test
   hygiene work, not a split regression.
2. Final placement of read verbs that currently live fleet-side (`status`,
   `doctor`, `plan`, `blockers`, `decisions`, `query`, `serve`) is a Phase 5
   surface-split decision; the shim keeps today's surface identical meanwhile.
3. `costing` staying in Core is a consequence of the budgets seam
   (controller.py reserves at claim); it leaves with budgets in Phase 5.
4. The 30-60 minute production cutover window remains planning-only.
