# Design: continuity and knowledge model (Phase 1)

Status: design deliverable, implemented on `phase5-policy-lifecycle` (validation green; see `docs/validation/PRE-CUTOVER-ACCEPTANCE.md`).
Depends on: ADR 0001. Companion documents: `context-reconstruction.md`,
`policy-authority.md`, `revision-binding.md`, `core-fleet-interface.md`.

## 1. Purpose and restraint rules

The knowledge model is the durable, curated state that lets any agent or human
reconstruct "what are we doing, what do we know, what did we try, where did
work stop" without inheriting a rotted session context.

Restraint rules (binding):

- Knowledge entries are simple typed records with explicit relationships. No
  ontology, no type hierarchy, no inference engine, no embeddings, no
  AI-dependent retrieval.
- Kinds are a fixed enum. Adding a kind is a Core release decision with an ADR,
  not a project configuration.
- Core records and enforces authority and integrity. Core never judges whether
  an engineering claim is true; validation standing is asserted by authorized
  actors and recorded as fact.

## 2. Orthogonal axes

Each entry separates six concerns that the current code conflates:

1. **Kind** (what it is): fixed enum, §3.
2. **Record lifecycle** (record management): `active | withdrawn | superseded`.
3. **Validation standing** (epistemic status): `asserted | accepted | disputed
   | refuted`. Set only by actors holding the relevant authority (§5).
4. **Authority and provenance** (who says): asserted_by (actor, role, session,
   ticket, op id, time), validated_by, evidence digests.
5. **Applicability** (where it holds): scope plus typed conditions (§6).
6. **Relationships** (how it connects): typed links (§7).

Lifecycle and standing are independent: a `refuted` entry is still `active`
(it records the historical fact that the claim was tested and failed) while a
`superseded` entry may have been `accepted` before replacement.

## 3. Kinds

| Kind | Meaning | Notes |
|---|---|---|
| objective | Sustained intent and acceptance framing | Exists today; advancement rules in §8 |
| constraint | Standing requirement a session must honor | Absorbs judgment-law prose |
| decision | A chosen course, with rationale and alternatives | |
| finding | An observation about the system | Standing distinguishes supported from unsupported (§5) |
| hypothesis | A proposed explanation or approach, unverified | |
| negative_result | A tried-and-rejected path | Conditions mandatory (§6) |
| question | An unresolved question | `open` until resolved with an answer link |
| session_note | Per-session narrative continuation state | Incremental, §9 |
| checkpoint | Operational work-state snapshot | Distinct from session_note (§9) |

Evidence is not a knowledge kind: it remains the content-addressed store
referenced by digest from entries and facts.

## 4. Journal events (additive, versioned)

`knowledge.add`, `knowledge.validate` (standing change, authority-gated),
`knowledge.dispute`, `knowledge.withdraw`, `knowledge.supersede`,
`knowledge.link`, `note.add`, `checkpoint.record`, `checkpoint.verify`.
Each carries the standard envelope (op_id, actor, at) and the entry payload.
All are replayable like any other event; none rewrite history.

## 5. Standing: unsupported claims, disputes, acceptance, refutation

- `asserted` is the default standing: someone recorded it, nothing more is
  claimed. Reconstruction includes asserted entries but ranks them below
  accepted ones and always shows their standing.
- `accepted` requires `knowledge.validate` authority (policy grant). An agent
  recording a finding does not establish authoritative truth; acceptance is a
  separate, attributed act.
- `disputed` is set by `knowledge.dispute(entry, by, evidence?)`. Both the
  disputed entry and the disputing record remain in the bundle with
  provenance; disputes do not delete or hide anything.
- `refuted` is a validation standing set with `knowledge.validate` authority,
  typically citing evidence. Refuted hypotheses and refuted findings stay
  queryable history and stop appearing in default bundles.
- Core enforces only who may set which standing and that transitions are
  legal. It never evaluates the engineering content.

## 6. Applicability and negative-result conditions

Every entry carries:

- `scope`: `project`, `objective:<id>`, or `ticket:<id>`.
- `conditions`: optional typed key/value pairs (string → string), for example
  `{"arch": "gfx1151", "config": "fp8", "rev_range": ">=0.9 <1.0",
  "env": "staging-fixture"}`. No expressions, no inference.

