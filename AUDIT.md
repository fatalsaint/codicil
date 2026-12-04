# Codicil V2 — implementation audit against SPEC.md

Audit date: 2026-12-03. Basis: current repository contents only. Prior milestone
reports, test counts and recollections were **not** trusted. `SPEC.md` was not
modified. No fixes were applied during this audit.

## Revalidation — 2026-12-04 (HEAD 84e0561)

The body below is the original audit, a pre-remediation snapshot: it landed in
the same commit (`505edf8`) as most of the fixes it demanded. Each finding was
re-verified against current HEAD by reading the code paths and re-executing the
CLI on a fresh `codic init`. Statuses:

**Closed** (P0 and P1 in full, plus §4 and P2-10):

- Real agent adapter (`agent_worker.py`): `opencode`/`omp`/`claude`/`codex`
  launched per `[coding_agents.<kind>]`; `CODIC_EXECUTION` routes real vs
  mock; proven live on a real Herdr fleet (sampler): every stage submitted
  through the embedded controller-issued CLI command.
- Git integration wired into the operator path: `cmd_run` constructs
  `GitMergeBackend` (`cli.py:210`); live merges verified against real Git
  history.
- Packaging (`pyproject.toml`, `pip install -e .`) and README, now a
  key-level configuration reference for every option the loaders accept.
- `codic init` scaffolds commented `capacity.toml`, `policy.toml`,
  `objectives.toml` and a `SPEC.md` template, never overwriting (`paths.write_defaults`).
- SPEC→tickets bootstrap: `codic plan --from SPEC.md` runs a temporary
  planner agent; `codic boot` plans, applies, and starts the background
  runner with pidfile/log. Planner and runner reconcile after restart.
- Live config reload: `Runner.tick` re-reads capacity/policy every pass and
  keeps the last good config on a malformed edit (`runner.py:144-148`,
  `Controller.reload_config`); laws/objectives re-read per operation.
- Reviewer/approver selection honors `strict_family_separation`
  (`runner.py:704/771/1170/1213`).
- Top-level `codic start|pause|resume|drain|stop` (verified exit 0) and
  `codic runner status|stop`.
- `codic decisions`/`decide`, `codic policy show|validate|apply`,
  `codic law validate|explain` all present.
- Write-scope enforcement: the committed diff is scanned against declared
  `files` before merge and fails closed (`runner._scope_violation`);
  `ticket amend --file` exists; worktrees are real isolated clones.
- Bootstrap planner agent launches as a named temporary Herdr agent;
  judgment/authority laws are injected into implementer, review and approval
  prompts (`agent_worker._laws_text`).
- Real execution evidence now exists (§12): the live sampler fleet ran full
  implement→review→approve→merge→gate cycles plus a protocol fence
  (reviewer pane killed mid-work → `worker.end` fence, guard bump,
  re-dispatch, clean acceptance — no false verdict).

**Not defects / by design** (§13.9, §7 runtime probing, §9 secrets, §3 internal verbs):
`plan apply --file` default actor `planner` requires standing authority —
intentional (`controller.propose`); provider availability is config-driven per
SPEC (the restart requirement the audit cited was the missing live reload, now
fixed); stdout secret redaction remains out of scope per SPEC's own sandbox
note; `worker|reviewer|approver` stay internal verbs driven by `run`/`boot`.

**Still open** (the only gaps surviving revalidation):

1. §13.8 `codic law apply` with an empty `laws/` still refuses with
   "law revision 0 is not newer than 0" (re-executed on a fresh init).
2. §14 P2-12: no automated real-session Herdr integration test;
   `tests/test_herdr.py` still drives a fake `herdr` binary and `FakeAgents`.
   Live-backend behavior is demonstrated manually, not asserted in CI.
3. §14 P2-11: the SPEC fault matrix is unit-tested at crash boundaries
   (`test_m1.py:182`, `test_m10_merge.py`, `test_correctness_repairs.py`) but
   no scripted operator acceptance run with captured artifacts exists in-repo.

## Method

Findings come from (a) reading the current source, and (b) executing the
`codic` executable and recording real output. Key executions:

