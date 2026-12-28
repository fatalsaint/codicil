# Codicil 3.0.0rc21

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc21`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc21`, release identity: tag `v3.0.0rc21` (annotated), source
  revision `f2a98e3fec9ce085b6d253bb3ec2cf150593208a` on
  `phase5-policy-lifecycle` (carrying scope-discovery commit `8173f31`
  directly on the published RC20 history).
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9`, `v3.0.0rc10`, `v3.0.0rc11`, `v3.0.0rc12`, `v3.0.0rc13`,
  `v3.0.0rc14`, `v3.0.0rc15`, `v3.0.0rc16`, `v3.0.0rc17`, `v3.0.0rc18`,
  `v3.0.0rc19`, `v3.0.0rc20` are unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc20`:
  - Scope-discovery path (maintainer decision): implementers may touch
    files outside the declared write scope in both modes. The
    implementer prompt now advertises the lease-bound write
    reservation in both modes (previously enforced-mode only): request
    it to record the expansion in effective scope; it binds to the
    current lease, keeps session/worktree alive, amends no contract,
    costs no repair attempt, and conflicts name the owning ticket.
    Modifying needed files is expected behavior, not a stop condition,
    and a knowingly incomplete submission remains wrong: the existing
    attempt-fail escape is the path when the ticket cannot complete.
  - Reviewer scope rule (uniform, both modes): never reject solely
    because changed files fall outside the declared list. Changes
    outside the list get the same correctness scrutiny as any other
    change and are rejectable on their merits when unnecessary,
    incorrect, or unrelated to what the ticket is trying to
    accomplish; incompleteness against acceptance (including missing
    wiring/callers) and protected-path violations remain grounds.
    Mechanical gates are unchanged: finalize/merge judge effective
    scope (contract + grants) under enforcement and protected globs
    in both modes.
- Platform neutrality: prompt guidance only; no gate, controller, or
  journal changes. No project, provider, model, or device-type
  assumptions. RC20 incremental replay/prune and all earlier
  guarantees are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc21`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc21-py3-none-any.whl` sha256
  `8074a0fd7e626600065782981285dc1891126e98fcc9608c5d667669764d6984`
- `codicil-3.0.0rc21.tar.gz` sha256
  `30e250b9b79c59e97837616e43016e5dcec8255b5382bf949c2b838e3bae03ce`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc21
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
`3.0.0rc21`; console scripts run.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 115/115 green on the
  recorded rerun, including the extended
  `tests/test_policy_consistency_275.py`
  (reservation guidance now asserted in both modes; reviewer scope
  rule asserted in both modes with the merits wording).
- Existing scope arbitration (#259), qualification (#179), claim
  (#275), incremental replay, prune, and window suites remain green
  unchanged.
- Disclosure: the first tagged-tree run under host load ~12 flaked in
  `test_validation_sustained` (rotation timing, `A=implementing`);
  interleaved reruns pass on both the RC20 and RC21 trees, and this
  cut's lib diff is prompt text only, which that mock path does not
  consume.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc20` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc21-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

Behavior notes on upgrade: prompt text only. Implementers in declared
mode now see the reservation path; reviewers in both modes apply the
scope rule. No ticket, journal, or policy state changes.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC20 → RC21): no new event types, no payload
  changes, no reducer changes. Prompt text only. Cumulative
  constraints from RC7-RC20 records apply unchanged.
- Semantics preserved: enforced-mode mechanical scope gates, protected
  globs in both modes, dynamic reservations, and all RC7-RC20
  guarantees are unchanged.
- Python: same floor as RC20 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc20` (`7a87200`),
installed the same way as §4.

- Direct rollback is supported: RC21 introduces no new event types or
  payload fields.
- Known rollback regression: declared-mode implementers again read no
  reservation guidance, and reviewers again have no explicit
  scope-rule instruction.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. This cut carries the maintainer-directed scope-discovery prompt
alignment (no upstream ticket number). #270 through #290 remain
closed. The upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC21 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
