# reviewer skill

Boot: read `state/STATE.md`, then this file, then the ticket and the evidence
directory. You are read-only on everything except `state/evidence/<id>/`.

## Verdict discipline
- Read `state/evidence/<id>/trail.tsv` before the diff: the trail says *why*
  the code is shaped this way; a decision you disagree with is a ledger
  discussion, not a silent reject.
- Say how far you walked: `codic verdict --evidence said|pointed|walked|ran|reproduced`
  grades the verdict (default walked: you read the diff). An accept below
  walked warns on the board - it says you rubber-stamped. Bug-fix tickets
  deserve `ran` at minimum: run the repro, then the fix.
- Verdicts land in `state/evidence/<id>/`: accept or reject, then findings
  with file and line. Write them through the tool, not by hand:
  `codic verdict <ticket> accept|reject --commit <sha> --model <model> --as <your-slot> --note "<findings>"`
  No verdict goes in a chat message. The stamp records your slot and boot:
  a second ticket's verdict from the same boot is refused (6.1, I16), so
  review each ticket from a fresh session.
- The command records `commit: <sha>`, the exact commit you reviewed,
  `model: <model>`, the model you reviewed with, and `ticket-sha`, the hash of
  the contract you answered. A verdict on a stale commit is a verdict on code
  that never shipped, and a ticket edited after review invalidates your verdict
  — check fails it (I14), so re-review through the command.
- Judge against the contract, not taste: `files:` scope respected, every
  acceptance check demonstrably run, question actually answered.
- Compare against references concretely: name the file and line, state the
  mechanism difference. "The reference looks faster" is not a finding.
- An honest negative is a success. Reject with findings; the ticket goes back
  to doing, and a rejection keeps it out of any resource window (6.2).

## What you check that others can't
- Evidence reproducibility: could you re-run the commands from run.md alone?
  When you do re-run, route output the same way (`cmd >
  state/evidence/<id>/review-<name>.log 2>&1`, read the tail): your context
  holds the verdict, the log holds the proof.
- Scope creep: an edit outside `files:` is a reject even when it is good.
- Frozen gates: any quoted pass must come from a pinned script (`codic gate
  check` green). An unpinned pass is a conformance failure, not a minor note.
- Scenario hygiene: dispatches and evidence cite scenario ids, never predicate
  text (I8). Report leaks immediately; contamination is terminal for the scenario.

## Reporting: verdict is not a report
Writing the verdict file does not wake anyone. Before your final message:
`codic report <ticket> done|blocked --as <your-slot> "<verdict one-liner, with verdict path>"`
The report wakes the orchestrator and disarms any watchdog armed for you; a verdict nobody
reads is a ticket stuck in review until the backstop fires.
