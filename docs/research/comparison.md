# Codicil vs Superpowers, EGM, Spec Kit, OpenSpec

Research date 2026-11-14. Per-tool facts: `docs/research/{superpowers,egm,spec-kit,openspec}.md`,
every claim cited to primary sources there. This file only compares.

## Positioning in one line each

| tool | the one sentence |
| --- | --- |
| **Codicil** | the operational state layer for a fleet of agents that work across sessions: who is doing what, what was decided, what was proven, machine-checked. |
| **EGM** (google/elephant-goldfish-model) | spec-driven design and review: an Elephant drafts specs with context, zero-context Goldfish review them, a human approves, then your coding agent implements. |
| **OpenSpec** (Fission-AI) | a planning layer over git: requirements as Markdown specs, changes as delta-spec folders, archive merges deltas into the source of truth. |
| **Spec Kit** (github) | GitHub's SDD toolkit: constitution → specify → plan → tasks → analyze → implement → converge, run as `/speckit.*` prompts inside 43 agent CLIs, with a YAML workflow engine for headless runs. |
| **Superpowers** (obra) | Markdown workflow skills (brainstorm → spec → plan → subagent execution → review) by Jesse Vincent/Prime Radiant: the session is a controller dispatching fresh implementer+reviewer per task, with an append-only ledger as the recovery map. |

## The structural difference

The four external tools all govern **what to build and how to specify it**
(design-time artifacts: specs, proposals, constitutions, plans). Codicil
governs **who is doing what right now, what was decided, and what was
proven** (run-time state: queues, ledgers, gates, verdicts, wakes). They are
not rivals in the same slot; the honest question is which mechanisms Codicil
shares, lacks, or uniquely has.

## Axis comparison

### State model

| | state | format | write control | budgets |
| --- | --- | --- | --- | --- |
| Codicil | L0 law+census / L1 board / L2 tickets+evidence+ledger; directory-is-state | Markdown + frontmatter, own git history | per-role write table (who may touch what), enforced by `codic check` | I1/I12 token budgets enforced |
| EGM | design docs + review reports in repo | plain Markdown | "convention, and nothing enforces it" (their words) | none |
| OpenSpec | `specs/` source of truth + `changes/` deltas | plain Markdown + one YAML | none; "no approval gate, no special edit mode" | none |
| Spec Kit | constitution + per-feature `specs/NNN/` artifacts + tasks checkboxes | plain Markdown + local JSON pointer | agent writes everything; human review between steps is convention | none (analyze caps findings at 50, not a budget) |
| Superpowers | specs+plans in `docs/`; disposable `.superpowers/sdd/<plan>/` scratch with append-only `progress.md` ledger | plain Markdown + git | controller appends ledger; implementer writes only its report; `task-done` records completion only on test exit 0 | no state budgets; CI fails SKILL.md ≥ 20 KB (compaction truncation limit) |

### Orchestration

| | standing agents | dispatch | wake/watchdog | concurrency |
| --- | --- | --- | --- | --- |
| Codicil | named roster on herdr/tmux, per-role counts/models | `codic dispatch` = ticket id + delta + budget, capped | detached jobs register wake before launch; 30-min silence watchdogs, `codic report` disarms | parallel workers, exclusive-resource windows |
| EGM | none; per-stage throwaway subagents | fixed 5-stage review pipeline | none; humans drive every transition | fan-out/fan-in inside one review |
| OpenSpec | none | none; one human + one chat | none | per-change folders, "one change, one owner" |
| Spec Kit | none in core; `[P]` markers + free-form subagent prompts | YAML workflow engine: headless `command` dispatch, fan-out `max_concurrency`, resumable runs | nothing wakes anyone; human or engine drives every step | fan-out over tasks; concurrent agents race the feature pointer (explicit NO_PERSIST flag) |
| Superpowers | none standing; controller session + fresh subagents per task, nested dispatch forbidden | brief-file path + interfaces + report contract (<15-line DONE/BLOCKED status) | none; bounded 5–10 min waits notice lost children only while the controller lives | parallel dispatch for independent problems; parallel implementers on one plan forbidden |

