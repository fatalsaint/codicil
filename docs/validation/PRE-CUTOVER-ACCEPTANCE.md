# Pre-cutover architectural acceptance

Status: all architectural seams complete, full validation program green,
migration rehearsed. **No live production cutover has been performed or is
authorized here.** This is the review boundary described in
`docs/design/migration-validation.md` §1: everything that must pass before a
maintainer can authorize live migration is done and green. Live cutover still
requires the maintainer's separate decision (§1 item 5).

Baseline: `v2-final` (tag). Branch: `phase5-policy-lifecycle`. Current release
candidate: `3.0.0rc2` (tag `v3.0.0rc2`, source `1c6b704`); RC1 (`rc-3.0.0rc1`)
is retained as history in §5.2. Test suite: 89/89 green.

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

## 5. Release candidates

### 5.0 RC29 (current)

Version `3.0.0rc29`, tag `v3.0.0rc29` (annotated), source
`ccbdfd86142bd83f708d19cbc85ca2104ba1d89c`. Carries on top of `v3.0.0rc28`:
pointer drag-and-drop for backlog cards (`to:<index>` move endpoint),
a centered modal editor shared by edit and create with whole-card
click opening details in every column, and a light-theme fix
(document-level theme attribute plus shell background/text color).
No new event types or payload fields.
Regression 118/119 at the tagged tree (sustained rotation-timing flake
under load ~10, passing standalone on retry, disclosed in the release
record), plus headless-Chromium Playwright verification of click,
drag, modal create, backdrop close, and light-mode computed styles;
artifact checksums, upgrade/compatibility/rollback procedures:
`RELEASE-v3.0.0rc29.md`. No open items at this cut.

### 5.1 RC28 (historical)

Version `3.0.0rc28`, tag `v3.0.0rc28` (annotated), source
`110a5c38b49c52f01e605026de2460a6e83c1cf7`. Carries on top of `v3.0.0rc27`:
visible editor field labels (Question, Acceptance criteria, Labels,
linked `for`/`id`) and backlog ticket creation from the web UI (New
ticket form over a new `POST /api/tickets` endpoint using the existing
add transact). No new event types or payload fields.
Regression 119/119 green at the tagged tree in a single recorded run;
artifact checksums, upgrade/compatibility/rollback procedures:
`RELEASE-v3.0.0rc28.md`. No open items at this cut.

### 5.1 RC27 (historical)

Version `3.0.0rc27`, tag `v3.0.0rc27` (annotated), source
`b76f08b704f7cc37e8462b1b63c4f1eb1ea82809`. Carries on top of `v3.0.0rc26`:
web board header search, struck-through done dependencies,
dependency-chip reveal and scroll-to-card, and ticket labels (contract
metadata outside the digest projections; CLI, API, and board editor
surface). No new event types; the only payload change is the optional
`labels` contract key and the dependency id/status pairs.
Regression 119/119 green at the tagged tree in a single recorded run;
artifact checksums, upgrade/compatibility/rollback procedures:
`RELEASE-v3.0.0rc27.md`. No open items at this cut.

### 5.1 RC26 (historical)

Version `3.0.0rc26`, tag `v3.0.0rc26` (annotated), source
`f06dea9c6b1cbdcb0dcc4395691e0dc4d47c9962`. Carries on top of `v3.0.0rc25`:
web board refinements (inline card editor, 10-per-column cap with
show-more, dependency chips). No control-plane behavior change and no
new event types or payload fields.
Regression 119 files across two recorded tagged-tree runs (118/119
and 117/119; timing flakes in known load-sensitive files, each
passing standalone, disclosed in the release record); artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc26.md`. No
open items at this cut.

### 5.1 RC25 (historical)

Version `3.0.0rc25`, tag `v3.0.0rc25` (annotated), source
`0bf9ec263c0a418f2a38d4d732fac18d03cfb0e1`. Carries on top of `v3.0.0rc24`:
the web board (`web/`: Blood kanban island + stdlib Python API server;
backlog arrangement, ticket editing, hold/resume, dark theme, 15s
auto-refresh). No control-plane behavior change and no new event
types or payload fields.
Regression 119/119 at the tagged tree on recorded rerun (one
load-timing flake in test_validation_sustained on the first run under
load ~21, disclosed in the release record); artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc25.md`. No
open items at this cut.

