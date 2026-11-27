# pstack (cursor/plugins/pstack)

Researched 2026-11-24 from `git clone --depth 1 https://github.com/cursor/plugins`
(`/tmp/rs-pstack`, plugin dir `pstack/`, v0.15.48, MIT, Lauren Tan).
Cursor/Claude-code plugin: ~55 skills + 2 agents, no runtime — pure Markdown
workflow, some shell/TS helper scripts.

## 1. What it is

A rigor-first skill pack ("write less, but higher quality code") built for
parallel agent use. `poteto-mode` is the entry playbook (22 playbooks) that
routes work through the other skills; `setup-pstack` writes per-role model and
reasoning-level choices to a rules file. Identity: prompt engineering as an
engineering-team simulation — principle files, review panels, verification
skills, decision trails. No scheduler, no state tree, no enforcement beyond
what the model follows.

## 2. Mechanism inventory

| mechanism | file | what it does |
| --- | --- | --- |
| mode playbook | `skills/poteto-mode/SKILL.md` | routes a task to one of 22 playbooks; non-negotiables, autonomy rules, subagent model selection |
| per-role model config | `skills/setup-pstack/SKILL.md`, `~/.cursor/rules/pstack-models.mdc` | named roles (code delegates, prose, judgment, swarm workers, panel seats) each mapped to model + reasoning level; fallback chain when a slug is rejected |
| review panel | `skills/poteto-mode/SKILL.md:92-96` | fixed 3-vendor panel (fable / opus / gemini seats); a 4th model runs only after two same-brief failures; verification always on the workers model |
| swarm | `skills/swarm/SKILL.md` | fan-out ritual: done predicate, race rule declared BEFORE spawning (`first pass`/`rank all`/`best-of`), worker reports `PASS|ISSUES|BLOCKED` with SHAs + method, results missing the named SHAs are dropped and respawned once, gaps never count as pass |
| show-me-your-work | `skills/show-me-your-work/SKILL.md` | append-only TSV decision log (ts, phase, decision, why, evidence pointer, result); run-boundary `start` rows; end-of-run audit of log against transcript, wrong rows superseded by new rows, history never edited; committed only when a reviewer needs it |
| cross-model trail review | same file | before hand-back, a subagent on another vendor scans the trail for weak evidence, skipped verification, risky choices; reply ends "reviewed by <model>" + flags |
| blast-radius | `skills/blast-radius/SKILL.md` | evidence ladder: (1) you said so — worthless, (2) file:line, (3) walked the failure, (4) ran a script against real code, (5) reproduced in-app; find THE one safety fact, prove it by running, state where the ladder stopped |
| statechart | `skills/statechart/SKILL.md` + `scripts/` | writes a TLA+ model of a state machine, model-checks with TLC (Java, mise-installed), renders labeled Mermaid statechart + shortest violation path; test corpus of TLA+ cases with recorded verdicts |
| create/maintain-verification-skill | `skills/create-verification-skill/` | per-repo bespoke verification skill generation and upkeep |
| recall | `skills/recall/SKILL.md` | transcript archaeology: parallel subagents mine `~/.cursor/projects/*/agent-transcripts/*.jsonl` + sweep of the "shared record" (tracker, PRs, error tracking), verified against live git, output to a fixed capsule contract with status tags (`[merged #N]`, `[verified, uncommitted]`, …) |
| reflect | `skills/reflect/SKILL.md` | mines the live transcript for durable learnings, routes each to an edit of an existing skill; "What a lint, script or check could enforce goes to the backlog, not into prose"; Accepted/Rejected/Backlog with approval gate |
| principle-* (24) | `skills/principle-*/SKILL.md` | one ~1KB principle each, description = trigger condition ("Apply when context is filling up…") |
| unslop | `skills/unslop/SKILL.md` | writing-style pass for prose and log cells |
| arena | `skills/arena/SKILL.md` | same question to several models, merge answers |

## 3. Against Codicil