### Enforcement

| | gates | mechanical checks | holdout |
| --- | --- | --- | --- |
| Codicil | frozen gates + sha256 pins; unpinned passes unquotable | `codic check` I1–I12 incl. ledger hash chain | scenarios invisible to implementers, I8 leak grep |
| EGM | rubric files + human checkpoints, 1 re-audit cap | none on user projects (CI tests the plugin itself) | none (fresh-eyes review is the analogue) |
| OpenSpec | deliberately none: "enablers, not gates" | `validate` structure + `--archived` checkbox check | none |
| Spec Kit | constitution check (agent-judged), checklists as soft gates, workflow `gate` = human pause | prerequisite scripts exit 1; converge = "completion claims are not evidence" but LLM-judged | none |
| Superpowers | TDD Iron Law, verification-before-completion Iron Law, brainstorm HARD-GATE, task review hard gate — all prompt-enforced | `task-done` gates the completion line on test exit 0; workspace plan-path marker; review-package BASE check | none |

### Lifecycle across sessions

| | boot | compaction/restart | audit |
| --- | --- | --- | --- |
| Codicil | boot-from-disk law: STATE.md + role skill, wired into AGENTS.md | designed for it: L0/L1/L2 + roster + watchdogs all on disk | append-only ledger, prefix hash chain, supersede protocol |
| EGM | committed files + optional curated context skill | not addressed; files are the memory | git history of docs |
| OpenSpec | resume from first unchecked task; docs say clear context first | files-only | archive folders as audit trail |
| Spec Kit | resume via feature pointer + `[X]` checkboxes, no git needed | compaction is their documented failure mode; mitigation is scoping runs, not rebuilding state | git history; converge's append-only tasks contract |
| Superpowers | SessionStart hook (`startup\|clear\|compact`) re-injects bootstrap | designed for: resume at first task lacking a `complete` line; ledger + git log beat recollection | ledger is disposable scratch ("recover from git log"); commits are the record |

## Where they overlap with Codicil

| external mechanism | Codicil analogue | difference that matters |
| --- | --- | --- |
| EGM Goldfish fresh-eyes review | reviewer role + holdout scenarios | Codicil's reviewer is a standing named agent with verdict files; EGM's are per-stage throwaways; Codicil gates mechanically |
| EGM rubrics / readiness gate | gates + pins | rubrics are prompts judged by AI; pins are hashes judged by a checker |
| Spec Kit constitution | Law | constitution = values per project, SemVer-amended; Law = operational rulings, each citing a ledger entry, owner-tagged, counterexample-clause'd, budget-enforced |
| Spec Kit tasks.md | tickets | tasks.md is regenerated per feature and unvalidated; tickets are schema-checked, state-is-directory, board-tracked |
| Spec Kit converge ("completion claims are not evidence") | evidence + reviewer verdicts + gates | same principle, opposite mechanism: converge re-judges with an LLM; Codicil checks pins, verdicts, and invariants mechanically |
| Spec Kit workflow engine | harness backends | engine drives headless CLI runs from YAML; Codicil addresses standing named agents with wake registration and watchdogs |
| OpenSpec change proposals | ledger + supersede protocol | both make change first-class; deltas merge by requirement name into specs, rulings append to a hash-chained ledger and edit Law in place |
| OpenSpec specs/ | Law + ticket contracts | specs describe the product; Law describes the fleet's rules; contracts describe one ticket |
| Superpowers ledger + `Ruling:` lines | ledger + supersede protocol | the closest relative; theirs is disposable scratch recovered from `git log`, Codicil's is the authoritative record with hash chain + checker |
| Superpowers dispatch (brief path + <15-line status contract) | `codic dispatch` (ticket id + delta + budget) | same disease (a real 42k-char dispatch, 99% pasted history), same medicine: cite files, never paste |
| Superpowers verification-before-completion Iron Law | evidence + verdicts + pinned gates + `codic report` | same principle ("no completion claims without fresh evidence"); theirs is prompt-enforced, Codicil's is checker-enforced |
| Superpowers SessionStart compact hook | AGENTS.md boot rule | same boot-from-disk idea; theirs is a harness hook, Codicil's is a wired instruction that works on any harness |
| Superpowers bounded 5–10 min waits | watchdogs | theirs notice lost children only while the controller lives; Codicil wakes a dead orchestrator too |

