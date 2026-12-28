# Codicil 3.0.0rc3

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc3`. Release delivery ends here: deployment into
any project fleet, project configuration changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc3`, release identity: tag `v3.0.0rc3` (annotated), source
  revision `cfe781a9de1bd55e2909e21c8389d993ab9464db` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1` (→ `c6e056c`) and `v3.0.0rc2`
  (→ `1c6b704`) are unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc2`:
  - `bb802b5` — field-activation defect corrections:
    - #263: every platform-side session stop (runner retire, spend-cap stop,
      reconciler stale sweep) also runs the project's
      `[harness] abort_command` server-side abort hook; `codic-fleet abort
      <session>` operator repair verb.
    - #264: review/approve launches elide an oversized embedded diff to a
      stat-only projection when mandatory context would be starved; a hold
      that still cannot fit names the diff size.
    - #265: a missing project-level acceptance objective is reported by
      `codic doctor` and `codic boot` from configuration load.
    - #266: quarantined resources with restore/health hooks are automatically
      re-verified on a bounded backoff (60s..30m) instead of waiting for a
      manual resume.
  - `4c9ee59` — execution-scoped resource windows (#267/#268, ADR 0002):
    lease-authenticated `codic window open|close|status`, a submit gate that
    refuses while a window is open, a reconciler force-close sweep, and
    per-resource opt-in (`window_scoped`). Assignment-scoped (claim-time)
    acquisition remains the default and is unchanged.
  - `88a0735` — acceptance-report bookkeeping (no behavior).
- Platform neutrality: the window capability is generic resource-lifecycle
  machinery. The kernel contains no GPU, provider, or project-specific
  assumptions; resource behavior lives entirely in project capacity
  configuration, hooks, and project-owned agent instructions.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc3`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc3-py3-none-any.whl` sha256
  `c1c6a1d6655ad90d7874cb008cd668ac4e6af2f016ce03bcb24602b51d02ef99`
- `codicil-3.0.0rc3.tar.gz` sha256
  `79425b86dad948cd86507c0dc69d782e7beb4d0e462d7d8b4a671173755392c6`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc3
python3 -m venv .venv && . .venv/bin/activate
pip install build
python -m build --wheel --sdist
sha256sum dist/*
```

Toolchain of the recorded build: Python 3.14.10, `build` 1.6.1 (isolated build
environment). As with RC2, the archive embeds build timestamps, so a fresh
build can differ in these digests; they identify the recorded build, not the
source tree. The source tree is the release identity; the artifacts are
convenience copies of it.

Package verification performed on the installed wheel: version metadata
`3.0.0rc3`; both console scripts (`codic`, `codic-fleet`) run; source
inspection confirmed every carried change listed above is present in the
installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 96/96 green (2026-12-16),
  including the 17 tests added by `bb802b5` and the 12 window tests
  (`tests/test_resource_windows_267.py`).
- Prior RC2 regression evidence remains valid; RC3 adds no breaking change
  to Core protocol semantics.

## 4. Operational validation evidence (generic)

Deterministic tests exercise the full lifecycle with real hook processes and
real reconciliation. In addition, a disposable real-agent operational
demonstration ran on this machine (CPU-only, dedicated Herdr workspace, local
model server; no project fleet involved):

- Three real coding agents claimed concurrently against one exclusive
  window-scoped resource lane (the RC3 concurrency win).
- The two device-flagged agents serialized on the lane through
  `window open/close`; one acquired and released the lane twice; pre-exec and
  restore hooks journalled per cycle; no window leaked.
- All three tickets completed the full native pipeline (implement, review,
  approve, integrate) to `done`.
- Evidence retained on the build host under
  `/home/fatal/v3-validation/win-demo/` (`EVIDENCE.txt`, runner log, hook
  log, journal).

The demonstration project is generic (a file-backed resource with echo hooks);
it demonstrates the platform mechanism, not any project workload.

## 5. Upgrade procedure (generic)

Upgrading from `3.0.0rc2` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc3-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged; the resource ledger
   gains the `windows` map lazily on replay (older journals replay
   identically).
4. Verify: `codic doctor` reports healthy; `codic resources` shows the
   resource ledger (now including a `windows` field).

New capabilities are opt-in and inert until configured:

- Execution-scoped windows activate per resource only when the project sets
  `window_scoped = true` in `[resources.<name>]` and its agent instructions
  adopt `codic window open/close`. Until then every claim behaves exactly as
  in RC2.
- The server-side session abort activates only when the project sets
  `[harness] abort_command`. Without it, stop behavior is unchanged from RC2.

Capacity and policy files are read at controller start; restart the runner
after editing them.

## 6. Configuration requirements

No new required keys. New optional keys:

| Key | Meaning |
|---|---|
| `[resources.<name>] window_scoped` | Claims skip the claim-time reservation for this resource; workers acquire per workload. Default `false`. |
| `[resources.<name>] window_wait_timeout_secs` | Default bounded wait for a `window open` to become ready. Default 3600. |
| `[resources.<name>] window_max_hold_secs` | Wedge-guard ceiling on one window hold; 0 = unlimited. |
| `[harness] abort_command` | Project shell hook receiving `CODIC_ABORT_SESSION`/`CODIC_ROOT`, run on every platform-side session stop. |

Agent-facing surface additions (documented in `docs/configuration.md` and
`docs/operations.md`): `codic window open|close|status`. Projects adopting
`window_scoped` must teach their agents the two verbs in project-owned
instructions; the platform does not assume any particular methodology.

## 7. Compatibility considerations

- Journal compatibility (RC2 → RC3): additive. No existing event type changed
  payload or semantics; two new event types (`window.open`, `window.close`)
  appear only when a project uses windows.
- Semantics preserved: claim-time acquisition, lease fencing, verdict binding,
  qualification digesting, and release/restore paths are unchanged for
  projects that do not opt in. The submit gate refuses only tickets holding
  open windows, which cannot exist before the feature is used.
- Internal fix worth knowing: pre-exec acquire operations are now
  generation-scoped in their op ids. This is journal-visible only as ordinary
  op-id strings; no operator action.
- Python: same floor as RC2 (3.14 tested; stdlib-only runtime).

## 8. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc2`
(`1c6b704`), installed the same way as §5.

- If the project never used execution-scoped windows (no `window_scoped`
  resource, hence no `window.*` events in its journal), rollback is clean:
  RC2 replays an RC3-written journal without changes, because RC3 added no
  other event types or payload fields.
- If window events exist in the journal, RC2 refuses them at read time
  (unknown event type), so a direct rollback is not supported. The supported
  de-escalation is forward-only: remove `window_scoped` from capacity.toml and
  restart the runner; the reconciler force-closes and drains any open window
  through the verified restore path, and the project returns to
  claim-time-only behavior while staying on RC3.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before any
  version change, forward or back. Journal rewinding is a maintainer
  operation on a stopped runner and is not part of this procedure.

## 9. Out of scope for this delivery

Deploying RC3 into a project, editing project capacity or policy files,
validating project workloads, or observing project fleet progress. Those are
the project operations owner's responsibilities and should be coordinated
separately.
