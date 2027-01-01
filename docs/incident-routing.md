# Route incident events

If you already run an alerting tool that groups alerts, sets silences, and tracks
actions, send its events straight into Paperclip. Use Paperclip's built-in Pipelines,
Cases, and Routines APIs instead of adding custom routing code to `control_plane/`.

Paperclip keeps the state, stage rules, single-owner lease, and wake schedule in one
place. The adapter sets the case title to the structured episode key and wraps raw alert
fields (including title and summary) as untrusted data. Agents never treat raw alert
messages as instructions or approval.

## Verified Paperclip rules

The example in [`examples/host/incident-routing/`](../examples/host/incident-routing/)
follows three rules checked in Paperclip's `pipelines.ts` and `routines.ts`:

1. **`requestKey` needs `parentCaseId`:** `POST /api/pipelines/{pipelineId}/cases`
   rejects `requestKey` on root cases with HTTP `422`. Leave `requestKey` off root
   incident cases and send a stable `caseKey` (`incident:<incident_key>:ep-<episode>`).
2. **Repeat root `caseKey` returns `created: false`:** Resending the same root `caseKey`
   doesn't update fields or move the stage. Send real updates with
   `PATCH /api/cases/{caseId}` (pass `expectedVersion` and `leaseToken`) and
   `POST /api/cases/{caseId}/transition`.
3. **Skip a second webhook routine:** In `routines.ts`, the fingerprint includes the
   payload, and HMAC checks run before `idempotencyKey`. Let stage entry fire the
   routine once instead of calling a separate webhook routine for the same event.

## Starter pipeline

The `incident-response` pipeline in `pipeline.json` uses four stages:

- `investigating`: Opens one root case per episode, takes a lease, and starts triage
  once on entry.
- `escalated`: Handles higher severity during an active incident without adding a second
  owner. If already escalated, call
  `POST /api/cases/{caseId}/automation/current-stage/rerun`.
- `verifying_recovery`: Holds recovery reports until health checks pass. A new firing
  here moves back to `investigating`, or directly to `escalated` if severity rose.
- `resolved`: Closes the episode once checks pass and frees the lease. A new firing in
  the same episode moves the case back to `investigating`.

## Live client limits

`GET /api/companies/{companyId}/pipelines` passed a non-mutating check on a live
Paperclip host, and `HttpPaperclipClient` runs against a local HTTP test double in
pytest. The write endpoints haven't run against a live Paperclip host yet. Keep two
design limits in mind before going live:

- **Lease tokens stay in memory:** `IncidentController` keeps `_leases` in RAM, so a
  controller restart drops them. Save lease tokens durably or recover leases on startup.
- **One bearer token binds one owner:** Paperclip's `POST /api/cases/{caseId}/claim`
  binds the lease to the caller's token and accepts `leaseSeconds` (default `3600`). Use
  one token per responder for real multi-owner handoff, and merge `action_receipts`
  inside `fields` so the next owner checks uncertain writes before retrying them.

Keep one `communication_owner`, and link code fixes with
`POST /api/cases/{caseId}/issue-links` (`role: "work"`).

## Test a replay offline

Run the sample replay without network calls, live actions, or alerts:

```sh
python3 examples/host/incident-routing/controller.py \
  --dry-run \
  --events examples/host/incident-routing/sample-events.json
```

See the [example README](../examples/host/incident-routing/README.md) for the replay
steps and live setup notes.

## When to add a separate tool

You don't need an extra tool when Paperclip pipelines and ready pools cover the job. If
future workflows need email triage or multi-app connectors, add an optional tool under
`components/automation/<provider>/` instead of writing custom glue in `control_plane/`.