## What they have that Codicil lacks

- **Spec authoring help** (all three): EGM's brainstorm swarm + section-by-section
  draft + five-stage review; Spec Kit's spec/plan templates with
  `[NEEDS CLARIFICATION]` markers; OpenSpec's requirement/scenario templates.
  Codicil checks a contract's shape (I4) but never helps you write a good one;
  SPEC 9.4 says so itself.
- **Drift detection**: EGM's `/egm-drift-report` compares checked-in docs to
  code weekly. Codicil checks state self-consistency, never state-vs-reality.
- **Delta-merge semantics**: OpenSpec merges change deltas into specs by
  requirement name and makes same-requirement conflicts a visible git event.
  Codicil's supersede protocol is manual editing of Law.
- **Agent-machine interface**: OpenSpec's `--json` everywhere + documented
  exit-code/diagnostic catalog; Spec Kit's MCP server. `codic` output is
  human prose; an agent must parse its own tool's stdout.
- **Workflow automation**: Spec Kit's YAML engine (fan-out, gates, resumable
  runs) and 130+ extensions; OpenSpec's forkable schemas. Codicil automates
  exactly two things (watchdogs, detached jobs) and refuses to grow a DSL.
- **Harness breadth**: 30-43 integrations each; Codicil supports herdr, tmux,
  and none. Deliberate (interactive named panes are the point) but it is a gap.
- **Anti-sycophancy prompt craft**: EGM's published reviewer discipline
  ("No Glazing", counter-argument generation, naive-reader paraphrase test) is
  better-developed than Codicil's reviewer skill.
- **Superpowers craft layer**: eval harness (drill scenarios) for testing skills
  themselves; skill authoring is TDD ("no skill without a failing test first");
  `diagnosing-superpowers` post-hoc forensics (7 analyst subagents, mandatory
  path:line citations); `review-package` keeps diffs out of the controller's
  context entirely. Codicil has no skill-testing story at all.
- Superpowers: 16 harnesses, agentskills.io-spec frontmatter.

## What Codicil has that none of them have

- machine-checked invariants over the state itself (I1–I12), red in CI
- append-only ledger with prefix hash chain (tamper-evident rulings);
  Superpowers has the closest ledger but calls it disposable scratch
- harness-level liveness: wake-registration-before-launch, silence watchdogs,
  `codic report` disarm — none of the four has any wake mechanism at all
- standing named agents with per-role model/count on a real terminal harness
- holdout scenarios invisible to implementers (EGM's isolation is of reviewers,
  not of workers)
- token budgets enforced on law/census/board/skills
- exclusive-resource windows with marker-based admission

## Verdict

They are not competitors for the same slot. All four govern **design-time
artifacts** (what to build, how to specify it, how to review the spec);
Codicil governs **run-time fleet state** (who is doing what, what was decided,
what was proven, who must be woken). The natural composition: EGM/Spec Kit/
OpenSpec produce the contract, the ticket carries it, the fleet executes it
under Codicil's invariants. Superpowers is the closest cousin — it discovered
the same ledger/dispatch/compaction problems — but its world ends when the
controller session ends; Codicil exists for work that outlives every session.

Against the adoption reality: Superpowers ~317k stars, Spec Kit ~150k,
OpenSpec ~75k with 4.5M npm downloads/month, EGM ~19k in two months with
Google behind it. Codicil is days old with zero users. The comparison that
matters is mechanism, not mindshare — and on mechanism, the fleet-state slot
is genuinely unoccupied by all four.

Worth stealing, in priority order: EGM's drift report (state-vs-reality check);
OpenSpec's `--json` agent contract with exit-code catalog; Superpowers'
review-package pattern (diffs never enter the orchestrator's context); EGM's
naive-reader paraphrase test for contracts; Spec Kit's converge loop as a
ticket-level re-check; Superpowers' eval harness for testing skills themselves.
