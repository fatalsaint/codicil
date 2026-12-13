# Controller identity split for Codicil state (#248)

Mode 0600 does not isolate processes that share a UID. When ordinary
worker sessions run under the same account as the controller, they can
read and write the journal, the resource ledger, the hook configuration,
and the handoff key. This directory carries the supported deployment
shape: authorization state moves under a distinct controller identity,
and workers get a query path that reports state but cannot change it.

## Ownership model

| Path | Owner | Mode | Workers |
|---|---|---|---|
| `.codic/` config (capacity/policy/laws) | controller user | 0640 group `codic-q` | read via group |
| `.codic/state/events/` (journal) | controller user | 0700/0600 | no access |
| `.codic/state/handoff.key` | controller user | 0600 | no access |
| query socket (`codic serve`) | controller user | 0660 + ACL | connect only |

`codic init`/`ensure()` creates state at default modes; provisioning
applies the table (`chown -R codic:codic-q .codic && chmod 700
.codic/state && chmod 600 .codic/state/handoff.key .codic/state/events/*`
on first deploy, systemd `UMask=0027` for new files). The socket's group
ACL is set by the unit's `ExecStartPost` setfacl.

Workers keep their own identities; they never need journal access. Every
fleet script that currently shells into `.codic` state to answer
"may I restore?" switches to the socket or `codic query admission`.

## systemd user service (per-controller instance)

`codicil-serve@.service` - instantiate with the project root:

```
systemctl --user enable --now codicil-serve@/home/codic/ninox.service
```

Run the controller (runner) itself the same way under the same user;
workers connect to `$XDG_RUNTIME_DIR/codicil-<project>.sock`.

## Podman quadlet

`codicil-serve.container` runs the responder in a quadlet that bind
mounts only what a read-only query needs (the project's `.codic` dir),
with the socket published into a group-readable location on the host.
Drop-in credentials (`podman generate systemd --new` or the quadlet
`.container` file) keep the key inside the container's storage.

## Verification checklist (fleet wiring)

1. `ls -l` shows journal and `handoff.key` owned by the controller UID,
   not the worker UID.
2. As a worker: `codic query admission <lane> --admit` succeeds over the
   socket or fails closed - it never returns a permissive default when
   the controller is down.
3. As a worker: attempts to open `state/events/*` for write fail EACCES.
4. A captured old handoff verifies `stale-epoch` after the lane's lease
   turns over (`codic handoff verify`).

## Limits stated plainly

The socket authenticates *which UID* asked (SO_PEERCRED is recorded in
every reply) and grants read-only visibility; it does not authorize
mutations for anyone - mutations remain the runner's job. A worker who
compromises the controller user itself is out of scope (that is hostile
code, explicitly excluded by the issue).
