# Codicil 3.0.0rc24

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc24`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc24`, release identity: tag `v3.0.0rc24` (annotated), source
  revision `5391b999a1aad67fa3c5f15954dd398baf2378d5` on `main`
  (carrying fix commit `8560702269be528abc869b99f8ba432981b809c7`).
- Immutable identities preserved: `v3.0.0`, `v3.0.0rc1` through
  `v3.0.0rc23`, `rc-3.0.0rc1`, `v0.9.0`, `v0.9.1`, and `v2-final` are
  unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc23`:
  - #293 OpenCode startup settle. `HerdrAgents.prompt()` now waits
    `model_settle_secs` (default 3.0s, `[harness]` configurable, 0
    disables) after `interactive_ready` before the **first** prompt to
    an opencode session, so per-directory config/model/agent state
    has applied server-side before the session binds a model. Later
    prompts never settle; non-opencode kinds never settle. This is
    the deterministic form of the field-proven settle workaround:
    observed failing launches created their session ~14ms before
    `agent.updated` landed, successful ones ~1.35s after.
  - #293 launcher-race mismatches no longer charge the attempt loop.
    The `attempt.fail` reducer skips the consecutive-failure chain
    increment for `session model mismatch` protocol failures (the
    #292 fence), classifying them as launcher/infra races rather than
    ticket work-product failures. Ordinary failures charge the chain
    exactly as before.
- Platform neutrality: settle applies only to the `opencode` harness
  kind; the chain exemption keys on the matcher's own reason string.
  No project, provider, model, or device-type assumptions. All RC23
  and 3.0.0 behavior is otherwise unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc24`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc24-py3-none-any.whl` sha256
  `009abf645b21b439556abb140dd87f6876273a19746360bfea9b53be066c63a5`
- `codicil-3.0.0rc24.tar.gz` sha256
  `ab0c12b950a54e0ba329b0f202ad71668b3d07e35455a205284476a2931566e3`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc24
python3 -m venv .venv && . .venv/bin/activate
pip install build
python -m build --wheel --sdist
sha256sum dist/*
```

Toolchain of the recorded build: Python 3.14.10, `build` 1.6.1 (isolated
build environment). As with prior cuts, archives embed build timestamps, so
a fresh build can differ in these digests; they identify the recorded build,
not the source tree.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 118/118 green on the
  recorded rerun, including the new
  `tests/test_opencode_settle_293.py` (first-prompt settle for
  opencode only, later prompts immediate; mismatch failures do not
  charge the loop; ordinary failures still do).
- Pre-fix, the settle test failed (no settle path existed) and the
  mismatch test showed `fail_chain.count=3` charging `dec-attempt_loop`
  after three launcher-race fences.
- Existing herdr harness, attempt-loop (#158), worker lifecycle (M1),
  variant probe (#160, updated expectation), session model assertion
  (#292), corrective (#159), and supervisor handoff (#248) suites
  remain green.
- Disclosure: the first tagged-tree run under host load ~21 (runaway
  orphaned grep processes on the host, since killed by the operator)
  flaked in `test_fair_windows_277` (1s fairness-cap timing race) and
  `test_validation_sustained` (rotation timing); both pass standalone
  immediately after, and the recorded rerun above is fully green.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc23` (or any earlier tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc24-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

Behavior notes on upgrade: first prompts to opencode sessions wait up
to `model_settle_secs` (default 3s) after readiness; set
`[harness] model_settle_secs = 0` to disable. Tickets already parked
behind `dec-attempt_loop` from pre-RC24 mismatch fences keep their
journalled chain until a maintainer `attempts clear` (existing verb)
re-arms them; new mismatch fences no longer add to the chain.

## 5. Configuration requirements

No new required keys, no changed defaults. One new optional key:

| Key | Role in this cut |
|---|---|
| `[harness] model_settle_secs` | First-prompt settle wait for opencode sessions (#293). Default 3.0; 0 disables. |

## 6. Compatibility considerations

- Journal compatibility (RC23 → RC24): no new event types. The
  `attempt.fail` reducer fold changes only for the mismatch reason:
  replaying a pre-RC24 journal under RC24 recomputes `fail_chain`
  without counting historical mismatch fences, so a ticket parked
  behind `dec-attempt_loop` solely by mismatches becomes dispatchable
  again on upgrade (maintainer `attempts clear` remains the explicit
  re-arm for ordinary chains). Cumulative constraints from
  RC7-RC23 records otherwise apply unchanged.
- Semantics preserved: probe fencing (#292), heartbeat thread (#291),
  gate execution, and all RC23/3.0.0 guarantees are unchanged.
- Python: same floor as RC23 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is `v3.0.0rc23` (`a372900`), installed the same way as §4.

- Direct rollback is supported: RC24 introduces no new event types or
  payload fields. Replay under RC23 recomputes historical mismatch
  fences into the chain again (derived state only).
- Known rollback regressions: no first-prompt settle (#293 race
  returns) and mismatch fences charge the attempt loop again.
  Prefer staying on RC24.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #293 is carried and closed at this cut. The upstream board has
no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC24 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