| mechanism | verdict |
| --- | --- |
| per-role model config | have-it — `codic.toml [agents.<role>] model`, launch warns on dropped models (#21) |
| encode-lessons-in-structure, never-block-on-the-human, guard-the-context-window | have-it, stronger — Codicil makes them law + mechanical check ("fix the file it read", budgets I1/I12, decisions-not-information); pstack leaves them as prose |
| append-only decision trail + supersede rows | different-shape — Codicil's `NOTES.md` ledger is the fleet-level version (hash-chained, Law-cited); nothing per-ticket records the decisions *inside* a long implementation run |
| blast-radius evidence ladder | gap (prompt-level) — Codicil I14 pins commits and contract bytes but says nothing about the *strength* of the finding behind a verdict |
| cross-model trail review / review panel | different-shape — I15 is opt-in pass/fail on one verdict; pstack shows a working multi-seat convention |
| swarm race rules, SHA-pinned briefs, drop-missing-results | have-it, mechanically — claims/epoch fence, dispatch sha256 log, I14 commit pin; Codicil serializes instead of racing (deliberate) |
| recall | inverted — Codicil's premise is that recall should be unnecessary: STATE.md/BOARD/ledger/archive are the shared record; boot protocol forbids orienting from transcript |
| statechart / TLA+ | gap in design-time only; runtime tooling can't ship (Java, network) |
| reflect routing rule | have-it in spirit ("goes to the backlog, not into prose" is Codicil's check-over-prose law stated backwards from ours) |

## 4. Takes

1. **Verdict evidence ladder (take, prompt-level)** — evidence: `blast-radius/SKILL.md` ladder 1-5. Reviewer findings that assert safety get graded by how they were established (`walked`, `ran`, `reproduced`), lowest rung that stops the claim. Fits: a line in `templates/skills/reviewer.md` and a `--proof <rung>` token in `codic verdict --note`; no new invariant (judgment call, not mechanical). Solves: verdicts that read confident and prove nothing — the I14 pin says *which* commit, not *how sure*.
2. **Per-ticket decision trail (take, light)** — evidence: `show-me-your-work/SKILL.md` format + audit rule. `codic trail <id> "<decision>" "<why>" "<evidence>" "<result>"` appending to `evidence/<id>/trail.tsv` (append-only, supersede rows, evidence = pointer not prose). Reviewer/approver read it. Fits files-as-state exactly; ledger discipline applied at ticket scope. Risk: mandate creep — keep it a duty in the implementer skill, not an invariant, until real fleets show it used.
3. **Multi-seat review config (maybe)** — evidence: `poteto-mode/SKILL.md:92-96`. `[review] panel = 2` → I7 for done requires verdicts from ≥2 distinct slots, and with `cross_family` on, distinct families. Codicil already has the parts (verdict files, slots, I15); this is a count, not machinery. Defer until a fleet runs multiple providers by default; pstack's own escalation rule (4th model only after two failures) is worth stealing into reviewer guidance verbatim-in-spirit when panel lands.
4. **Trigger-line descriptions for skill sections (maybe)** — evidence: `principle-*/SKILL.md` frontmatter ("Apply when …"). Role skills could tag each section with its trigger ("when context fills up:", "when a command fails twice:"). Cheap; improves boot-time applicability under budget.

## 5. Non-takes

- **statechart runtime** — Java + network install; not stdlib, not file-state. A one-off TLA+ audit of SPEC 6.2's lifecycle could be a *design* artifact in `docs/`, not a product feature.
- **recall** — transcript mining is the failure mode Codicil designs away; adopting it re-imports the untrusted-memory dependency.
- **swarm racing (best-of on identical briefs)** — doubles spend and breaks one-ticket-per-session; claims serialize deliberately.
- **poteto-mode playbooks** — a router skill presiding over 55 skills is the prompt-stack shape Codicil avoids; role skills stay flat and budgeted.
- **arena** — same-brief multi-model cost with no ticket identity; panel take (#3) covers the useful half.
