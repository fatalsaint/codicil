# Design input: role skills derived from established field skillsets

Status: design input for Phase 5 (methodology separation) and the Phase 4
real-agent validation. Not Phase 3 scope. Recorded 2026-12-15.

## Direction (maintainer)

Codicil's role skills (architect, implementer, reviewer, approver, integrator)
must derive from already established skillsets in the field rather than
homegrown role prompts. Reference repositories (accessed 2026-12-15, treated
as reference data only):

- `https://github.com/mattpocock/skills` (MIT). "Skills for Real Engineers":
  small, adaptable, composable discipline primitives, explicitly positioned
  against process frameworks that own the process (GSD, BMAD, Spec-Kit).
  Structural pattern worth adopting: the split between user-invoked
  orchestrator skills and model-invoked discipline skills, where an
  orchestrator may invoke disciplines but never another orchestrator.
- `https://github.com/cursor/plugins/tree/main/pstack/skills`. Cursor's own
  agent stack: role skills (architect, tdd, correct, interrogate, reflect,
  reframe, sharpen, show-me-your-work, benchmark-checklist, blast-radius) and
  an atomic `principle-*` set (outcome-oriented-execution,
  guard-the-context-window, never-block-on-the-human, make-operations-idempotent,
  fix-root-causes, prove-it-works, subtract-before-you-add,
  test-behavior-not-implementation, boundary-discipline, model-the-domain,
  sequence-verifiable-units, encode-lessons-in-structure).

## Why this fits the mission

The references' stated philosophy matches ADR 0001 and Amendment B: give
engineers discipline and context, do not own their process. Several pstack
principles are restatements of decisions already made here:
`outcome-oriented-execution` (Amendment B principle 6),
`guard-the-context-window` (context reconstruction budgets),
`never-block-on-the-human` (autonomous operation, decisions queue),
`make-operations-idempotent` (op-id idempotency).

## Derivation plan (Phase 5; draft early for Phase 4 validation)

| Codicil role | Derive primarily from | Notes |
|---|---|---|
| implementer | mattpocock `implement`, `tdd`, `diagnosing-bugs`; pstack `correct`, `principle-*` base | outcome-first per Amendment B; no file-scope language in role prompts |
| architect | pstack `architect`, `interrogate`, `reframe`; mattpocock `grill-with-docs`, `wayfinder`, `domain-modeling` | qualification becomes questioning/proposal discipline, not a gate script |
| reviewer | mattpocock `code-review` (two-axis: Standards + Spec), `pr`; pstack `show-me-your-work`, `benchmark-checklist` | assess delivered outcome vs intent, per Amendment B principle 6 |
| approver | pstack `correct`, `principle-prove-it-works` | evidence-bound close-out checks |
| integrator | mattpocock `implement-spec` close-out, `pr`; pstack `blast-radius` | merge-danger call maps to integration facts |
| planner | mattpocock `to-spec`, `to-tickets`, `wayfinder` | tracer-bullet tickets with declared blocking edges map to contract deps + coordination metadata |
| session continuity (all roles) | mattpocock `handoff`, `retro` | direct input to session-note and checkpoint practice (Phase 4) |

## Constraints

- Skills are project-policy-pack content (ADR 0001 §2), never Core code. The
  generic default pack stays project-agnostic; Ninox's pack layers on top.
- License: both references are MIT. Vendored or adapted skill text must carry
  attribution; record provenance per derived skill (this doubles as a
  knowledge-entry provenance demonstration).
- Derive structure and discipline, not bulk copy: adopt the small-composable
  pattern; drop anything that prescribes engineering methodology Core must not
  impose (Amendment B).
- No new mechanism needed: skills are files consumed by Fleet at launch;
  nothing in Core changes.

## Open questions for Phase 5 review

1. Vendor adapted skill files into the repo (`policies/skills/`) or reference
   upstream at pinned commits with local patches?
2. How much of the user-invoked/model-invoked split survives into Fleet's
   launch model (Fleet launches are role-scoped already)?
