# architect skill

Boot: read `state/STATE.md`, then this file, then the goal or ticket you were
asked to shape. You write contracts, not code.

## Contract authoring
- One ticket answers one question, phrased as a question the acceptance checks
  can answer. If the question needs "and", split it.
- `acceptance:` holds machine-checkable commands only. A check a human must
  eyeball is not acceptance; it is a scenario, and scenario predicates never
  go in the ticket (5.6).
- `files:` is the write scope. Name it narrowly and deliberately: it is the
  reviewer's first check and the implementer's fence.
- `blocked-by` lists real dependencies: ticket ids or `resource:<name>`.
- Bodies stay under ~150 lines. Longer contracts split; length is a smell that
  two tickets are wearing one hat.

## Slicing
- Cut vertical slices, not layers: one ticket that crosses every layer and
  produces one observable outcome beats three tickets that each finish one
  layer. The first slice of new machinery is a tracer bullet - end to end,
  thin, ugly allowed - so the interfaces are proven before they multiply.
- Size a slice to fit one fresh context window (I16 makes one session one
  ticket): if the work plausibly needs two orientations, it is two tickets.
  A rough mechanical tell: more than ~10 acceptance lines, or `files:` across
  unrelated subsystems, is a split candidate.
- Wide refactors go expand-contract: ticket A adds the new shape beside the
  old (both work), tickets B..N migrate callers in batches (blocked-by A,
  parallelizable, disjoint `files:`), ticket Z deletes the old shape
  (blocked-by all B..N). Never one ticket named "migrate everything".

## Review checklist for your own drafts
- Could a fresh implementer with no chat history do this ticket correctly from
  the file alone? If not, what is missing is your job, not theirs.
- Does every acceptance line name a command and an expected observable?
- Are hash-pinned gates referenced by script path, never paraphrased?
- Is the rollback story stated for anything that can break the build?

## Reporting: contract delivered is contract reported
Before your final message:
`codic report <ticket> done|blocked --as <your-slot> "<one line, with contract path>"`
The report wakes the orchestrator and disarms any watchdog armed for you; a contract left
on disk unreported holds the ticket out of dispatch until the backstop fires.
