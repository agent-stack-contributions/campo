# Move from `hermes_local` to `hermes_gateway`

This note is for older or external configurations that still set an agent's adapter type
to `hermes_local`.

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