```
codic --version                          -> 2.0.0-m0
codic init                               -> creates dirs; capacity.toml/policy.toml/objectives.toml ABSENT
codic plan --from SPEC.md                -> argparse: unrecognized arguments
codic boot|start|drain|decisions|policy validate|law validate|law explain|runner  -> argparse: invalid choice
codic run --backend mock --max-ticks 25  -> ticket 1 => done, commit "c-1-e1", merge_commit "merge-c-1-e1";
                                            repo `git log` still only "seed"; no source written
codic law apply (no law files)           -> "refused: law revision 0 is not newer than 0"
codic plan apply --file p.json           -> refused (default actor role "planner"; needs maintainer/authority)
grep -R opencode|codex|claude|agent_worker|agent_model repo -> NO MATCHES
```

### Classification legend

- **IMPLEMENTED** — code path exists, is wired to an operator command, and executes.
- **PARTIAL** — exists but is not fully integrated, or completes only part of the behaviour.
- **INTERNAL_ONLY** — implemented in code but has no operator-facing workflow (not reachable as a normal `codic` command, or requires undocumented internal env).
- **SIMULATED** — the operator path runs, but against mocks/fakes rather than the real external effect.
- **MISSING** — no code and no command.
- **BROKEN** — present but fails to do what it claims.

### Verification-mode legend (per requirement): REAL / MOCK / FAKE / NONE.

---

## Headline verdict

The **control plane core is real**: durable single-writer event journal, atomic
claims, leases/fencing, dependency scheduling, review→approval→merge lifecycle,
evidence digests, laws/policy/objectives/planning, and a Strangler-style Herdr
pane adapter. These run and are exercised (source + CLI).

The **end-to-end operator product does not exist yet**. A new user cannot
install it, cannot initialize a working config, cannot bootstrap tickets from a
`SPEC.md`, and cannot run real AI agents. The only end-to-end run available
completes work with **fake commits and a file-based merge backend**; no source
is written and no Git integration occurs. The "actual agents through Herdr"
acceptance is **not met**.

Primary blockers, in order: no install/docs; no config on init; no SPEC→tickets
bootstrap; worker is `mock_worker` (no agent adapter anywhere in the repo); the
default merge backend is `MockMergeBackend`; capacity/policy are loaded once
(no live reload).

---

## 1. New-user workflow (audit focus)

| # | Step | Status | Evidence |
|---|------|--------|----------|
| 1 | Install Codicil | **MISSING** | No README, INSTALL, `pyproject.toml`, `setup.py`, `Makefile`, or `requirements.txt` (all ABSENT). `bin/codic` is an in-repo script that injects `../lib` into `sys.path`; there is no packaging or install step. |
| 2 | Initialize a new project | **PARTIAL** | `codic init` (`cli.cmd_init` → `paths.Codic.ensure`) creates empty `laws/ contracts/ state/{events,evidence,intents,locks,sessions,snapshots,tickets}` but writes **no** config files (verified: capacity/policy/objectives ABSENT after init). |
| 3 | Configure models, roles, capacity, policies | **PARTIAL** | Loaders exist (`capacity.Capacity.load`, `policy.Policy.load`, `objectives.load`, `laws.load`) and `codic policy` prints the loaded policy. There are no default/example configs, no `codic policy validate`/`apply`, no `codic law validate <file>`, and no config reference doc. Users must hand-author TOML with no schema documentation. |
| 4 | Bootstrap from SPEC.md | **MISSING** | `codic plan` exposes only `apply|status|trigger` with `--file <json>`; `--from SPEC.md` is rejected by argparse. There is no SPEC parser and no `codic boot`. |
| 5 | Start the autonomous runner | **PARTIAL** | `codic run` (`cli.cmd_run` → `runner.Runner.run`) is a **foreground** loop. No `codic boot`, no background/daemon start, no runner stop/control. `--backend` defaults to `mock`. |
| 6 | Launch actual AI agents through Herdr | **MISSING** | `codic run --backend herdr` uses `HerdrBackend` (`backend.py:153`) to create panes, but `codic worker/reviewer/approver` dispatch to `mock_worker` (`cli.py:148-160`). No adapter invokes `opencode`, `codex`, or `claude`; grep across `lib bin scripts tests` finds **zero** references. |
| 7 | Implement, review, approve, integrate | **SIMULATED** | `cli.cmd_worker/reviewer/approver` → `mock_worker` (no LLM). `Runner` default merge is `MockMergeBackend` (`runner.py:64`); `cmd_run` never passes `GitMergeBackend`. Executed run produced `commit="c-1-e1"`, `merge_commit="merge-c-1-e1"`, repo `git log` only `seed`. |
| 8 | Monitor progress and manage fleet | **PARTIAL** | Working: `status`, `board`, `ticket show`, `resources`, `policy`, `objectives`, `blockers`, `doctor`, `events`, `plan status` (all exit 0). Gaps: admission control only under nested `codic fleet {start,pause,resume,drain,stop}` (no top-level `codic start/...`), no `codic decisions`/`decide`, no live config reload. |
| 9 | Stop and restart without losing state | **PARTIAL** | Journal replay + idempotent `op_id` + lease fencing are implemented (`fs.durable_append`, `fs.single_writer`, `Controller._transact`) and exercised by the run (13 events, replay-safe). But there is no operator command to stop the (foreground) runner, and `fleet stop` only sets admission. |

