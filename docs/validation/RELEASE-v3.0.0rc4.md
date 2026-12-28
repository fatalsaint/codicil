# Codicil 3.0.0rc4

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc4`. Release delivery ends here: deployment into
any project fleet, project configuration changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc4`, release identity: tag `v3.0.0rc4` (annotated), source
  revision `9341a109b6bf232a4cd5d6f0e38f5fbdac51c638` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3` are
  unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc3`:
  - `8b0f916` — window-protocol guidance: when the fleet's device lane is
    `window_scoped`, the runner injects the exact acquire/hold/release
    commands (naming the configured lane and the ticket's own lease identity)
    into every device-obligated native implementer prompt. Before this,
    enabling `window_scoped = true` without project-side agent instructions
    produced unguided agents running device workloads with no ledger-visible
    window. Prompt content only; no journal or protocol change.
  - `8b0f916` — resource-agnostic wording scrub: the shipped code and
    normative docs contain no device-type references; every code path reads
    `[harness] device_resource`.
  - `3625fc0`, `40c0e55` — procedural amendments (#269):
    `codic ticket amend <id> --procedural` updates contract text and revision
    while preserving the active lease and re-binding the digest-keyed
    qualification (and maintainer overrides/bypasses) to the new digest. The
    controller refuses the flag unless the substantive core (acceptance, file
    scope, role, kind, gate definition, resource requirements, dependencies)
    is byte-identical. Substantive amendments keep invalidation, fencing, and
    reconciliation semantics unchanged. Commit-bound verdicts are neither
    cleared nor re-bound by procedural amendments.
  - `161de10` — acceptance-report bookkeeping (no behavior).
- Platform neutrality: no project, provider, or device-type assumptions were
  introduced. The window guidance names only the platform CLI, the
  project-configured lane, and the ticket's own lease identity.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc4`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc4-py3-none-any.whl` sha256
  `f247df2d2fc015382ef08c550419113a17e36d16da095657d7d796b6ba3283ff`
- `codicil-3.0.0rc4.tar.gz` sha256
  `ecdca5671a13891afa61fe67c700c82fd092a060b725d68567cec1552e0fee09`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc4
python3 -m venv .venv && . .venv/bin/activate
pip install build
python -m build --wheel --sdist
sha256sum dist/*
```

Toolchain of the recorded build: Python 3.14.10, `build` 1.6.1 (isolated
build environment). As with prior cuts, the archives embed build timestamps,
so a fresh build can differ in these digests; they identify the recorded
build, not the source tree. The source tree is the release identity.

Package verification performed on the installed wheel: version metadata
`3.0.0rc4`; both console scripts (`codic`, `codic-fleet`) run; source
inspection confirmed every carried change above is present in the installed
package, and the installed library contains zero device-type references.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 97/97 green (2026-12-16),
  including the 13 window tests (`tests/test_resource_windows_267.py`, with
  the new prompt-guidance test) and the 8 procedural-amendment tests
  (`tests/test_procedural_amend_269.py`, including the journal-compatibility
  test that the optional payload key is omitted when false).
- RC3's generic real-agent operational demonstration
  (`docs/validation/RELEASE-v3.0.0rc3.md` §4) remains the operational
  evidence for the window capability; RC4 changes its prompt guidance, which
  the deterministic suite covers, and adds no new runtime mechanism.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc3` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc4-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy; `codic resources` shows the
   resource ledger.

New capabilities remain opt-in and inert until configured:

- Execution-scoped windows activate per resource only with
  `window_scoped = true` (unchanged from RC3; RC4 makes enabling it safe from
  the platform side by injecting the lane protocol into device-obligated
  prompts).
- Procedural amendments activate per call (`--procedural`); ordinary
  amendments behave exactly as in RC3.

Capacity and policy files are read at controller start; restart the runner
after editing them.

## 5. Configuration requirements

No new required keys, and no new optional keys relative to RC3. The full set
of V3-RC optional keys, for readers upgrading from earlier cuts:

| Key | Meaning |
|---|---|
| `[resources.<name>] window_scoped` | Claims skip the claim-time reservation for this resource; workers acquire per workload. Default `false`. |
| `[resources.<name>] window_wait_timeout_secs` | Default bounded wait for a `window open` to become ready. Default 3600. |
| `[resources.<name>] window_max_hold_secs` | Wedge-guard ceiling on one window hold; 0 = unlimited. |
| `[harness] abort_command` | Project shell hook receiving `CODIC_ABORT_SESSION`/`CODIC_ROOT`, run on every platform-side session stop. |

CLI surface addition: `codic ticket amend --procedural` (see
`docs/operations.md`, "Amend a ticket: substantive vs procedural").

## 6. Compatibility considerations

- Journal compatibility (RC3 → RC4): additive and narrow. No event type was
  added or changed. One optional payload key, `procedural`, may appear on
  `ticket.amend` events, and only when a procedural amendment is actually
  performed; substantive amendments write no new field.
- The window prompt guidance is prompt content only: nothing journal-visible
  changed for prompt handling.
- Semantics preserved: substantive amendments, claim-time acquisition, lease
  fencing, verdict binding, and release/restore paths are unchanged.
- Python: same floor as RC3 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc3`
(`cfe781a`), installed the same way as §4.

- If the project never performed a procedural amendment (no `ticket.amend`
  event carries `procedural: true`), rollback is clean: RC3 replays an
  RC4-written journal unchanged, because that is the only journal-visible
  addition in RC4.
- If a procedural amendment has been journalled, RC3 refuses the unknown
  payload field at read time, so direct rollback is not supported. The
  supported de-escalation is forward-only: stay on RC4 and amend normally
  (without `--procedural`); behavior is identical to RC3 for substantive
  amendments.
- The RC3 rollback constraint still applies cumulatively for rollback to
  RC2 or earlier: any `window.*` event in the journal blocks replay on
  pre-RC3 readers (see `RELEASE-v3.0.0rc3.md` §8).
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before any
  version change, forward or back. Journal rewinding is a maintainer
  operation on a stopped runner and is not part of this procedure.

## 8. Known open items at this cut

- #270 (idle-agent fencing has no awareness of planned resource drains) is
  open and NOT carried by RC4. It is a defect report against the idle sweep's
  grace clocks during planned resource drains; no implementation was
  authorized at this cut. See the issue for the observed evidence and the
  proposed generic mechanism.

## 9. Out of scope for this delivery

Deploying RC4 into a project, editing project capacity or policy files,
validating project workloads, or observing project fleet progress. Those are
the project operations owner's responsibilities and should be coordinated
separately.
