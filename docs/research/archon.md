# Archon (coleam00/Archon)

Researched 2026-11-24 from `git clone --depth 1 https://github.com/coleam00/Archon`
(`/tmp/rs-archon`, MIT, TypeScript/Bun). Self-hosted "factory builder": YAML
workflows run agents (Claude Code, Codex, Pi via their CLIs/SDKs), SQLite default /
Postgres at scale, web UI, plugin packages (`packages/providers/*`,
`plugins/forge-github`, `chat-slack`), Docker deploy. archon.diy docs.

## 1. What it is

A daemon platform that owns run lifecycle: workflow YAML defines steps
(agent nodes with typed outputs, scripts, gates); a run engine executes, queues
move work between stages, and unanswerable stops **pause as attention items** —
structured questions to the human. The bundled SDLC pack
(`.archon/workflows/sdlc/`: intake, triage, plan, implement, review, simplify,
merge-queue, ship, discoveries, investigate, metrics-*) is its own governed
product with a constitution. Everything lands in the database: event log,
transcripts, approval gates, per-run cost.

## 2. Mechanism inventory

| mechanism | file | what it does |
| --- | --- | --- |
| constitution (pack law) | `.archon/workflows/sdlc/CONSTITUTION.md` | governing doctrine: "YAML coordinates, code computes, agents judge"; scripts never re-judge; typed node outputs; engine owns lifecycle (pauses, claims, leases, terminal states); "every loop has a round limit"; smaller-is-default |
| guard minimalism | same, §Agents judge | "Don't guard what doesn't need guarding. A guard protects its own node's action or stands in front of an irreversible one. An invariant something else establishes is a sentence in the prompt. Check once, where it would show" — example: review checks PR head == reviewed commit, catching a skipped push without a separate push guard |
| attention items | `packages/workflows/src/attention-*.ts`, CONSTITUTION §Stops | an unanswerable stop ends the run and writes a question with its options + recommendation as labels `stage/kind/item/pr`; the deciding agent's words reach the person verbatim; `archon workflow attention --count-by label:kind --since 30d` counts which decisions recur and how often the human followed the recommendation |
| build/merge lanes | CONSTITUTION §Stages hand off | queues between stages, never inside a composed run; claim by conditional write; engine admits one build run and one merge run per item; lanes can act independently (`build_lane`, `merge_lane` config) |
| CI-at-head merge semantics | CONSTITUTION §CI is the validation | merge queue judges CI at the head: pending → wait at that head; **red from the change** → back to build; **red outside the change** → one re-run; delivery never waits for CI; `ci: none` projects need a recorded full validation at the same head |
| policy layering | CONSTITUTION §Every workflow works on any project | pack defaults in `.shared/policy/`, per-project `.archon/sdlc/policy/<topic>.md` adds/overrides; exact values (labels, allow-lists, maintainer list) live in typed files, "never prose an agent interprets" |
| typed outcomes | CONSTITUTION §Nodes talk in typed values | every run ends done-or-not-done-and-why as typed output; nodes never parse each other's prose |
| event log + cost | README, `packages/server`, `migrations/000_combined.sql` | full event log, transcript, approval gates, per-run cost in the DB |
| discoveries / metrics-test-value | `.archon/workflows/sdlc/discoveries`, `metrics-test-value*` | finding-capture + a judge/calibrate pair scoring test value over time |
| web UI + Slack | `packages/web`, `chat-slack` | dashboards, chat routing of attention items |

## 3. Against Codicil