**Conclusion:** steps 1, 4, 6 are absent; 2, 3, 5, 8, 9 are partial; 7 is
simulated. There is no operable new-user path from install to real agents.

---

## 2. SPEC §2 — Roles and authority

| Requirement | Source | CLI | Integrated | Mode | Status |
|---|---|---|---|---|---|
| Role configs: model/harness, concurrency, cost, resources, independence | `capacity.Capacity` (roles/models/providers/resources/pairings) | via `capacity.toml` | Yes for scheduling | MOCK | **PARTIAL** — no agent harness mapping; reviewer/approver independent model selection works, but the selected model is only recorded, never used by a real worker. |
| Independence: no self-review; pairing; strict family | `controller._check_independence` | implicit in `verdict`/`approve` | Yes | REAL (logic) | **IMPLEMENTED** (mechanical). Note: runner's differ-set ignores `strict_family_separation=false` when choosing reviewer models (`runner._dispatch_reviews`), so same-family-only configurations hold reviews. |
| Agents may recommend amendments; only controller commits | `controller.propose`/`amend_ticket` | `plan apply`, `ticket amend` | Yes | REAL (logic) | **IMPLEMENTED**. |
| Bootstrap agent proposes plan then exits | none | `plan apply --file` (operator/hand) | No agent | NONE | **MISSING** — no bootstrap/planner agent is launched; proposals are supplied by a human via JSON. |

---

## 3. SPEC §3 — Maintainer experience (required command table)

| SPEC operation | Command | Status | Evidence |
|---|---|---|---|
| Initialize from documents | `codic init` / `codic plan --from SPEC.md` | init PARTIAL, `--from` **MISSING** | `plan --from` → argparse error. |
| Start/pause/resume/drain/stop fleet | `codic start|pause|resume|drain|stop` | **MISSING** top-level | Only `codic fleet {start,pause,resume,drain,stop}` exists. |
| Inspect status/queue/blocked/evidence/resources | `status`, `board`, `ticket show`, `resources` | IMPLEMENTED | all exit 0. |
| Prioritize/create work | `ticket prioritize <id> <name>`, `ticket add` | prioritize **MISSING**; `ticket priority <id> <int>` exists; `ticket add` IMPLEMENTED | `ticket prioritize` → invalid choice. |
| Versioned ticket amendment | `ticket amend 42 --file` | PARTIAL | `ticket amend` exists with inline flags only; no `--file`. |
| Requeue/hold/cancel with reason | `ticket requeue|hold|cancel` | PARTIAL | Present but as **top-level** `codic requeue|hold|resume|cancel`, not under `ticket`; `hold` requires `--reason` (SPEC example omits it). |
| View/resolve exceptional decisions | `codic decisions`, `codic decide <id>` | **MISSING** | `codic decisions`/`decide` → invalid choice. `codic blockers` provides the underlying data. |
| Inspect/change policy | `law list|explain|validate|apply`; `policy validate|apply` | PARTIAL | `law list|apply|history` exist; `law explain`, `law validate <file>`, `policy validate/apply` **MISSING**. `law apply` with no law files fails ("revision 0 not newer than 0"). |
| Set standing resource/spend authority | `policy apply` | **MISSING** | `codic policy` only prints; no validate/apply. |
| Audit/recover | `events`, `doctor`, `reconcile` | IMPLEMENTED | all exit 0. |

