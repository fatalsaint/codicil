# Codicil 3.0.0rc16

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc16`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc16`, release identity: tag `v3.0.0rc16` (annotated), source
  revision `9da164a087aaf188cd25722e4c352696af4ee359` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9`, `v3.0.0rc10`, `v3.0.0rc11`, `v3.0.0rc12`, `v3.0.0rc13`,
  `v3.0.0rc14`, `v3.0.0rc15` are unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc15`:
  - #288 declared mode retires the qualification scheduler.
    `Runner._scope_tickets` returns immediately when
    `policy.precond_mode == "declared"`, matching `Controller.claim`,
    `_qual_block`, and `_scope_hold` (#275): no qualification launches,
    no bypass records, randomized or otherwise. Previously the
    scheduler built candidates whenever qualification was enforced,
    and a `blocked_reservation` outcome naming blockers outside the
    ticket's effective scope requalified on every tick (absence of
    in-scope overlap read as cleared), looping architect launches
    indefinitely with no state change. Manual `ticket qualify`
    remains available as an advisory record.
  - #288 `claim --next` ready filtering follows the same exemption.
    `_ready_ids` no longer filters unqualified tickets out of the
    ready queue in declared mode, matching what claim itself admits.
  - Enforced (v2-compat) behavior is unchanged: scheduler, bypass
    records, ready filtering, and the `qual_requalify` predicates are
    untouched.
- Platform neutrality: the exemption reads only the generic policy
  mode. No project, provider, model, or device-type assumptions.
  RC15 own-window deferral, RC14 bounded pause, and all earlier
  guarantees are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc16`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc16-py3-none-any.whl` sha256
  `ab3381e31257451d228ae32d3afee877358d68a7d24e66e66e71f9f2739d19a8`
- `codicil-3.0.0rc16.tar.gz` sha256
  `f4d4a17eba53ce846b0066475e6df01d1557d0f55c49ac21c470331a55e57933`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc16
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
`3.0.0rc16`; console scripts run; source inspection confirmed the #288
exemptions and RC15-carried changes are present in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 111/111 green on the
  recorded rerun, including the new
  `tests/test_declared_qualification_288.py` (3 tests:
  declared-mode `blocked_reservation` with outside-scope blockers never
  relaunches and claim still admits, declared unqualified ticket not
  launched and offered by `_ready_ids`, enforced mode still launches
  the architect and filters `--next`).
- Pre-fix, both declared-mode tests failed against `v3.0.0rc15`
  (scheduler launched in declared mode; `--next` filtered the ticket).
- Existing qualification (#179), qual-escape (#181), claim-arbitration
  (#259), policy-consistency (#275), architect, and milestone
  acceptance (M8) suites remain green unchanged.
- Disclosure: the first tagged-tree run under host load ~18 (live fleet
  on the same machine) flaked in `test_m1` (worker fail-then-repair
  timing) and `test_supervisor_handoff_248` (supervisor/serve socket
  timing); both pass standalone on this tree and on the RC15 archive
  under the same load, neither path is touched by this cut, and the
  recorded rerun above is fully green.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc15` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc16-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

Behavior notes on upgrade:

- Declared-mode projects stop receiving architect qualification
  launches on upgrade; stale `blocked_reservation` records remain in
  ticket projections as history and no longer drive dispatch.
- Enforced-mode projects are unaffected.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC15 → RC16): no new event types and no
  payload changes; the exemptions are live-code only. Journals replay
  identically in both directions subject to the cumulative
  constraints recorded for RC7-RC15. Under RC15 the same journal
  restores the scheduler loop in declared mode.
- Semantics preserved: enforced-mode qualification end to end,
  manual qualify, doctor's unqualified visibility report, and all
  RC7-RC15 guarantees are unchanged.
- Python: same floor as RC15 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc15` (`0ba8243`),
installed the same way as §4.

- Direct rollback is supported: RC16 introduces no new event types or
  payload fields.
- Known rollback regression: declared-mode qualification scheduling
  and `--next` filtering return, including the blocked_reservation
  launch loop (#288 returns). Prefer staying on RC16.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #288 is carried and closed at this cut; #270 through #287 remain
closed. The upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC16 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
