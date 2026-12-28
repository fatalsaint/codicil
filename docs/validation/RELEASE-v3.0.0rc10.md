# Codicil 3.0.0rc10

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc10`. Release delivery ends here: deployment into
any project fleet, project configuration changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc10`, release identity: tag `v3.0.0rc10` (annotated), source
  revision `c73249b456b37b77467ffdfc3acbd53e23ef17eb` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9` are unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc9`:
  - #282 plan application validates objective ticket references.
    `objectives.validate_ticket_refs()` requires every id in a planned
    objective's `tickets` list to resolve to a ticket already in the
    journal or added by the same proposal. `plan --from ... --apply`
    and `boot` run this validation before writing `objectives.toml`
    and before proposing anything; an unknown id (for example a planner
    typo `"23"` for `"T23"`) fails closed with exit 2, naming each
    offending objective and its unknown ids, with no file written and
    no proposal applied. Previously the malformed id persisted and
    surfaced only as a permanent `missing` entry inflating the
    objective total.
  - Hand-written `objectives.toml` semantics are unchanged:
    `objectives.load` performs no journal referential check, so
    forward-declaring a not-yet-created ticket still loads and reports
    as `missing` until the ticket exists. Validation applies only at
    plan-application time, where the known set (journal + proposal
    adds) is well-defined. Legacy migration writes objectives built
    from real tickets and is unaffected.
- Platform neutrality: validation reads only generic journal ticket
  ids and proposal contents. No project, provider, model, or
  device-type assumptions, and no ticket-id format rules (ids remain
  arbitrary strings; only existence is checked). RC9 cancelled-ticket
  retirement and window-wait submit refusal, RC8 recovery guarantees,
  and RC7 scheduling/fairness guarantees are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc10`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc10-py3-none-any.whl` sha256
  `dd94520de7c5c6651100bcad6ee6aadab68da5deec8962d92f7f3d2da029debf`
- `codicil-3.0.0rc10.tar.gz` sha256
  `87c09deceb4e86b30afbf1721e5e4e9a3f2f5fe6bef1613095a4b9ee1cbf176a`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc10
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
`3.0.0rc10`; console scripts run; source inspection confirmed the #282
validation wiring at both write sites and the RC9-carried changes are
present in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 105/105 green,
  including the new `tests/test_plan_objective_refs_282.py` (4 tests:
  unit validation naming the objective and unknown id, `plan --from
  --apply` rejecting a typo reference with exit 2 and no
  `objectives.toml` write and no proposal applied, clean apply when
  references resolve via journal or same-proposal adds with no
  `missing` reported, `boot` rejecting the same bad plan with no write).
- Pre-fix, both CLI paths in the new suite exited 0 and persisted the
  malformed objectives against `v3.0.0rc9`, reproducing the report.
- Existing milestone/acceptance (M8), proposal (M5), planner-extract,
  declared-lifecycle, context-view, and project-acceptance suites
  remain green unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc9` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc10-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy.

Behavior notes on upgrade:

- Only plan application changes: a plan whose objectives reference
  unknown tickets is now refused before any write. Plans that
  previously applied cleanly are unaffected.
- An `objectives.toml` already containing a typo id (written under an
  earlier release) is not rewritten or rejected at load; it continues
  to report the id as `missing` until a maintainer corrects the file
  or creates the ticket. Repairing such a file is project operations,
  not part of this delivery.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC9 → RC10): no new event types and no payload
  changes; the validation is live-code only at plan application.
  Journals replay identically in both directions subject to the
  cumulative constraints recorded for RC7-RC9 (queue events block
  RC6-and-earlier replay; RC9 derives no new payload fields).
- Objectives files: format unchanged (`render` output identical for
  valid plans). A plan rejected under RC10 produces no
  `plan.apply` event and no file change, so no new journal states
  arise from the refusal itself.
- Semantics preserved: hand-written forward declarations, `missing`
  accounting for absent declared tickets, scope digests, and all
  RC7-RC9 behavior are unchanged.
- Python: same floor as RC9 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc9` (`27ea481`),
installed the same way as §4.

- Direct rollback is supported: RC10 introduces no new event types or
  payload fields. Cumulative constraints from earlier records apply
  unchanged.
- Known rollback regression: plan application again accepts objective
  ticket references that do not exist (#282 returns). Prefer staying
  on RC10 if planner output is applied unattended.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #282 is carried and closed at this cut; #270 through #281 remain
closed. The upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC10 into a project, editing project capacity, policy, or
objectives files, validating project workloads, or observing project
fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
