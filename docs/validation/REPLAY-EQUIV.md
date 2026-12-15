# Replay-equivalence: live Ninox journal, V2 vs V3 reducer

migration-validation.md 6.1. Recorded 2026-12-15 during Phase 6+ work.
Read-only: both reducers replay the live journal in place; no live state is
written.

## Method

- Journal: `/home/fatal/ninox/.codic/state/events`, 7542 events, seq 7542,
  56 tickets. Copied to no location; replayed read-only from the live path.
- Old reducer: `v2-final` tag (`62decf7`) in a throwaway worktree.
- New reducer: `phase5-policy-lifecycle` working tree (V3).
- Normalized dump per reducer: per-ticket status, commit, evidence,
  lease_epoch, contract_digest, quarantined/held, attempts, review decision,
  merge_commit; plus seq and law_rev. V3-only state (knowledge, facts,
  policy_rev, revocations) reported separately, not compared.

## Result

The two normalized dumps are byte-identical (`diff` clean, 19754 bytes each).
V3-only additions on this journal are all zero, as expected: the live journal
is pure V2 and carries no knowledge/fact/policy events, so the V3 reducer
folds exactly the V2 state.

This confirms the V3 reducer is a faithful superset of the V2 reducer on real
production history: every ticket's lifecycle state, bindings, and integration
facts reproduce identically, and the new event types are purely additive.

## Reproduce

```
EV=/home/fatal/ninox/.codic/state/events
python3 dump_state.py <v2-final-worktree>/lib "$EV" > v2.json
python3 dump_state.py <v3-tree>/lib "$EV" > v3.json
diff v2.json v3.json   # clean
```

`dump_state.py` is the normalizing dumper (in scratch; folded into the
validation harness for the release candidate).

## Scope note

This is 6.1 (replay-equivalence). It does not by itself cover 6.2 (fresh
execution under the Ninox pack), 6.3 (concurrency), 6.4 (crash injection),
6.5 (two-project), or the cutover/rollback rehearsal (migration-validation
§3/§4). Those remain.
