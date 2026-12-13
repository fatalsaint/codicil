# Deploying the read-only query socket

If a watchdog or worker needs to check whether a device is safe to use, give it a query path rather than access to the controller's files. This guide assumes Linux and distinct OS accounts for the controller and query clients. The socket grants no access to mutation commands. It does not change which account launches a worker or provide a sandbox.

## Keep controller state private

Run the controller, trusted hooks, and query server under the controller account. Keep the journal, policies, hook configuration, and signing key in controller-owned locations that workers cannot write. Keep `.codic/state/` private to the controller, with directory mode `0700`, and keep `state/handoff.key` at `0600`. `codic init` does not provision separate accounts or set all deployment permissions for you. Don't run a second controller against the same state.

Put the socket in a dedicated runtime directory owned by the controller. Grant your query group permission to traverse the directory and connect to the socket, but not to replace any files there. All parent directories must permit traversal for that group. `--group-readable` sets socket mode `0660`; it does not select the group. Arrange for the runtime directory to pass the intended group to new entries, or set the socket ACL after it appears. Verify access as the actual query client, not just as the controller.

## Start the responder

Run this as the controller account after provisioning the socket directory:

```sh
codic --codic /srv/project/.codic serve \
  --socket /run/codicil/project.sock --group-readable
```

The [systemd user service template](codicil-serve@.service) and [Podman Quadlet example](codicil-serve.container) are starting points. Adapt the executable, project path, socket location, and group or ACL to your installation. A controller's private `$XDG_RUNTIME_DIR` usually isn't traversable by other users. Choose a dedicated shared directory for cross-account access rather than making the entire runtime directory public. If you use the systemd template, derive the instance name with `systemd-escape --path /srv/project` and check the socket exists before applying an ACL. A failing `ExecStartPost` fails the unit. In a container, check how UID and GID mappings affect access to the mounted paths.

## Ask whether a resource admits work

From the controller account, you can query the journal directly:

```sh
codic --codic /srv/project/.codic query admission gpu0 --admit
```

Exit `0` means the ledger permits admission, `1` means it denies admission, and `2` means the result is unknown. This is a status check, not a reservation. On an unknown result, keep the fence in place.

A worker without journal access uses the Unix socket instead. Send one newline-terminated JSON request per connection. For example, with `socat` installed:

```sh
printf '%s\n' '{"cmd":"admission","resource":"gpu0"}' |
  socat -T 8 - UNIX-CONNECT:/run/codicil/project.sock
```

Only treat `ok: true` with `admission.admit: true` as permission to proceed. A timeout, missing socket, invalid reply, or `ok: false` is unknown. Other read-only requests are `ping`, `resources`, `ticket` with `id`, and `handoff` with `payload` and `sig`. Replies identify the connecting UID in `peer_uid` when the server can read it from the kernel.

## Verify hook inputs

Pre-exec hooks can verify the signed handoff with `codic handoff verify "$CODIC_HANDOFF" --sig "$CODIC_HANDOFF_SIG"` under the controller account. A remote consumer can use an authorized query path to verify without copying the key. Verification checks the signature and current lease epoch; it is not an admission decision. See the [hook input reference](../docs/configuration.md#hook-inputs-and-the-authenticated-handoff) for fields and rejection reasons. Do not require verification to run restoration or health checks.

Before relying on this setup, check from the worker account that it can query the socket but cannot read the key or modify controller state. Stop the responder and verify that your client treats the unavailable query as unknown.