Negative results MUST carry conditions and an explicit `generalization` note
stating what the result does and does not rule out. Reconstruction prints
conditions verbatim alongside the conclusion, and marks a negative result
`conditions-differ` when the current context values do not match, so a failure
on one architecture or revision is never silently generalized to another.
Matching is literal key/value comparison; unknown or missing context values
yield `conditions-unknown`, which is shown, not hidden.

## 7. Relationships

Typed links, each recorded as an event with provenance:

- `relates_to(kind ∈ {informs, blocks, contradicts, requires, answers})`
- `supersedes` (special, §7.1)
- `answers` (question → decision/finding)

Links are the lightweight relevance mechanism that dependency closure cannot
provide: a finding on ticket A that informs ticket B gets an explicit
`informs` edge, and context reconstruction follows edges one hop from anchors
(no transitive closure explosion).

### 7.1 Supersession integrity

- A supersession is recorded as `knowledge.supersede(new_id, old_id, reason)`
  and requires `knowledge.supersede` authority.
- Cycle prevention: the supersession graph is checked at record time; an edge
  that would create a cycle is rejected mechanically.
- Conflicting corrections: while an active superseder of X exists, a second
  supersession of X is rejected. Competing corrections must first withdraw or
  dispute the existing superseder, so the chain stays linear per entry and
  conflicts surface as disputes rather than silent forks.
- A superseded entry keeps its full record; only its lifecycle changes.
- Historical query: `codic knowledge history <id>` prints the full chain
  (supersedes edges, standings over time, provenance) for any entry.

## 8. Objective advancement without code integration

Advancement is derived from tickets reaching `done`, and `done` requires only
the project's declared preconditions for that ticket's contract. Contracts may
be research, investigation, documentation, or an architectural decision; such
tickets complete with knowledge entries and evidence as their deliverables and
never produce integration facts. Core has no integration requirement in the
generic `done` transition; integration is one recorded fact type among others.
Ninox's "implementation must integrate before done" remains true as a declared
precondition on its implementation-class contracts, not as kernel behavior.

Per ADR 0001 Amendment B: ticket completion never by itself demonstrates
objective advancement. An objective advances when the project's declared
outcomes are met and their supporting evidence is recorded; ticket counts are
one input the project may weigh, never an automatic proof. A ticket whose
delivered outcome does not serve the objective's declared outcome advances
nothing, however cleanly it closed.

## 9. Session notes vs operational checkpoints

- `session_note`: narrative continuation state ("what I did, learned, where I
  stopped, next"). Append-only, recordable at any point during a lease, not
  only at session end. Bound to (ticket or session id, lease epoch where a
  ticket lease exists); a stale epoch is refused by fencing.
- `checkpoint`: operational snapshot: commit sha, artifact references, WIP
  description, lease epoch, recorded via `checkpoint.record`. Also incremental
  and mid-session.
- Both survive abnormal termination because they are journaled when written,
  not at session close. Recovery (§core-fleet-interface §6) reconstructs from
  the last journaled note and checkpoint regardless of how the session died.
- Fleet verifies a checkpoint's referenced artifacts (commit exists, worktree
  present) before resuming and records the outcome as `checkpoint.verify`
  (ok | missing, bound to the checkpoint). Core stores the verification fact;
  Fleet performs the external check.

## 10. Projections and queries

- `codic knowledge list --kind --scope --standing --lifecycle` (bounded).
- `codic knowledge query` (see context-reconstruction §8).
- `codic knowledge history <id>`.
- Projection file `state/knowledge.md` per scope root, regenerated and
  verifiable like the board; never authoritative.

## 11. Open questions for review

1. Should `question` support blocking severity as a first-class field (used by
   the `no_open_question` precondition) or via a condition pair?
2. Default retention window for session notes in default bundles (proposed:
   last 2 per ticket, last 1 per unticketed session).
3. Whether `constraint` entries need an `enforcement` tag to pair with
   preconditions, or whether the pairing lives entirely in policy declarations.
