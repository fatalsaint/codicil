# ADR 0002: Execution-scoped resource windows alongside assignment-scoped acquisition

Status: approved 2026-12-16 by the maintainer (authorization to design and
implement, addressing issues #267 and #268).
Date: 2026-12-16.
Deciders: maintainer (decision), fleet operation (evidence).
Related: ADR 0001 (Core/Fleet boundaries), `docs/configuration.md`
(`[resources.<name>]`, execution-scoped windows), issues #210 (the
claim-time model this supplements), #267, #268, #263, #266.

## Context

The #210 design resolves a ticket's `requires_device` obligation to the
fleet's configured lane at claim time: the exclusive resource serializes the
whole assignment and the hooks wrap it. On the Ninox V3 fleet this produced
two observed failures:

1. With one exclusive device, every device-flagged ticket is refused at
   claim while any other holds the lane, even while its agents do purely
   CPU-side work. The fleet's throughput collapsed to one assignment at a
   time on a device needed only for short windows.
2. An implementer that launches its device workload detached and then
   submits races the lane's release hook (the still-running workload looks
   like an unmanaged process; the hook fails closed and quarantines the
   device) and sends a reviewer to evidence that is still being written.

A submit-time workload check cannot fix (2) as long as the platform has no
registration of the agent's workload, and (1) cannot be fixed inside
claim-time acquisition at all: the hold must become shorter than the
assignment.

## Decision

Add execution-scoped acquisition as a second supported model; keep
assignment-scoped acquisition the default so no existing project's
semantics change.

- Core owns the durable primitives. The resource ledger gains a `windows`
  map per resource binding a live window to `{ticket, lease_epoch, session,
  opened-at, closure}`. Two new journalled operations, `window.open` and
  `window.close`, reuse the existing holder reservation, so capacity,
  admission fencing, hook phases, and release/restore semantics apply
  unchanged. `window.open` also suspends the lane's declared `drains` in the
  same event (a claim-time window does the same at claim); the window
  records the drains it marked and lifting them waits for verified
  restoration on lanes that need it (#276). A pre-existing or later manual
  drain is never claimed or cleared by a window. `ticket.submit` refuses
  while the ticket has an open window.
  The lease fence authenticates agent calls: only the worker holding the
  ticket's current lease generation may open or close its window, so a
  stale or fenced attempt can neither acquire the lane nor release the
  current holder's.
- Fleet owns coordination. `window_scoped = true` on a resource makes the
  exec-admission hook skip the claim-time reservation for it. The runner's
  existing resource pass brings the reserved lane up (pre-exec hooks) and
  runs restoration on close, exactly as for claim-time holders. The
  reconciler force-closes windows whose ticket stopped implementing, whose
  lease was superseded or quarantined, or whose hold passed the configured
  `window_max_hold_secs` ceiling, following the ordinary verified-restore
  path.
- Configuration is per resource: `window_scoped`, `window_wait_timeout_secs`
  (bounded blocking wait for availability, no busy-polling),
  `window_max_hold_secs` (wedge guard, default unlimited; deliberately not
  an engineering budget), and `window_fairness_secs` (#277 provider-
  recovery gap and cooperative-yield horizon, default 900; 0 disables).
- Agent surface: `codic window open|close|cancel|status`, authenticated by
  the worker's lease identity (`--worker`, `--epoch`).

No new scheduler, no parallel resource subsystem: windows are ordinary
holders with an extra lease-generation binding, driven by the existing
runner pass and reconciler sweeps.

## Addendum (#277): durable FIFO queue and provider fairness

Supersedes the earlier consequence that waiting is contention-retry, not a
queue. Live operation showed poll timing deciding acquisition and
back-to-back windows starving provider-dependent assessment work for hours,
so waiting is now a journalled FIFO place per lane (`window.enqueue` /
`window.dequeue`), bound to one lease generation, head-only acquisition,
reducer purge on lease end, and a reconciler sweep for abandoned places.
After a close, a lane with declared drains observes a bounded recovery gap
while displaced assessment backlog (no alternative route) is pending;
holders past the horizon get one cooperative yield advisory. No forced
preemption: safety expiry and fencing remain the only involuntary ends.

## Consequences

- Concurrent engineering on one exclusive device becomes the norm where
  projects opt in: agents claim freely, serialize only on the device
  workload itself, and may acquire and release repeatedly per assignment.
- Submission with a live workload is structurally impossible for compliant
  agents (the gate refuses), and harmless for non-compliant ones: closing
  a window runs the restore hooks, a straggler workload makes them fail
  closed, quarantine fences the device, and #266's automatic re-
  verification frees it once the straggler exits. The platform does not
  track detached workload processes; the verified restore hook is the
  enforcement point.
- Window lifetime is durable: a runner restart leaves a live window
  untouched; a dead agent's window is force-closed when its lease is
  fenced, not before, so a slow start is never cut off.
- Waiting for a busy lane is a durable FIFO queue (#277 addendum):
  journal order decides acquisition, poll timing never does.
- The claim-time model is untouched for every project that does not set
  `window_scoped`; both models may coexist across resources in one fleet.
- Adoption is per project and per resource: a fleet enables
  `window_scoped = true` on its exclusive lane only after its own validation
  demonstration passes; deployment is coordinated separately. The platform
  carries no project or device-type assumptions.
