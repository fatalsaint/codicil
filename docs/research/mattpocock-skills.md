# mattpocock/skills

Researched 2026-11-24 from `git clone --depth 1 https://github.com/mattpocock/skills`
(`/tmp/rs-skills`, MIT). Matt Pocock's daily engineering + productivity skills,
installed as an editable copy via skills.sh or as plugins.

## 1. What it is

Deliberately anti-framework ("small, easy to adapt, composable"; GSD/BMAD/Spec-Kit
"take away your control"). ~20 engineering + 8 productivity skills, prompt-only,
plus the most interesting part for Codicil: the repo governs itself like a
software product — a scope bar, a versioned rejection knowledge base, ADRs, a
changelog with changesets, and skill lifecycle buckets. `grill-me`/`to-spec` are
already cited in Codicil's README as the design-time handoff; not re-litigated here.

## 2. Mechanism inventory

| mechanism | file | what it does |
| --- | --- | --- |
| the scope bar | `SCOPE.md` | an issue stays open only with (1) an observed failure from a real session, (2) fit with the recorded philosophy; "+1s don't count"; size irrelevant; new-skill proposals closed by default if behavior composes from existing skills |
| `.out-of-scope/` KB | `.out-of-scope/*.md` | one file per rejected concept with the reason; read before filing; frozen buckets (`misc/` frozen, every issue closed) |
| skill lifecycle | `skills/{engineering,productivity,in-progress,deprecated}/` | skills have admission states; in-progress is explicit, deprecated kept |
| ADRs + changelog | `.agents/adr/0001,0002`, `CHANGELOG.md`, `.changeset/` | skill-repo design decisions recorded like code; changesets gate releases |
| domain glossary | `GLOSSARY.md`, `GLOSSARY-MAP.md`, `skills/productivity/wait-what/` | ubiquitous language; "wait-what" forces a re-pitch in ASD-STE100 + glossary terms |
| to-tickets | `skills/engineering/to-tickets/SKILL.md` | spec → **tracer-bullet** vertical slices, each demoable, "sized to fit in a single fresh context window", declaring native blocking edges; wide refactors go **expand–contract**: expand ticket beside old, migrate in blast-radius batches each its own ticket, contract ticket blocked by all batches |
| software-factory (in-progress) | `skills/in-progress/software-factory/SKILL.md` | canonical vocabulary for any factory (Task/Trigger/Run/Runner, Ticket tracker/source, Git host, Orchestrator, Observability platform) + the brake model: every trigger is an accelerator; brakes = automated checks, automated review, human review; "accelerators without brakes make a slop cannon"; human-review catches become new automated checks |
| triage | `skills/engineering/triage/` | issues/PRs through a state machine of triage roles; agent-ready briefs; mandatory AI-generated disclaimer prefix on every comment; feeds `.out-of-scope/` |
| retro | `skills/engineering/retro/SKILL.md` | session retrospective with categories (navigation, automated checks, coding standards, tool economy, no-ops, information access), each with a "Use when" trigger; **mechanical violations get a deterministic check, full stop — "Default to building the check over writing the rule"**; a repo with no guardrail is itself a finding |
| implement-spec / tdd / code-review / pr / prototype / wizard / wayfinder / research | `skills/engineering/*/` | per-phase playbooks; wizard = human-only credential/provisioning runs; wayfinder = exploration map |

## 3. Against Codicil

| mechanism | verdict |
| --- | --- |
| check-over-prose promotion rule (retro) | have-it — it IS Codicil's law/check seam; Pocock states it as a default ("mechanical → deterministic check, full stop"), which is a crisper sentence than ours |
| brakes model (software-factory) | have-it, validated independently — gates+pins (automated checks), reviewer role + I14/I15/I16 (automated review), approver/human Law changes (human review); his "catches become new checks" loop is Codicil's ledger→Law→check evolution restated |
| to-tickets slicing rules | gap (prompt-level) — Codicil's architect skill never says *how* to slice; blocking edges exist (`blocked-by` + I4 cycle audit, which Pocock lacks) but tracer-bullet sizing and expand–contract sequencing are absent |
| scope bar + `.out-of-scope` KB | gap (process) — Codicil's ledger records rulings but has no cheap pre-file rejection search; rejections of Law changes rely on ledger grep |
| skill lifecycle buckets + changeset/versioning | different-shape — Codicil templates version with the clone's git history; no in-progress/deprecated split for role skills |
| glossary + wait-what | different-shape — Codicil's domain terms live in SPEC + OPERATIONS; no per-project glossary slot; the ledger serves misunderstanding archaeology |
| triage state machine | partial — Codicil's queue states + Gitea issues cover intake; no dedicated triage role (orchestrator absorbs it) |
| AI-disclaimer prefix on agent comments | have-it — signed agents ("— Scrivener", dispatch-hash evidence) |

## 4. Takes

1. **Ticket-slicing doctrine for the architect skill (take)** — evidence: `to-tickets/SKILL.md` §3. Add to `templates/skills/architect.md`: vertical tracer-bullet slices each demoable and **sized to a fresh context window** (directly complements I16: the ticket is the session); wide mechanical refactors sequence as expand–contract with batch tickets carrying the `blocked-by` edges. Fits: one paragraph, prompt-level; Codicil's I4 already enforces the edge graph once declared. Solves: horizontal-slice tickets that stall reviews and cross-window tickets that break the freshness rule.
2. **Crisper promotion sentence (take)** — evidence: `retro/SKILL.md` coding-standards category. Adopt the wording in OPERATIONS/SPEC 8 rationale: a mechanical violation gets a deterministic check, full stop; prose is reserved for judgment. No code change.
3. **Rejection KB for Law proposals (maybe)** — evidence: `SCOPE.md` + `.out-of-scope/`. Codicil version: before `codic law add` proposes a ruling that was previously superseded, the orchestrator greps the ledger's supersede lines (already hash-chained and complete); add one orchestrator-skill line: "a proposal superseded once is refused unless the counterexample changed." Prompt-level; the ledger already holds the data.
4. **`Use when` trigger lines on skill sections (maybe)** — evidence: retro's categories, pstack's principle frontmatter (same pattern twice). Cheap boot-time applicability win, shared with pstack note take #4.
5. **Triage-role note (skip-inline → maybe later)** — a `ready → triaged` state machine in the queue; Codicil's orchestrator currently absorbs triage; revisit only if external-intake fleets appear.

## 5. Non-takes

- **skills.sh editable-copy install** — Codicil installs by cloning; editable templates already exist under the state tree.
- **Changesets/release tooling** — npm machinery; Codicil versions with git tags.
- **wait-what / productivity skills** — human-session utilities, not fleet mechanics.
- **wizard** — already the shape of Codicil's human-maintainer duties (Law, gates, pins); no separate artifact needed.
- **`.out-of-scope/` as product feature for user repos** — the ledger's supersede chain already is Codicil's rejection record; a parallel KB would split the truth.
