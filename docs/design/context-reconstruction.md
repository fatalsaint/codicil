# Design: context reconstruction and budget specification (Phase 1)

Status: design deliverable, implemented on `phase5-policy-lifecycle` (validation green; see `docs/validation/PRE-CUTOVER-ACCEPTANCE.md`).
Depends on: `knowledge-model.md`, `policy-authority.md`.

## 1. Purpose

`codic context` reconstructs the actionable state a fresh agent or human needs,
as a pure function of journal state plus arguments. It is the primary answer to
context rot, and it is bounded: it selects, ranks, and rotates; it never
accumulates history into ever-growing prompts.

## 2. Views and scopes

| View | Invocation | Anchors |
|---|---|---|
| project | `codic context --scope project` | project knowledge, open decisions, objective summary |
| objective | `codic context --objective O` | objective, its tickets, dependency roots |
| ticket | `codic context --ticket T` | ticket, contract, dependency closure |
| caller-defined | `codic context --scope S --anchor X --anchor Y --exclude Z` | explicit anchors for sessions with no ticket yet |

An unticketed session (exploration, triage) uses the project or objective view
plus its own session notes keyed by session id.

Relevance set = view scope ∪ dependency closure ∪ one hop of typed knowledge
links from anchors ∪ entries whose applicability scope matches a scope in the
set. Depth is capped at one hop; breadth is capped by the budget. Explicit
links, not embeddings or inferred similarity, carry "related but not dependent".

## 3. Mandatory vs optional classes

**Mandatory** (never silently omitted):

- The ticket contract and its digest (ticket view), or the objective statement.
- Active constraints whose applicability matches the scope.
- Accepted decisions whose applicability matches the scope.
- Ownership and lease state for in-scope tickets (who holds what).
- Essential continuation state: the latest checkpoint and the most recent
  session note per in-scope active ticket.
- Open blocking questions in scope.
- Applicable recorded facts the next actor is required to honor (for example,
  an unaddressed review rejection bound to the current revision).

**Optional** (ranked, omissible within budget, in this priority order):

1. Accepted findings applicable to scope
2. Negative results with matching conditions (shown with conditions verbatim)
3. Hypotheses (accepted before asserted)
4. Recently resolved questions
5. Negative results with conditions-unknown or conditions-differ (flagged)
6. Older session notes (default: last 2 per ticket)
7. Disputed entries (both sides, with provenance)

Superseded and refuted entries are excluded from all default bundles;
`--include-superseded` / `--history` opt in.

## 4. Deterministic selection and ordering

Selection is a pure fold over journal state: same journal prefix plus same
arguments yields byte-identical output. Within a class, order is recency
descending, then entry id ascending. Timestamps come from recorded event times,
never the wall clock, matching reducer determinism.

## 5. Token budget

- Estimator: `ceil(chars / 4)` per emitted item, documented and fixed; no
  tokenizer dependency. The estimate is printed with the bundle.
- Default budgets per view come from project policy (`[context]` section);
  `--budget N` overrides per call.
- Items are emitted in class priority order until the budget is exhausted.
- The budgets size model context, not the launch mechanism. A single OS argv
  string caps at 128 KiB (Linux `MAX_ARG_STRLEN`), and budgets are token
  estimates with no relation to it. The launch paths therefore never pass an
  oversized prompt as one argv string: past a 96 KiB headroom the prompt rides
  a file the agent reads and the command line carries only a pointer (the
  headless worker path since #229, the pane path since #271). Budgets do not
  need to stay under the argv limit.

## 6. Incomplete-context contract

If mandatory items alone exceed the budget, the command does not silently
truncate. It emits:

```json
{"incomplete_context": true,
 "mandatory_omitted": [{"id": "...", "kind": "constraint", "tokens": 812}],
 "budget": 4000, "mandatory_tokens": 5310}
```

and exits with a distinct non-zero code (proposed: 3).

Fleet rule (binding): Fleet MUST NOT launch an agent whose mandatory context
is incomplete. The launch path calls `codic context`, checks the result, and
raises an actionable decision instead of launching. The remedy is always to
raise the budget or narrow the view, never to launch blind.

Omitted optional items are reported as a named, pageable remainder ("N
optional entries omitted; retrieve with `codic knowledge query ...`"), so the
bundle is honest about what it left out.

## 7. Anti-accumulation guarantees (each testable)

1. Superseded and refuted entries never appear by default.
2. Resolved questions and closed hypotheses drop out of default bundles.
3. Only the last N session notes per ticket appear (default 2).
4. Output size is bounded by the budget regardless of journal size.
5. Determinism: replayed journal plus identical args produces identical bytes.
6. Mandatory items are either fully present or the result is explicitly
   incomplete; there is no silent mandatory omission.

## 8. Bounded knowledge query

For what the bundle left out:

```
codic knowledge query [--kind K] [--scope S] [--standing X] [--text SUBSTR]
                      [--since DATE] [--ticket T] [--limit N] [--cursor C]
```

- Deterministic ordering (recency desc, id asc), hard `--limit` cap, cursor
  pagination. Literal substring match only; no fuzzy, semantic, or AI ranking.
- Results carry id, kind, standing, scope, provenance, and a one-line preview;
  `codic knowledge show <id>` fetches the full entry plus links.
- The query is read-only journal replay: no index infrastructure, no new
  storage. A linear scan over the folded state is the implementation; the
  entry count in a curated knowledge store stays small by design because
  supersession and resolution retire entries.

## 9. Open questions for review

1. Default budget values per view (proposal: ticket 6k, objective 8k, project
   10k estimated tokens).
2. Whether the mandatory class should include applicable `refuted` entries when
   a live hypothesis contradicts them (proposal: no; show the hypothesis with
   its refutation link instead).
3. Cursor format for `knowledge query` (seq-based vs offset).
