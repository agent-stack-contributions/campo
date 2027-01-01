# Incident routing example

This folder shows how an existing alerting or operations controller can send incident
events into Paperclip's built-in Pipelines, Cases, and Routines APIs without building
custom deduplication logic in Campo or running a second webhook routine for the same
event.

## Files

- `pipeline.json`: Starter pipeline definition (`incident-response`) with enforced
  transitions (`investigating`, `escalated`, `verifying_recovery`, and `resolved`).
- `controller.py`: Minimal standard-library adapter with HMAC signature verification,
  untrusted-evidence wrapping, single-owner lease handling, and action-receipt
  preservation across handoffs.
- `sample-events.json`: Replay sequence covering an initial firing, a duplicate
  delivery, a severity increase while active (including prompt-injection text treated as
  data), a delayed old firing, a worker outage handoff with a linked engineering fix
  issue, a verified recovery, and a recurrence.

## Run the offline replay

Run the replay with zero network calls, live actions, or notifications:

```sh
python3 examples/host/incident-routing/controller.py \
  --dry-run \
  --events examples/host/incident-routing/sample-events.json
```

Confirm that:

- Only the initial firing (`evt-001`), severity escalation (`evt-002`), and recurrence
  (`evt-005-recurrence`) wake an agent.
- The duplicate (`evt-001`), delayed old firing (`evt-000-delayed`), handoff, and
  recovery events keep zero extra wakes.
- The `communication_owner` stays `on-call-lead`, `action_receipts` keeps both
  `rcpt-page-1` and `rcpt-restart-2`, and `issue-fix-checkout-retry` is linked once with
  role `work`.

## Use against a live Paperclip host

The live write client (`HttpPaperclipClient`) hasn't run end-to-end against a live
Paperclip host yet; only read-only `GET /api/companies/<companyId>/pipelines` was
checked live. Persist lease tokens outside memory before production use because
`IncidentController` keeps `_leases` in RAM only, and use one bearer token per responder
so Paperclip binds each lease to that responder.

1. Create the pipeline with `POST /api/companies/<companyId>/pipelines` using the
   `pipeline` object in `pipeline.json` after replacing the placeholder `routineId` and
   `assigneeAgentId` values.
2. Register the allowed stage transitions with
   `PUT /api/pipelines/<pipelineId>/transitions` using the `transitions` array.
3. Wrap `HttpPaperclipClient` in your controller's webhook handler with an `https://`
   URL (plain `http://` is allowed only for loopback hosts) after verifying the caller
   signature with `verify_signature(...)`.
4. Let stage entry trigger the routine automation once; do not fire a separate
   independent webhook routine for the same alert event.

See [Route incident events](../../../docs/incident-routing.md) for the full design and
verified Paperclip API behavior.
