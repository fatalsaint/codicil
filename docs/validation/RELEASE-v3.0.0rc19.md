# Codicil 3.0.0rc19

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc19`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc19`, release identity: tag `v3.0.0rc19` (annotated), source
  revision `58927462b65e18dcd4e2b1dc8e8164867277682c` on
  `phase5-policy-lifecycle` (carrying the approved topic commit
  `5c225efbb5302b594c63ea234b22a03140f78369`, previously published for
  review as `origin/feat/declared-advisory-scope`).
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9`, `v3.0.0rc10`, `v3.0.0rc11`, `v3.0.0rc12`, `v3.0.0rc13`,
  `v3.0.0rc14`, `v3.0.0rc15`, `v3.0.0rc16`, `v3.0.0rc17`, `v3.0.0rc18` are
  unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc18`:
  - Declared-mode opt-in advisory architect scoping (approved plan,
    maintainer-authorized for release by the project maintainer):
    `[advisory_scope] tickets = [...]` in `policy.toml` opts selected
    tickets into at most one automatic advisory architect attempt per
    ticket and contract digest. Held opted-in tickets are adviseable
    (plain maintainer hold is the explicit pre-implementation wait,
    separate from opting in); quarantined tickets and global admission
    pause still exclude launches, and architect slot limits apply as
    before. Outcomes are advisory only: claims, dispatch blockers,
    and ready filtering in declared mode are unchanged, so claims stay
    independent of advisory results. Unlisted tickets launch nothing.
  - Retry identity is journal-projected and exact. Consumption is
    retained per ticket/full digest (`worker.start` scope fold) and
    maintainer retry authorization per ticket/full digest
    (`attempt.chain_clear` fold, via the existing `codic attempts
    clear` verb): one clear yields exactly one retry across ticks,
    restarts, and failed launches, and A→B→A digest round trips never
    restore a consumed attempt. Settlement matches the exact
    per-dispatch qualify op id persisted in the scope intent against
    the `ticket.qualified` fold for the ticket and current full digest
    (`advisory_verdicts`), never timestamps; a foreign verdict cannot
    settle a retry, and a same-second verdict settles on op identity
    alone. Reservation rechecks digest, eligibility, and unconsumed
    authorization against fresh state before journaling the slot, so
    a concurrent claim or amendment cannot debit the wrong digest.
    Mid-flight claim/amend cleanup follows the generic paths.
  - v2-compat is unchanged: the opt-in list is ignored there, and
    enforced qualification (scheduler, bypass records, requalify
    predicates, ready filtering) behaves exactly as before.
- Platform neutrality: opt-in is project policy data; accounting is
  generic journal projection. No project, provider, model, or
  device-type assumptions. RC18 replay reconstruction, RC17 orphan
  retirement, and all earlier guarantees are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc19`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc19-py3-none-any.whl` sha256
  `64c90f13cfedda72c2777a28e7a65b0c08bb23d97508ac01a78424434c607d75`
- `codicil-3.0.0rc19.tar.gz` sha256
  `41204d114a63e59ba461f2918012b53488b4468d49971b0bb9abe2bcc4efb1df`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc19
python3 -m venv .venv && . .venv/bin/activate
pip install build
python -m build --wheel --sdist
sha256sum dist/*
```

Toolchain of the recorded build: Python 3.14.10, `build` 1.6.1 (isolated
build environment). As with prior cuts, archives embed build timestamps, so
a fresh build can differ in these digests; they identify the recorded build,
not the source tree.

Package verification performed on the installed wheel: version metadata
`3.0.0rc19`; console scripts run; source inspection confirmed the advisory
scheduler branch and RC18-carried changes are present in the installed
package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 114/114 green,
  including the new `tests/test_declared_advisory_scope.py` (9 tests:
  opted-in launch/settle on own op, blocked retry settling same-second
  on its own event, foreign verdict refusal, restart and failed-launch
  bounds, A→B→A retention, held path with claim independence,
  default-declared and v2-compat boundaries, reservation race abort,
  claim mid-flight cleanup).
- Review-gate proof run on the topic commit before release:
  `test_declared_advisory_scope`, `test_declared_qualification_288`,
  `test_policy_consistency_275`, `test_qualification_179`,
  `test_qual_escape_181`, `test_scope_slot_195`,
  `test_policy_authority` all exit 0; `git diff --check` against the
  RC18 base clean.
- Existing qualification (#179), qual-escape (#181), claim-arbitration
  (#259), policy-consistency (#275), declared qualification (#288),
  architect, scope-slot (#195), and policy-authority suites remain
  green unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc18` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc19-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

Behavior notes on upgrade:

- Without `[advisory_scope]` in `policy.toml`, behavior is identical
  to RC18 in declared mode (no architect launches).
- Opting a ticket in takes effect on the next runner tick (policy is
  re-read live); removing it stops future advisory launches. A
  ticket already attempted keeps its journalled consumption.
- To request advice before implementation on a selected ticket, hold
  it explicitly (`codic hold`); the advisory attempt still runs while
  held, and claims remain impossible until resume regardless of the
  advisory outcome.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.
One new optional section:

| Key | Role in this cut |
|---|---|
| `[advisory_scope] tickets` | Declared-mode advisory architect opt-in list (ticket ids). Absent/empty = RC18 behavior. Ignored in v2-compat. |

## 6. Compatibility considerations

- Journal compatibility (RC18 → RC19): no new event types and no
  payload changes. The three new Ticket projections are derived
  folds of existing events (`worker.start`, `attempt.chain_clear`,
  `ticket.qualified`) and default empty for old journals, which is
  fail-closed for retry authorization (first attempts remain governed
  by scoped-digest staleness as before). Cumulative constraints from
  RC7-RC18 records apply unchanged.
- Semantics preserved: enforced-mode qualification end to end,
  declared-mode claim/dispatch independence, manual qualify/scope
  recording, and all RC7-RC18 guarantees are unchanged.
- Python: same floor as RC18 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc18` (`d54ccaa`),
installed the same way as §4.

- Direct rollback is supported: RC19 introduces no new event types or
  payload fields, and advisory consumption projections are derived
  state an RC18 binary ignores.
- Known rollback regression: declared-mode advisory scoping is
  unavailable and the scheduler returns to full retirement (#288
  behavior); advisory attempts already launched keep their journalled
  records. Prefer staying on RC19 if advisory scoping is in use.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. This cut carries the approved advisory-scope plan (no upstream
ticket number; maintainer-authorized direct implementation and release).
#270 through #290 remain closed. The upstream board has no other open
issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC19 into a project, editing project capacity, policy, or
service configuration (including adding `[advisory_scope]` entries or
holds to live tickets), validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
