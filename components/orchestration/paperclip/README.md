# Paperclip orchestration component

Encapsulates the Paperclip orchestration integration for Campo.

- [Recovery and review](recovery.md): how to handle execution holds and review
  decisions.
- [`image/`](image/): Paperclip Dockerfiles and upstream patch overlays built via
  [`components/build/build.sh`](../../build/build.sh).
- [`deploy/`](deploy/): Compose template (`paperclip.compose.yml.j2`).
- [`cli/`](cli/): pinned Paperclip CLI package dependencies.
- [`reporting/`](reporting/): reporting-line Compose overlay, HAProxy config, and task
  helper staging script.
- [`backup/`](backup/): PostgreSQL backup and restore scripts for Paperclip state.

## When the gateway loses a run

The Hermes event buffer can expire while a run is still working. A missing stream,
socket failure or empty close slows reconnection (doubling up to 30 seconds), not status
polling. Only a nonempty data frame resets the delay and allows another stream warning.
Failed writes of status updates and stream warnings do not interrupt polling or
reconnection. Only the run status endpoint can confirm loss: three consecutive `unknown`
responses (timing depends on `pollIntervalMs`), or at least five consecutive HTTP 404
`run_not_found` responses spanning at least a minute. An intervening error or different
response breaks the streak. This gives a restarting gateway time to recover without
holding up a drain for the whole run timeout.

For `hermes_gateway_run_lost`, check the Hermes run ID and prior tool effects before
starting more work. Paperclip does not request a transient retry. An `unknown` turn
blocks later turns on that session. An authorized gateway operator must reconcile any
changes and acknowledge the lost turn through `POST /v1/runs/{id}/resolve-unknown`
before reusing the session. Campo does not do that automatically.

`image/paperclip-hermes-lost-run.patch` is a candidate for upstream Paperclip. In a
patched Paperclip checkout with dependencies built, set `CAMPO_REPLAY_VARIANT` to
`baseline`, `managed` or `reporting-line` (default). Only reporting-line includes the
cancellation overlay; the other two stop on timeout instead of reacting to the abort
signal. Run
`pnpm exec vitest run --testTimeout=60000 packages/adapters/hermes/src/gateway/server/lost.test.mjs`
for the HTTP replay and
`pnpm exec vitest run server/src/__tests__/heartbeat-retry-scheduling.test.ts -t 'releases a lost Hermes run'`
for the embedded Postgres drain and retry check.
