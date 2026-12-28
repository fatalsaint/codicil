# Codicil 3.0.0rc5

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc5`. Release delivery ends here: deployment into
any project fleet, project configuration changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc5`, release identity: tag `v3.0.0rc5` (annotated), source
  revision `bd45dbee631d329dbe3ac37c8974ecee80d67b1c` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4` are unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc4`:
  - `4d01817` + `304c7aa` — #271: oversized launch prompts no longer ride a
    single argv string. The herdr adapter spools them to a per-session file
    (full prompt verbatim, UTF-8; argv carries a pointer), with retire-time
    cleanup and a startup sweep. Deterministic launch failures (errno E2BIG)
    are classified at every launch site: bounded retries, then the stage
    halts with one visible decision instead of an identical retry loop;
    `codic attempts clear` re-arms a halted stage.
  - `304c7aa` — #270: the idle sweep pauses inactivity accounting for agents
    whose model dependencies (`[models.*].depends_on` /
    `[providers.*].depends_on`) are under a journalled planned outage
    (operator drain, claim-time window drains, or an open window on a lane
    whose `drains` cover the dependency). Grace clocks restart when the
    resource is usable again. Lease renewal, gone-session fencing, and
    reconciler expiry are untouched.
  - `d04d2cb` — #272: the native submission paths apply the same scope
    policy as integration: the declared file list fences only with
    `[scope] enforce = true`; `[scope] protected` globs are enforced in
    every mode. An empty declared list no longer deny-fails every change
    when enforcement is off.
  - `d04d2cb` — #273: a gate whose objective scope moved is cancelled
    before dispatch (no device window, no integrator attempt spent), and
    a stale (administratively invalidated) rejection no longer applies
    corrective proposals; corrective planning follows substantive
    rejections only.
  - `d04d2cb` — #274: force-closing a window terminates the owning session
    (pane close plus the project's `[harness] abort_command` hook) before
    the ledger close, so release asks restore hooks to verify a device
    whose workload was told to stop; a protocol-failing window owner is
    terminated before the transition is journalled; a resource whose
    restoration cannot be verified stays quarantined with a visible
    decision naming the cause.
  - `bd45dbe` — #275 + policy-consistency audit: the runner's pre-dispatch
    gates now mirror the controller's declared-mode exemptions instead of
    silently re-enforcing them: declared-file overlap no longer parks
    tickets when `precond_mode = declared`, and qualification (retired
    methodology in declared mode) no longer blocks dispatch or drives
    revalidation. The prompt paths state the fence the policy enforces:
    with `[scope] enforce = false` the implementer prompt reads the file
    list as coordination metadata, the write-reservation ritual is only
    offered where the list actually fences, and the architect prompt no
    longer promises write-scope failures that cannot occur. The audit
    verified the remaining paths (claim, integration, submission,
    exec-admission, review/approve prompts, advisory scope checks)
    consistent; protected globs, authority grants, evidence binding, and
    resource fencing are untouched.
- Platform neutrality: all corrections read only generic capacity and
  policy primitives (resource ledger, window map, `depends_on`, `drains`,
  policy scope/preconditions config, project hooks). No project, provider,
  or device-type assumptions.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc5`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc5-py3-none-any.whl` sha256
  `258d2a52b3779bf9f25460d8a1ffc3962f993458ca9a3d12963372eeab6623a1`
- `codicil-3.0.0rc5.tar.gz` sha256
  `1694672cfbcc2a1f95e4d8bbe00fc4404bd2840c7a311c657ad14f6cf88b74b1`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc5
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
`3.0.0rc5`; both console scripts run; source inspection confirmed every
carried change above is present in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 100/100 green (2026-12-17),
  including the new `tests/test_idle_and_halt_270.py` (4 tests),
  `tests/test_gate_and_window_272_274.py` (9 tests),
  `tests/test_policy_consistency_275.py` (7 tests), and the extended herdr
  spool test (verbatim content, retire cleanup, stale sweep, concurrent
  sessions).
- The window suite (13) and procedural-amendment suite (8) from prior cuts
  remain green unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc4` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc5-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy.

Behavior notes on upgrade:

- The oversized-prompt spool transport is automatic and inert for prompts
  under 96 KiB (the overwhelming majority). A new bounded directory
  `.codic/state/prompt-spool/` appears when an oversized prompt first rides
  it; it is cleaned on retire and swept at startup.
- The planned-outage idle pause activates only for fleets that declare
  `depends_on` on models or providers; without it nothing changes.
- The deterministic-launch-halt path activates only when a launch fails
  with errno E2BIG.
- Submission scope checks now honor `[scope] enforce` / `[scope]
  protected` exactly as integration does. A fleet running with
  `enforce = false` and tickets that declare no files will see attempts
  stop failing on undeclared-but-unprotected paths - that is the defect
  correction (#272); protected paths remain fenced in every mode.
- Stale acceptance gates are cancelled before dispatch and no longer
  generate corrective tickets (#273).
- Window force-closes now run the project's `[harness] abort_command`
  for the owning session before releasing the ledger entry (#274);
  projects without the hook behave as before at the ledger level.
- Fleets running `precond_mode = declared` will see the runner stop
  parking tickets on declared-file overlap and stop requiring
  qualifications at dispatch - both are the controller's declared-mode
  exemptions applied consistently (#275). v2-compat fleets are
  unaffected. Implementer/architect prompt wording now follows
  `[scope] enforce`; with enforcement off the declared list is presented
  as coordination metadata and the write-reservation ritual is not
  offered.

## 5. Configuration requirements

No new required or optional keys. Relevant existing keys:

| Key | Role in this cut |
|---|---|
| `[models.<m>] depends_on` / `[providers.<p>] depends_on` | Declares the resources a model's serving depends on; #270 pauses inactivity accounting for agents whose dependencies are under a planned outage. |
| `[resources.<lane>] drains` | Resources a window on this lane takes down; #270 reads it as the journalled promise of planned unavailability. |
| `[harness] idle_grace_secs` / `correction_grace_secs` | The clocks #270 pauses and restarts; semantics unchanged otherwise. |
| `[harness] abort_command` | The generic workload-recovery seam #274 now also drives on window force-close (in addition to lease revocation, #263). |
| `policy.toml [scope] enforce` / `protected` | Now applied identically at submission and integration (#272), and reflected in agent prompt guidance (#275). |
| `policy.toml [preconditions] mode` | `declared` now also exempts dispatch from scope-hold and qualification admission, mirroring `Controller.claim` (#275). |

## 6. Compatibility considerations

- Journal compatibility (RC4 → RC5): none required - RC5 adds no event
  types and no payload fields. A halt surfaces through the existing
  decision machinery; stage guards and the prompt spool are operational
  state under `state/lifecycle/` and `state/prompt-spool/`, never journal
  input.
- Semantics preserved: for fleets that declare no `depends_on`, and for
  launches that do not hit the argv limit, behavior is identical to RC4.
- Python: same floor as RC4 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc4` (`9341a10`),
installed the same way as §4.

- RC5 writes no new journal events or fields, so RC4 replays an
  RC5-written journal unchanged: direct rollback is supported with no
  constraints introduced by this cut. (The cumulative constraints from
  earlier cuts still apply for rollback to RC3 or earlier: `procedural`
  amend payloads block RC3 replay; `window.*` events block pre-RC3
  replay.)
- Leftover `state/prompt-spool/` files after rollback are harmless; the
  directory can be removed on a stopped runner.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #270, #271, #272, #273, #274, and #275 are all carried and closed at
this cut; the upstream board has no open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC5 into a project, editing project capacity or policy files,
validating project workloads, or observing project fleet progress. Those
are the project operations owner's responsibilities and should be
coordinated separately.
