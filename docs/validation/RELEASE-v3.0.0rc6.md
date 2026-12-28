# Codicil 3.0.0rc6

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc6`. Release delivery ends here: deployment into
any project fleet, project configuration changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc6`, release identity: tag `v3.0.0rc6` (annotated), source
  revision `a4a8141d19655acfe726eb183b8e77006ac2de7b` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5` are unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc5`:
  - #276: an execution-scoped `window.open` now applies the lane's declared
    `[resources.<lane>] drains` in the same event, exactly as claim-time
    windows do. The window carries the drain list in its event payload
    (omitted when empty), marks those not already in force on the ledger,
    and records them on the lane. Admission and model selection then
    refuse new dependency-dependent work for the whole window without any
    separate dispatch special case.
  - Closing a window (normal close, reconciler force-close, or owner
    failure/requeue cleanup) lifts exactly the drains that window marked:
    immediately on lanes that need no restoration, otherwise only at the
    verified `resource.free` endpoint. Failed restoration keeps the
    dependency fenced until re-verification succeeds.
  - Manual drains are never claimed or cleared by a window: a
    `resource.drain` without `by` is explicitly owned (`drain_auto`
    false), `undrain(by=<ticket>)` refuses non-automatic drains, and both
    the claim-time and execution-window reducers skip drains already in
    force. Pre-existing and mid-window operator drains survive both
    window paths.
- Platform neutrality: the change reads only generic capacity and ledger
  primitives (`drains`, window map, resource ledger, restore/free
  lifecycle). No project, provider, or device-type assumptions.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc6`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc6-py3-none-any.whl` sha256
  `919cf50e09aea7edb1f1adf684ea2449be70cfc3ddc23489fb0631d5588f9558`
- `codicil-3.0.0rc6.tar.gz` sha256
  `384aeac79de9a3e77664433127ce36215eb9085f3fb143188f2db25073624640`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc6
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
`3.0.0rc6`; console scripts run; source inspection confirmed the #276
controller/event/reducer/resource changes and all RC5-carried changes
(#270-#275) are present in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 101/101 green (2026-12-17),
  including the new `tests/test_window_drains_276.py` (9 tests: open marks
  lane drains; model selection refused while drained and restored after
  verified free; deferred lift vs no-restore immediate lift; failed restore
  keeps the drain until auto re-verification frees the lane; pre-existing
  and mid-window manual drains preserved; force-close lifts; replay
  determinism).
- The existing window, planned-outage, policy-consistency, and gate suites
  remain green. `test_idle_and_halt_270.py` now expects the planned-outage
  name to be the drained dependency (`svc`), since #276 journals that
  drain in the window event.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc5` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc6-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy.

Behavior notes on upgrade:

- For a `window_scoped = true` lane that declares `drains`, opening an
  execution-scoped window now suspends admission for those services (and
  therefore model selection for models whose `depends_on` points at them)
  until the window closes and, if the lane needs restoration, until that
  restoration is verified. This is the defect correction (#276). Lanes
  without `drains` behave exactly as before.
- A manual `codic resource drain` is no longer overwritten or cleared by
  a window that happens to drain the same resource; if a window predates
  your manual drain, the manual drain remains in force after the window
  closes.

## 5. Configuration requirements

No new required or optional keys. Relevant existing keys:

| Key | Role in this cut |
|---|---|
| `[resources.<lane>] drains` | Now applied by execution-scoped `window.open` as well as claim-time windows (#276). |
| `[models.<m>] depends_on` / `[providers.<p>] depends_on` | Models/providers are refused while a drain target is suspended; #270 pauses inactivity accounting during the same planned outage. |
| `[resources.<lane>] window_scoped` | Lanes using execution-scoped windows; unchanged. |
| `[resources.<lane>.hooks]` restore / health | Verified restoration gates lifting the window's drains on restore-requiring lanes (#276). |
| `[harness] abort_command` | Unchanged from #274 (window force-close terminates the owner before release). |

## 6. Compatibility considerations

- Journal compatibility (RC5 → RC6): no new event types. The only new
  payload field is the optional `drains` list on `window.open`; it is
  emitted only when the lane actually has a drain to mark (never for
  fleets with no lane drains or for windows whose drains are already in
  force). New derived ledger keys (`window_drains`, `drain_lift`) live in
  replayed state, not in journal payloads.
- Rollback constraint: an RC6-written `window.open` event that carries a
  non-empty `drains` field cannot be replayed by the RC5 binary (unknown
  payload field, fail-closed). Fleets that never open an execution window
  on a lane with active drains keep direct RC5 rollback. This is the same
  kind of cumulative constraint introduced by `procedural` amend payloads
  (RC3) and `window.*` events (pre-RC3).
- Manual-drain ownership is a reducer semantics change (`resource.drain`
  without `by` sets `drain_auto` false). Journals are unaffected; an RC5
  replay of an RC6 journal with layered manual drains may classify a
  manual drain as automatic once, which is benign for admission safety
  but is another reason to prefer rolling back to RC5 only on snapshots
  with the constraint above satisfied.
- Python: same floor as RC5 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc5` (`bd45dbe`),
installed the same way as §4.

- Direct rollback is supported when the RC6 journal contains no
  `window.open` event with a non-empty `drains` payload (see §6). Check
  the journal before rolling back:

  ```sh
  python3 - <<'PY'
  import json, glob
  for p in sorted(glob.glob(".codic/state/events/*.json")):
      e = json.load(open(p))
      if e.get("type") == "window.open" and e.get("payload", {}).get("drains"):
          print("blocked:", p)
  PY
  ```

- If such events exist, restore the snapshot taken before the RC6
  upgrade (or keep the runner on RC6) before reinstalling RC5.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #270, #271, #272, #273, #274, #275, and #276 are all carried and
closed at this cut; the upstream board has no open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC6 into a project, editing project capacity or policy files,
validating project workloads, or observing project fleet progress. Those
are the project operations owner's responsibilities and should be
coordinated separately.