`worker`, `reviewer`, `approver`, `merge` are exposed as CLI verbs but are
**INTERNAL_ONLY**: they require undocumented `CODIC_*` env vars and are not
operator workflows.

---

## 4. SPEC §4 — Laws, policy, evidence

| Requirement | Source | CLI | Integrated | Mode | Status |
|---|---|---|---|---|---|
| Mechanical laws enforced by code, fail closed | `laws.load`, `laws.max_attempts`; used in `controller.claim` | `law list|apply` | Yes (max_attempts only) | REAL | **PARTIAL** — only `max_attempts` is a supported rule; other mechanical rules are rejected at load. Enforcement at claim is real. |
| Judgment laws appear in review context | none | — | No | NONE | **MISSING** — no code injects judgment laws into any review prompt; reviews are mock. |
| Authority laws gate privileged actions | `policy.Policy` (spend/amend) | `policy` (show) | Partial | REAL | **PARTIAL** — spend/amend authority is implemented in policy, but law files of `kind: authority` are loaded and otherwise unused. |
| Law lifecycle: validate→diff→apply→record→recompute | `controller.apply_law`, `cmd_law` | `law apply` | Partial | REAL | **PARTIAL** — records immutable revision; no `validate`/`explain`, no impact/diff, no notify/recompute of affected jobs on change. |
| Evidence content-addressed, immutable | `evidence.store`, `controller.submit`/`verdict`/`approve` | implicit | Yes | REAL | **IMPLEMENTED** — digest stored and bound by verdict/approval. |

---

## 5. SPEC §5 — Text-first durable state

| Requirement | Source | Status | Evidence |
|---|---|---|---|
| Append-only event journal, one file per seq | `journal.Journal` | **IMPLEMENTED** | `read` rejects gaps/corrupt/invalid; exercised (13 events). |
| Durable commit: temp + fsync + O_EXCL rename + dir fsync | `fs.durable_append` | **IMPLEMENTED** | source documents fsync-before/after; exercised. |
| Single-writer flock; reject multiple controllers | `fs.single_writer`; used in `Controller._transact` | **IMPLEMENTED** | source. |
| Idempotent `op_id`; repeated command returns prior result | `Controller._transact` (op_results) | **IMPLEMENTED** | source + run. |
| Never overwrite a committed event | `durable_append` O_EXCL | **IMPLEMENTED** | source. |
| Projections regenerated, not authoritative | `projections.render`, `board` | **IMPLEMENTED** | `codic board` exit 0. |
| Explicit apply/import for contracts & laws | `plan apply`, `law apply`, `migrate` | **IMPLEMENTED** (law apply caveat above) | CLI. |

---

## 6. SPEC §6 — Scheduling and lifecycle

| Requirement | Source | CLI | Integrated | Mode | Status |
|---|---|---|---|---|---|
| Canonical lifecycle proposed→…→done | `model`, `controller.claim/submit/verdict/approve/merge_*` | claim/submit/verdict/approve/merge | Yes | REAL (transitions) | **IMPLEMENTED** (states). |
| Dependency DAG + eligibility + acyclicity | `eligibility`, `model.deps_done` | claim | Yes | REAL | **IMPLEMENTED**. |
| Review/approval bound to commit+contract+evidence; stale verdict refused | `controller.verdict`/`approve`/`merge_start` | verdict/approve | Yes | REAL | **IMPLEMENTED**. |
| Serialized merge; intent-before-git; Git-verified completion | `merge.MergeBackend`, `runner._merge` | `codic run` (merge) | Partial | **SIMULATED** | **PARTIAL** — intent-before-action + verify-before-done exist, but the default backend is `MockMergeBackend` (file of commits). `GitMergeBackend` exists (`merge.py:67`) but is **never constructed** by `cmd_run` or any demo; grep confirms no test uses it. No agent pushes to the branch. |
| Rejection preserves commit/findings; requeue | `controller.verdict`(reject→proposed), `requeue` | verdict/requeue | Yes | REAL | **IMPLEMENTED**. |

