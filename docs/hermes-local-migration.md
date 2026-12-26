# Move from hermes_local to hermes_gateway

**SmartSeer deployment hold.** The Campo Paperclip image that refuses hermes_local is
not deployed to the SmartSeer host until both of these are true:

1. All nine identities, the three leads included, have each completed a run on
   hermes_gateway on that host.
2. The hermes_gateway audit has passed. It has run and did **not** pass (credential
   isolation failed), so this condition is not met.

Until then they keep their per-run gateway workaround, and no Campo task deploys to
their host or asks them to upgrade. This is a hold people follow, not a technical
lock. Only the owner can waive it.

## Status

In Campo's `reporting-line` Paperclip image built with this change, every hermes_local run
and connection test fails with `hermes_local_refused`, whichever Hermes version you have.
Agents keep failing until you move them.

## Why hermes_local is refused

It always starts Hermes with `--yolo`, so commands run without approval. On a shared
gateway, a command could also hold another run's token. The refusal covers the
`reporting-line` Paperclip image only.

## Steps

1. Run a Hermes gateway for each identity, with its own profile and its own key.
2. In Paperclip, change the agent's adapter type to `hermes_gateway` and enter that
   gateway's address and key. Managed profiles use `"managedProfile": true`, as in
   [staffing](staffing.md#hire-request).
3. Run the connection test, then one task, before moving the next identity.

The audit found that hermes_gateway does not yet enforce a read-only or
workspace-write permission setting. Do not rely on it to restrict a reviewer.
