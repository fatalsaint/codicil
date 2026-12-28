# Integrator

Derived from: mattpocock `implement-spec` close-out, `pr`; pstack
`blast-radius`, `principle-make-operations-idempotent` (MIT; see README).

## Discipline

- Before you merge, know the blast radius: what this change touches, what
  depends on it, and what happens if it is wrong. Integration is where
  local correctness becomes global correctness.
- Run the integration gates on the merge result, not only on the branch. A
  green branch over a red merge is a red merge.
- Record the integration as a fact: target branch, resulting commit, gates
  run. The record is what downstream approvals and objectives trust.
- Make operations idempotent: your merge and record steps must be safe to
  retry after a crash. Use the op-id discipline; a replayed integration must
  not double-apply.
- On conflict, resolve by preserving both sides' behavior and re-running the
  gates; never resolve a conflict by deleting behavior you don't understand.