---

## 7. SPEC §7 — Resource and worker lifecycle

| Requirement | Source | CLI | Integrated | Mode | Status |
|---|---|---|---|---|---|
| Fungible pool; concurrency derived from journal | `capacity.usage_from`, `Controller.claim`/`worker_start` | via config + run | Yes | REAL | **IMPLEMENTED**. |
| Herdr launch/rotation/reconciliation; explicit pane, no focus steal | `backend.HerdrBackend` | `run --backend herdr`, `reconcile --backend herdr` | Yes (panes) | **FAKE-tested** | **PARTIAL** — pane creation/reconcile is real code, but `tests/test_herdr.py` drives it against a **fake `herdr` binary**; the worker placed in the pane is `mock_worker`. |
| Generic external resources; hooks; quarantine; restore-before-free | `resources`, `supervisor`, `runner._resources` | `resources`, `resource drain|resume` | Yes | REAL | **IMPLEMENTED** (ledger + detached bash-hook supervisor). |
| Provider availability/quota/fallback gates eligibility | `capacity.model_usable` | via config | Yes | REAL (config) | **PARTIAL** — decisions are config-driven (`available`, `quota`); no runtime probing, and no live reload, so a provider outage requires a restart to take effect. |
| Model selection across multiple authorized models | `capacity.select_model` | via config | Yes | MOCK | **PARTIAL** — selection is real; the chosen model is not used by any real worker. |

---

## 8. SPEC §8 — Progress, budgets, adaptive planning

| Requirement | Source | CLI | Integrated | Mode | Status |
|---|---|---|---|---|---|
| Bounded unsuccessful-repair limit (not lifetime) | `laws.max_attempts`, `claim` | law | Yes | REAL | **IMPLEMENTED**. |
| Monetary budget separate from concurrency/quota | `policy.budget_allows`, `claim` | `policy` | Yes | REAL | **IMPLEMENTED** (guard); no metered models configured anywhere. |
| Objective advancement derived from done work, idempotent | `objectives` | `objectives` | Yes | REAL | **IMPLEMENTED** (but "done" is simulated at integration). |
| Stagnation deduped + auto-resolved | `blockers`/`objectives` | `blockers`, `doctor` | Yes | REAL | **IMPLEMENTED**. |
| Exhaustion check (resource waits/active work ≠ exhaustion); loop guard | `planning.exhausted`, `trigger_signature`, `controller.needs_planning` | `plan status/trigger` | Yes | REAL | **IMPLEMENTED**. |
| Planner/architect invoked when needed; in-scope auto-accepted | `controller.propose` | `plan apply --file` | Partial | NONE (no agent) | **PARTIAL** — proposal application + authority are real, but no short-lived planner/architect agent is ever launched; proposals are human-authored JSON. |

---

## 9. SPEC §9 — Reliability and security

| Requirement | Source | Status | Note |
|---|---|---|---|
| Single-writer; no double ownership; fencing | `fs.single_writer`, `_fence`, epoch | **IMPLEMENTED** | source + run. |
| Intent-before-external-action; crash recovery | `intents.Intents`, `reconciler` | **IMPLEMENTED** | source; exercised partially by run. |
| Auditable by actor/role/op/ticket/evidence | event envelope (`events.make`) | **IMPLEMENTED** | `codic events`. |
| Enforce write scopes; worktree isolation; scan changed paths pre-merge | `planning.write_conflict` only | **PARTIAL/MISSING** | Write-conflict is checked at plan/claim level only; no isolated worktrees, no changed-path scan before merge (mock merge never integrates). |
| Secrets not logged; scoped credentials; gate immutability | none | **MISSING** | Not implemented; SPEC itself notes a policy file cannot sandbox host shell. |