| mechanism | verdict |
| --- | --- |
| constitution-as-file, typed settings for exact values | have-it — STATE.md Law (shape-enforced by I12), `codic.toml` for exact values, pinned gates for exact checks |
| claim on work item by conditional write | have-it — claims/epoch fence (O_EXCL-style file state), plus I10 stranded detection Archon leaves to leases |
| check once where it would show; guard minimalism | different-shape — Codicil's I-list is a whole-state checker, so the question "which node guards this" rarely arises; but the *discipline* (an invariant something else establishes is a sentence, not a second check) is missing from our invariant-adding guidance |
| attention items (decision pause with recommendation) | **genuine gap** — Codicil's human enters via STATE.md/sweep/intervention; there is no first-class "the fleet needs YOUR decision now, here is a recommendation" artifact, and no count of recurring decisions to feed Law promotion |
| round limit per loop | partial — watchdog caps silence; nothing caps implement↔review rejection loops |
| CI-at-head semantics (red in/out of change) | different-shape — Codicil's merge queue runs pinned gates but bounces any red identically; no in-scope/out-of-scope split, no re-run-once |
| queues between stages, one run per item | have-it — merge queue + lock; state directories admit one writer per slot |
| DB event log, transcripts, per-run cost | wrong-shape — Codicil's ledger (hash-chained, git-history) is the tamper-evident equivalent; cost capture needs provider integration neither herdr nor tmux gives; per-dispatch budget declarations are our spend control |
| web UI, Slack | wrong-shape — files + board are the UI |

## 4. Takes

1. **Decision asks with recommendations (take, the batch's best)** — evidence: CONSTITUTION §Stops + `attention --count-by`. File-state shape: `codic ask <ticket|law> "<question>" --why "..." --options "a|b|c" --recommend "b"` writes `state/asks/<n>.ask.md`; the generated board grows a **Decisions pending** L1 section (one line per ask, within the 8192 budget); `codic answer <n> "<choice>"` appends the decision to the ledger and wakes the worker that asked; `codic asks --since 30d` counts kinds and recommendation-adherence from the ledger. Fits: files-as-state, board budget, ledger authority, wake system; new small invariant: asks must resolve (open ask older than N days → warn). Solves: the human is currently invisible to the fleet's queueing — workers block silently or the orchestrator decides things the human owns; "your scarce resource is decisions" finally gets a queue.
2. **Round limit on rejection loops (take, light)** — evidence: CONSTITUTION §engine lifecycle. `codic ticket move <id> review` bumps an `attempts:` frontmatter counter; check warns I? above 2 rejects: a third round must change the contract, not the code (escalation line in orchestrator skill). Counter is file state; mechanical, ~10 lines.
3. **Red-in-scope vs red-outside at merge (take, medium)** — evidence: CONSTITUTION §CI is the validation. `codic merge next` gate failure: rerun the failing pinned gate once when the failure predates the branch (gate result absent/older than queue head advance = out of scope); a second red bounces the ticket to review with findings. Distinct ledger lines for `bounce(scope)` vs `bounce(flaky, rerun-attempt-1)` so flakiness becomes measurable. Fits: merge lock + ledger; no new state beyond a counter in the lock file.
4. **Guard-minimalism sentence for invariant design (take, docs-only)** — evidence: CONSTITUTION §Agents judge. Add to SPEC 8 rationale: propose a new invariant only when it guards an irreversible step or nothing else establishes it; otherwise it is Law prose. Guards the I-list against the bloat every checker dies of.
5. **Policy layering per topic file (maybe)** — evidence: §Every workflow works on any project. Codicil repos already layer via Law + skills; a `policy/<topic>.md` split anticipates Law overflow — revisit only when Law approaches its 2048-token budget.

## 5. Non-takes

- **Daemon/engine ownership of lifecycle, leases, retries** — Codicil's scheduler is an LLM session over file state by design; Diraigent's deleted-playbooks finding (docs/research/diraigent.md) reinforces fixed directories over engine-grown lifecycle.
- **Postgres/SQLite event log, per-run cost DB** — wrong shape; ledger is tamper-evident, budgets are declared at dispatch.
- **Web UI / Slack routing** — the board and wake messages are the interface; a dashboard would outrun the file-state truth.
- **YAML workflow engine** — process-as-config with engine-grown loops; Codicil keeps process in Law + role skills (fixed, budgeted, checkable).
- **Plugin/provider packages** — Codicil's launcher table in `codic.toml` already abstracts CLIs; packaging the abstraction into loadable plugins is premature for stdlib-only.