### 5.1 RC24 (historical)

Version `3.0.0rc24`, tag `v3.0.0rc24` (annotated), source
`5391b999a1aad67fa3c5f15954dd398baf2378d5`. Carries on top of `v3.0.0rc23`:
OpenCode first-prompt settle wait (`model_settle_secs`, default 3s) so
per-directory config applies before the session binds a model, and
session-model-mismatch fences no longer charge the attempt loop (#293).
No new event types or payload fields.
Regression 118/118 at the tagged tree on recorded rerun (two
load-timing flakes on the first run under load ~21 from orphaned host
greps, disclosed in the release record); artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc24.md`. No
open items at this cut.

### 5.1 RC23 (historical)

Version `3.0.0rc23`, tag `v3.0.0rc23` (annotated), source
`a3729001afab9c5f0ef781806ae48fe89858a307`. Carries on top of `v3.0.0rc22`:
runner heartbeat stays fresh during synchronous finalization gates via a
background heartbeat thread, gate progress surfaced in `runner status`
(#291), plus probe-based session model assertion stopping/fencing
wrong-model sessions (#292). No new event types or payload fields.
Regression 117/117 across recorded tagged-tree runs (three
load-timing flakes in timing-sensitive files across two runs, each
passing standalone, disclosed in the release record); artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc23.md`. No
open items at this cut.

### 5.1 RC22 (historical)

Version `3.0.0rc22`, tag `v3.0.0rc22` (annotated), source
`ff92e39b9b2fd3821f31a87c0a7935d2f2eeaa56`. Carries on top of `v3.0.0`:
runner heartbeat stays fresh during synchronous finalization gates via a
background heartbeat thread, with gate progress (command/pid/elapsed/child
liveness) surfaced in `codic runner status` (#291). No new event types
or payload fields.
Regression 116/116 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc22.md`. No
open items at this cut.

### 5.1 3.0.0 stable (historical)

Version `3.0.0`, tag `v3.0.0` (annotated), source
`0f8a1aec18492b3db975957f5476debd005be454`. Promoted from `v3.0.0rc21`
after live running, per maintainer authorization 2026-12-22; the only
diff from RC21 is the version string. Carries the full V3 line through
RC21 (advisory scoping, prune, incremental replay, scope-discovery
prompts, and all earlier guarantees). No new event types or payload
fields.
Regression 115/115 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0.md`. No
open items at this cut.

### 5.1 RC21 (historical)

Version `3.0.0rc21`, tag `v3.0.0rc21` (annotated), source
`f2a98e3fec9ce085b6d253bb3ec2cf150593208a`. Carries on top of `v3.0.0rc20`:
scope-discovery prompt alignment (implementers may touch needed files
outside declared scope in both modes, recording expansions as lease-bound
reservations; reviewers never reject solely on file-list membership and
judge out-of-scope changes on their merits). Prompt text only; no new
event types or payload fields.
Regression 115/115 at the tagged tree on recorded rerun (one
load-timing flake in test_validation_sustained on the first run,
disclosed in the release record); artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc21.md`. No
open items at this cut.

### 5.1 RC20 (historical)

Version `3.0.0rc20`, tag `v3.0.0rc20` (annotated), source
`7a87200ab15f910d9aceb84558cdbbde6e041832`. Carries on top of `v3.0.0rc19`:
the independently reviewed runner read prune (skip the
disabled-notification tail in `_sync_decisions`; decisions and enabled
notification behavior unchanged), plus an incremental replay cache in
`Controller.state()` (raw state advanced by suffix events, deep-copied
returns, transact full replay retained). No new event types or payload fields;
rejected snapshot designs remain preserved on their own branch, not
carried. Regression 115/115 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc20.md`. No
open items at this cut.

### 5.1 RC19 (historical)

Version `3.0.0rc19`, tag `v3.0.0rc19` (annotated), source
`58927462b65e18dcd4e2b1dc8e8164867277682c`. Carries on top of `v3.0.0rc18`:
declared-mode opt-in advisory architect scoping ([advisory_scope]
tickets; one automatic attempt per ticket/full digest, journal-projected
retry via attempts clear, exact qualify-op settlement, held tickets
adviseable, claims never gated; v2-compat unchanged). No new event
types or payload fields.
Regression 114/114 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc19.md`. No
open items at this cut.

### 5.1 RC18 (historical)

Version `3.0.0rc18`, tag `v3.0.0rc18` (annotated), source
`d54ccaa6372668e209304132d936de46a0de115b`. Carries on top of `v3.0.0rc17`:
`resource.free` retires orphan windows without lifting their drains
(fail-closed), and every replay reconstructs automatic drains for
still-open windows, so pre-upgrade journals cannot lose drain
protection for an active window (#290). No new event types or payload
fields.
Regression 113/113 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc18.md`. No
open items at this cut.

### 5.1 RC17 (historical)

Version `3.0.0rc17`, tag `v3.0.0rc17` (annotated), source
`5ffabaa21d755a99e0f779ed79d84ce742a5e19a`. Carries on top of `v3.0.0rc16`:
`resource.free` retires orphan window records and lifts their drains,
and `window_open` resumes a same-lease orphaned record while refusing
other tickets under unreconciled orphans (#289). No new event types or
payload fields.
Regression 112/112 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc17.md`. No
open items at this cut.

### 5.1 RC16 (historical)

Version `3.0.0rc16`, tag `v3.0.0rc16` (annotated), source
`9da164a087aaf188cd25722e4c352696af4ee359`. Carries on top of `v3.0.0rc15`:
declared mode also exempts the architect qualification scheduler and
`claim --next` ready filtering, matching claim/_qual_block/_scope_hold
retirement, ending blocked_reservation architect launch loops (#288).
No new event types or payload fields.
Regression 111/111 at the tagged tree on recorded rerun (two timing
flakes on the first run under host load ~18, disclosed in the release
record); artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc16.md`. No
open items at this cut.

### 5.1 RC15 (historical)

Version `3.0.0rc15`, tag `v3.0.0rc15` (annotated), source
`0ba8243cce62aabc6f4a5a5e04f6283038e759cb`. Carries on top of `v3.0.0rc14`:
settled own-window holders defer finalization while their window is
active (lease renews, one prompt per window), and open-window submit
refusals defer instead of infra attempt-failing, so no duplicate
attempt starts beside a live device workload (#287). No new event
types or payload fields.
Regression 110/110 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc15.md`. No
open items at this cut.

### 5.1 RC14 (historical)

Version `3.0.0rc14`, tag `v3.0.0rc14` (annotated), source
`05ccd6629722cd9ad7458f570387cf76306f6e4f`. Carries on top of `v3.0.0rc13`:
settled idle/done workers stop lease renewal (in-flight and queued
waiters excepted), the planned-outage pause is bounded with
own-window holders unpaused, so completed workers finalize and
release drain-gate holdings instead of deadlocking windows (#286).
No new event types or payload fields.
Regression 109/109 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc14.md`. No
open items at this cut.

### 5.1 RC13 (historical)

Version `3.0.0rc13`, tag `v3.0.0rc13` (annotated), source
`8a8a6fbe3e3ec6f4a2d3c3d338f372ad0fd6ad13`. Carries on top of `v3.0.0rc12`:
execution-scoped worker windows pass the same drains_clear gate as
supervisors (opener and queued-for-lane holdings excluded, non-queued
holders gate pre-exec launch) (#285). No new event types or payload
fields. Regression 108/108 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc13.md`. No
open items at this cut.

### 5.1 RC12 (historical)

Version `3.0.0rc12`, tag `v3.0.0rc12` (annotated), source
`6c4cc94d609566ee7c468e68986acd34ced3c24a`. Carries on top of `v3.0.0rc11`:
idle-ended window queue heads are prompted once per headship when the
lane is free, and window supervisor drain gates exclude the opener
and queued-for-lane holdings so queued holders cannot deadlock them
(#284). No new event types or payload fields.
Regression 107/107 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc12.md`. No
open items at this cut.

### 5.1 RC11 (historical)

Version `3.0.0rc11`, tag `v3.0.0rc11` (annotated), source
`1cecf7b07a26e470d2b4b5ecd96861e7592b7642`. Carries on top of `v3.0.0rc10`:
runner liveness observable from every launch mode (pidfile plus
per-tick durable heartbeat, status reports
running/responsive/last_tick/log), a lease-fenced worker escalate verb
opening a notified infrastructure decision without failing the
attempt, decide-by-id resolution for producer-opened decisions, and
documented/injected safe-wait behavior (#283). No new event types.
Regression 106/106 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc11.md`. No
open items at this cut.

### 5.1 RC10 (historical)

Version `3.0.0rc10`, tag `v3.0.0rc10` (annotated), source
`c73249b456b37b77467ffdfc3acbd53e23ef17eb`. Carries on top of `v3.0.0rc9`:
plan application and boot validate objective ticket references against
the journal plus proposal adds before writing `objectives.toml` or
proposing (#282). No new event types or payload fields.
Regression 105/105 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc10.md`. No
open items at this cut.

### 5.1 RC9 (historical)

Version `3.0.0rc9`, tag `v3.0.0rc9` (annotated), source
`27ea481e7fa47ec180a95cf8fe0a84d79b474a13`. Carries on top of `v3.0.0rc8`:
cancelled linked tickets retired from objective progress and gate deps
with scope digest unchanged (#280), and submit plus idle finalization
refusing/deferring while a durable window wait is pending for the
current lease (#281). No new event types or payload fields.
Regression 104/104 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc9.md`. No
open items at this cut.

### 5.1 RC8 (historical)

Version `3.0.0rc8`, tag `v3.0.0rc8` (annotated), source
`b374416d9da7bd39ae72cd937d6c7558dcc0261f`. Carries on top of `v3.0.0rc7`:
live recovery resolvers stay recognized through reconciliation with
duplicate dispatch blocked (#278), and failed resource re-verification
re-quarantines per round with the decision held until verified free
(#279). No new event types or payload fields (derived gen only).
Regression 103/103 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc8.md`. No
open items at this cut.

### 5.1 RC7 (historical)

Version `3.0.0rc7`, tag `v3.0.0rc7` (annotated), source
`52abe19c9fee33cac38a5b8d8b014d54f2b23d4e`. Carries on top of `v3.0.0rc6`:
fair window scheduling (#277) - durable FIFO waiter queue for
execution-scoped windows, a bounded provider-recovery fairness gate
(`window_fairness_secs`, default 900) so back-to-back windows cannot
starve drained-provider assessment work, cooperative yield advisories
(no forced preemption), launch-time drain re-checks closing the
provider admission race, and assessment-first tick order with aging.
Regression 102/102 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc7.md`. No
open items at this cut.

### 5.1 RC6 (historical)

Version `3.0.0rc6`, tag `v3.0.0rc6` (annotated), source
`a4a8141d19655acfe726eb183b8e77006ac2de7b`. Carries on top of `v3.0.0rc5`:
execution-scoped `window.open` applies the lane's declared `drains` in
the same event (#276), lifting exactly the drains it marked after
verified restoration when the lane needs it, and never claiming or
clearing a manual drain. Regression 101/101 at the tagged tree; artifact
checksums, upgrade/compatibility/rollback procedures:
`RELEASE-v3.0.0rc6.md`. No open items at this cut.

### 5.1 RC5 (historical)

Version `3.0.0rc5`, tag `v3.0.0rc5` (annotated), source
`bd45dbee631d329dbe3ac37c8974ecee80d67b1c`. Carries on top of `v3.0.0rc4`:
the E2BIG-safe prompt transport with deterministic launch halts (#271,
`4d01817` reworked in `304c7aa`), the planned-outage idle accounting
(#270, `304c7aa`), and the authorized follow-up corrections: scope-policy
consistency at submission (#272), stale-gate dispatch/corrective handling
(#273), window force-close workload termination with verified-
restoration fencing (#274) - all in `d04d2cb` - and the declared-mode
dispatch/prompt consistency from the policy-consistency audit (#275,
`bd45dbe`). Regression 100/100 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc5.md`. No
open items at this cut.

### 5.1 RC4 (historical)

Version `3.0.0rc4`, tag `v3.0.0rc4` (annotated), source
`9341a109b6bf232a4cd5d6f0e38f5fbdac51c638`. Carries on top of `v3.0.0rc3`:
the window-protocol guidance injected into device-obligated implementer
prompts plus the resource-agnostic wording scrub (`8b0f916`), procedural
amendments (#269, `3625fc0`, `40c0e55`), and acceptance bookkeeping
(`161de10`). Regression 97/97 at the tagged tree; artifact checksums,
upgrade/compatibility/rollback procedures: `RELEASE-v3.0.0rc4.md`.

### 5.2 RC3 (historical)

Version `3.0.0rc3`, tag `v3.0.0rc3` (annotated), source
`cfe781a9de1bd55e2909e21c8389d993ab9464db`. Carries the four field-activation
defect corrections (#263-#266, `bb802b5`) and the execution-scoped
resource-window capability (#267/#268, ADR 0002, `4c9ee59`). Regression 96/96
at the tagged tree; artifact checksums, generic operational validation
evidence, upgrade/compatibility/rollback procedures:
`RELEASE-v3.0.0rc3.md`.

### 5.2 RC2 (historical)

- Version `3.0.0rc2`, release identity: tag `v3.0.0rc2` (annotated), source
  revision `1c6b70451cd499a1d6301f1a155c8617da56b646` on
  `phase5-policy-lifecycle`.
- Carries two independently reviewed defect corrections on top of RC1:
  - `0f93ec4` — `agent_worker/_skill`: the base role discipline now comes
    from the shipped generic pack (`policies/skills/`), not the V2 archive,
    so the platform no longer imposes V2 methodology (file fences,
    smallest-change mandates) on every role launch.
  - `76be4d0` — `objectives/gate_candidate`: a milestone objective with no
    linked tickets is never gated, so empty milestones no longer burn the
    gate retry budget or exclusive device windows.
- Artifacts (built from the tagged tree; `dist/` is gitignored, so these
  checksums are the authoritative record):
  - `codicil-3.0.0rc2-py3-none-any.whl` sha256
    `3f9e679f646dfebb2b768dd0ddce2e14a33126fd72c5a772226830e3c09066d0`
  - `codicil-3.0.0rc2.tar.gz` sha256
    `8f5e4f9e4518ef6c9f5dee293f9e0c348c827b0631f16041e14285e549f84fea`
- Reproducible build:
  ```sh
  git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
  cd codicil && git checkout v3.0.0rc2
  python3 -m venv .venv && . .venv/bin/activate
  pip install build
  python -m build --wheel --sdist
  sha256sum dist/*
  ```
  Toolchain of the recorded build: Python 3.14.10, `build` 1.6.1 (isolated
  build environment), setuptools 84.2.1 (per the wheel's `WHEEL` Generator
  metadata). The archive is not bit-reproducible (build timestamps are
  embedded), so a fresh build from the same source can differ in these
  digests; they identify the recorded build, not the source tree.
- Regression evidence at `1c6b704`: full suite 89/89 green (2026-12-15),
  including the tests added by both fixes (`tests/test_fleet_context.py`,
  `tests/test_m8_acceptance.py`). The packaged wheel was unpacked and
  verified to contain both fixes and correct `3.0.0rc2` version metadata.
- Both console scripts (`codic`, `codic-fleet`) install and run from the
  wheel.
- Note: the module-docstring correction in `lib/codic/__init__.py` (this
  commit) postdates the tag and rides the next cut; it does not change the
  RC2 artifacts above.

### 5.3 RC1 (historical)

Superseded by RC2. Original evidence retained:

- Version `3.0.0rc1` (tag `rc-3.0.0rc1`, source `c6e056c`).
- `codicil-3.0.0rc1-py3-none-any.whl` sha256
  `fdbbdfbf0b50f51c2f143c4c9704bd4c77cd53e4901d9de7a5b6a402e94a5fea`
- `codicil-3.0.0rc1.tar.gz` sha256
  `1929ba0e1c6d0542ca3667e3cf5107fa127ab34be4a17f5a5ace5d3fd20cb3e1`
- Built with setuptools 84.2.1 / wheel 0.48.0, Python 3.14.10. Both console
  scripts (`codic`, `codic-fleet`) install and run from the wheel.

### 5.4 Post-RC2 field work (released in RC3)

Two commits postdated `v3.0.0rc2` and are now carried by `v3.0.0rc3`:

- `bb802b5` - field-activation hardening for #263 (server-side session abort
  hook + `codic-fleet abort`), #264 (review-context diff elision), #265
  (early project-acceptance warning), #266 (automatic quarantine
  re-verification). 17 new tests.
- `4c9ee59` - execution-scoped resource windows (#267/#268, ADR 0002):
  lease-authenticated `codic window open|close|status`, submit gate while a
  window is open, reconciler force-close sweep, per-resource opt-in
  (`window_scoped`). 12 new tests. Deterministic suite 96/96.

Real-agent operational demonstration of the window capability (disposable
project, CPU-only, dedicated Herdr workspace, local model server): three
real opencode agents claimed concurrently against one exclusive
window-scoped lane; two device-flagged agents serialized on the lane
through `window open/close` (one acquiring and releasing twice, hooks
journalled per cycle); all three completed the full native pipeline
(review, approval, integration) to `done`. Evidence retained under
`/home/fatal/v3-validation/win-demo/` (`EVIDENCE.txt`).

## 6. Real-agent Herdr validation

The Herdr path is proven to spawn real worker panes and dispatch real
processes on an isolated named session. The deterministic worker completes the
full autonomous loop, session rotation, and crash recovery in the mock-backed
sustained test. A real-LLM agent run through Herdr panes on a disposable
project remains a manual step to run in a clean window (no GPU contention with
the inference services); it does not gate this review per the standing
directive that a blocked heavy validation does not block the assignment.

**Real-agent operational qualification is outstanding.** No end-to-end run with
real LLM agents has been completed on this branch. The comprehensive real-agent
Codicil demonstration is assigned to the Ninox integration agent and is the
remaining production-readiness requirement. Until that demonstration passes,
RC2 carries deterministic and mock-backed evidence only.

## 7. Maintenance finding: role-skill fallback can silently restore V2 methodology

`agent_worker._skill()` (commit `0f93ec4`) resolves role discipline text by
trying `policies/skills/<role>.md` first, then falling back to
`codicil-v2/skills/<role>.md`. The V2 archive text prescribes V2 methodology
(file fences, smallest-change mandates) that V3 policy forbids the platform
from imposing. Today every launched role is covered by the generic pack, so
the fallback is inert. But if a generic pack file is ever deleted, renamed, or
a new role is added without a pack entry, the fallback silently reintroduces
V2 methodology into that role's launch prompt, with no signal in the journal
or `codic doctor`. `tests/test_fleet_context.py::t_base_role_skill_is_generic_pack`
guards the current five roles only; it cannot see a future role that exists
only in the archive.

Recommended follow-up (not scheduled, no live exposure today): drop the V2
fallback entirely (return empty text when the generic pack lacks the role), or
make the fallback loud, for example a doctor warning when a launch resolves to
the archive.

## 8. What remains before live cutover

1. Maintainer review and approval of this report and `NINOX-EFFECTIVENESS.md`.
2. Re-run the cutover rehearsal on the live-state copy and record the measured
   duration (the fixture timing is a lower bound).
3. The separate maintainer decision authorizing production migration
   (migration-validation §1 item 5, §8).

No destructive step against live state has been taken or is implied by this
report.