---

## 10. SPEC §10 — Delivery and acceptance

| Requirement | Status | Evidence |
|---|---|---|
| M0 state/CLI, locking, atomic claims | **IMPLEMENTED** | source + run. |
| M1 worker lifecycle, Herdr, leases, rotation, restart reconcile | **PARTIAL** | panes real (fake-tested); workers mock; leases/rotation implemented. |
| M2 verification + integration | **PARTIAL/SIMULATED** | lifecycle + binding real; integration via `MockMergeBackend`; no real Git. |
| M3 resources | **IMPLEMENTED** | ledger + hooks + supervisor + quarantine. |
| M4 laws/policy/authority/objectives | **IMPLEMENTED** (max_attempts + policy + objectives) | source + `blockers/doctor/objectives` exit 0. |
| M5 bootstrap/adaptation | **PARTIAL** | exhaustion + proposals real; no planner agent; no SPEC bootstrap. |
| M6 usability/migration | **PARTIAL** | `doctor` + `migrate` exist; no README/runbook-reachable install; TUI absent (allowed). |
| "First vertical demonstration … then demonstrate Herdr with actual authorized agents" | **NOT MET** | demo uses `mock_worker` in real panes; zero real-agent code. |
| "Required later acceptance" (kill/restart boundaries, injected faults, real evidence) | **NOT DEMONSTRATED** | Only unit-style tests exist; not executed as operator acceptance. |

---

## 11. Documentation, installation, configuration audit

- **README.md: ABSENT.** No getting-started, command reference, or config reference anywhere in the repo.
- **Install instructions: ABSENT.** No packaging metadata; the tool is not installable (`bin/codic` assumes an in-repo `../lib`).
- **Configuration: undocumented.** `capacity.toml`, `policy.toml`, `objectives.toml`, `laws/*.md` schemas are only discoverable by reading source. `codic init` does not scaffold them.
- **Agent adapters: ABSENT.** No module invokes a real agent; `demo_herdr.py`'s docstring claims "swapping in a real agent harness is a capacity.toml [harness] change, not a code change" — this is **BROKEN as a claim**: no code reads a harness `agent` key or shells out to an agent.
- **Code comments:** module-level docstrings are generally good and accurate about the *control plane*; operator commands are largely undocumented in `--help` beyond argparse defaults.

---

## 12. Verification audit (real vs mock)

| Suite/file | What it actually verifies |
|---|---|
| `tests/test_m0..m6.py`, `test_pools.py` | Control-plane logic against `MockBackend` + `MockMergeBackend`. Real durability/fencing logic, **simulated** external effects. |
| `tests/test_herdr.py` | `HerdrBackend` argv/behaviour against a **fake `herdr`** script. No real pane, no real agent. |
| `scripts/demo_pilot.py` | Deterministic, in-process; exercises operator surface; mock backend. |
| `scripts/demo_herdr.py` | Real Herdr panes **+ mock workers** + `MockMergeBackend`; requires a live Herdr session. |

No test or script anywhere invokes `opencode`, `codex`, `claude`, or
`GitMergeBackend`. Therefore no executed evidence exists for real agent
implementation, real review, real approval, or real Git integration.

---

## 13. Defects and limitations (observed)

