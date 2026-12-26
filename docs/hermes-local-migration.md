# Move from `hermes_local` to `hermes_gateway`

**SmartSeer deployment hold.** Don't deploy the Campo Paperclip image that refuses
`hermes_local` to the SmartSeer host yet. First, both of these must happen:

1. All nine identities, the three leads included, each finish a run on `hermes_gateway`
   on that host.
2. The `hermes_gateway` audit passes. It ran and **didn't** pass, because credential
   isolation failed.

Until then they keep their per-run gateway workaround. No Campo task deploys to their
host or asks them to upgrade. People follow this hold. This isn't a technical lock. The
owner alone can waive it.

## Status

In the Campo `reporting-line` Paperclip image built with this change, every
`hermes_local` run and connection test fails with `hermes_local_refused`. The Hermes
version makes no difference. Your agents keep failing until you move them.

## Why Campo refuses `hermes_local`

It always starts Hermes with `--yolo`, so commands run with no approval step. On a
shared gateway, a command could also hold the token of another run. Other Paperclip
images still allow `hermes_local`.

## Steps

1. Run a Hermes gateway for each identity, with its own profile and its own key.
2. In Paperclip, change the agent's adapter type to `hermes_gateway` and enter that
   gateway's address and key. Managed profiles use `"managedProfile": true`, as in
   [staffing](staffing.md#hire-request).
3. Run the connection test, then one task, before moving the next identity.

The audit found that `hermes_gateway` doesn't yet enforce a `read-only` or
`workspace-write` setting. Don't rely on it to limit a reviewer.
