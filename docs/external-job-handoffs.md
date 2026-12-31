# External job handoffs

Long-running builds and test suites can wait in a shared queue longer than one model
turn. Use external job handoffs so the assigned agent registers the job, ends its turn
without polling, and wakes once when the job completes.

## Register a job and yield

Register each detached job from the owning issue before you end the turn:

```text
POST /api/companies/{companyId}/issues/{issueId}/external-jobs
```

Send a stable `jobKey`, an `attempt`, an `externalRef` (such as pipeline and build
IDs), an optional `expectedReceipt`, and fallback bounds (`fallbackDelaySec` and
`fallbackDeadlineSec`). Paperclip checks that the caller belongs to the company and
that `ownerAgentId` matches the issue assignee. The response returns a one-time
`callbackToken` and `callbackPath`. Pass both to the external job as secrets, then end
the turn.

## Send the completion callback

When the external job finishes, post its outcome to `callbackPath` with the bearer
token:

```text
POST /api/external-job-callbacks/{handoffId}
Authorization: Bearer <callbackToken>
```

Set `outcome` to `succeeded`, `failed`, or `cancelled`, and attach a concise `receipt`
JSON object. Return partial evidence on failure (for example, snapshot counts or failing
check names) so the agent can act on the next turn without rerunning the build.

Paperclip stores a SHA-256 hash of each callback token and verifies it with a
constant-time check. Duplicate replays with the same outcome and receipt digest
deduplicate cleanly after the wake claims the handoff. If a previous wake failed or
waited behind an active hold (`wokeAt` stays null), an identical retry re-attempts the
wake.

## Coalescing and fallback polling

When two or more handoffs finish before the next turn starts, Paperclip combines their
pending receipts into one owner wake. Completing the last pending handoff clears a
handoff-owned fallback check. Existing non-handoff checks and active claims stay
untouched.

If the external callback never arrives, the fallback timer wakes the owner after
`fallbackDelaySec`. Don't launch the original command again because a callback is
missing. Record each check result with:

```text
POST /api/companies/{companyId}/issues/{issueId}/external-jobs/{handoffId}/poll-result
```

Unchanged polls back off exponentially up to `fallbackDeadlineSec` (within the caller
bound up to 3600 seconds). A new generation, changed digest, or terminal outcome resets
the backoff. Pass `wakeOnChange: false` on a terminal poll to record the result without
waking the owner; Paperclip marks that row so later replays deduplicate and later
handoffs skip it.

## Guards and cancellation

Paperclip keeps the parent issue lock ahead of handoff row locks across registration,
completion, polling, and cancellation to prevent deadlocks. Wakes stop when the issue
is terminal (`done` or `cancelled`), when the assignee changes, or when an active
recovery hold exists.

Cancel a pending handoff with:

```text
POST /api/companies/{companyId}/issues/{issueId}/external-jobs/{handoffId}/cancel
```

Cancelling an already cancelled handoff returns idempotently without logging a second
activity row. Cancelling a `completed`, `failed`, or `superseded` handoff returns HTTP
`409 Conflict`. Malformed `handoffId` values return HTTP `404`.

## Telemetry

`campo advisory telemetry --since ... --as-of ...` counts `external_job_wakes`
alongside `issue_monitor_due` starts and separates `changed_monitor_results` from
`unchanged_monitor_polls`. See [team throughput](advisory.md#team-throughput) for the
field rules.

## Azure Pipelines callback example

Copy [`examples/host/external-job-callback-azure-pipelines.yml`](../examples/host/external-job-callback-azure-pipelines.yml)
into a pipeline template to notify Paperclip at the end of a job, even when the job
fails or gets cancelled. Store `PAPERCLIP_CALLBACK_URL` and `PAPERCLIP_CALLBACK_TOKEN`
as secret pipeline variables so the token never appears in command lines or logs.