1. **No real agent path (blocking).** `cmd_worker/reviewer/approver` hardwire `mock_worker`; no harness→agent adapter; `grep` finds none.
2. **Fake integration by default (blocking).** `Runner` uses `MockMergeBackend`; `GitMergeBackend` is dead code in the operator path; a "done" ticket leaves the repo untouched.
3. **No bootstrap from SPEC.md (blocking).** `plan --from` unsupported; no `boot`.
4. **No install / no docs (blocking for a new user).** README, packaging, config reference all absent.
5. **`init` writes no config.** New users start with empty dirs and an undocumented schema.
6. **No live config reload.** `Controller.__init__` loads `capacity`/`policy` once (`controller.py:65-66`); `Runner` holds that instance, so edit-then-run does not apply; model/capacity/provider changes need a full restart. (Laws and objectives *are* re-read per call.)
7. **Reviewer selection ignores `strict_family_separation=false`.** `runner._dispatch_reviews`/`_dispatch_approvals` always pass the impl/review families as "differ", so an all-same-family config holds reviews forever instead of falling back to identity-only independence.
8. **`law apply` fails with zero law files** ("revision 0 is not newer than 0") and cannot apply a specific `<file>`.
9. **`plan apply` defaults actor role to `planner`**, so a plain-file proposal is refused unless `--role maintainer` or standing authority is configured — undocumented.
10. **Admission commands are nested** under `fleet`; the SPEC's top-level verbs are absent.
11. **No runner lifecycle control.** `run` is foreground; no start/stop/status of the runner process; `fleet stop` only fences admission.
12. **`demo_herdr.py` overstates capability** (docstring says a harness config swap yields real agents; it does not).

---

## 14. Prioritized remediation list

**P0 — required before any acceptance pilot**
1. Add a real agent adapter (`agent_worker`): read `[harness].agent` + per-model `agent_model`, invoke the agent (e.g. `opencode run --model … --auto`) for worker/reviewer/approver, commit real changes, submit the real SHA, and record real evidence. Dispatch from `cmd_worker/reviewer/approver`.
2. Wire real Git integration into the operator path: `codic run` (or `boot`) must use `GitMergeBackend` against the project checkout; verify `git merge-base --is-ancestor` before `done`.
3. Add install + docs: `README.md` (install, quick start, command + config reference) and packaging (`pyproject.toml`/`pip install -e`), so `codic` is a normal executable.
4. Make `codic init` scaffold commented `capacity.toml`, `policy.toml`, `objectives.toml` and a `SPEC.md` template (never overwriting existing files).

**P1 — required for the new-user bootstrap/run loop**
5. Implement SPEC→tickets: `codic plan --from SPEC.md [--apply]` (deterministic structured-SPEC parser) and `codic boot` (bootstrap tickets, then launch the runner in the background with a pidfile/log).
6. Implement live config reload: re-load capacity/policy each runner tick (prospective only); keep last-good on a malformed edit and surface a blocker.
7. Add top-level `codic start|pause|resume|drain|stop` and a runner stop/status command.
8. Add `codic decisions` / `codic decide` (over the existing blockers), `codic policy validate|apply`, `codic law validate <file>` / `law explain <id>`.
9. Fix reviewer/approver selection to honour `strict_family_separation=false`, and fix `plan apply`'s default actor/`law apply` with zero laws.

**P2 — fidelity and evidence**
10. Wire write-scope enforcement to real isolated worktrees and a changed-path scan before merge.
11. Inject/execute the SPEC's fault matrix (kill before/after journal commit and external launch, etc.) as an operator acceptance run, with captured artifacts.
12. Convert the Herdr test to a real-session integration test (currently a fake binary).

---

## 15. What is real vs simulated (one-glance)

| Capability | Real now | Simulated now |
|---|---|---|
| Event journal, locking, fencing, idempotency | ✅ | |
| Lifecycle, dependency scheduling, independence checks | ✅ | |
| Objectives, blockers, planning loop-guard | ✅ | |
| Resource ledger + hooks + quarantine | ✅ | |
| Herdr pane adapter | code ✅ (fake-tested) | worker in pane |
| Implementation / review / approval | logic ✅ | agents (mock) |
| Git integration | `GitMergeBackend` code ✅ (unused) | merge (file-based) |
| Bootstrap from SPEC.md | | ❌ missing |
| Install / README / config scaffold | | ❌ missing |
| Live config reload | | ❌ missing |

**Bottom line:** the deterministic control plane is substantially built and
executes; the product-level workflow a new user needs — install, configure,
bootstrap from a spec, launch real Herdr agents, and integrate real Git
commits — is not yet operational.
