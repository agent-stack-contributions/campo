# Recovery and review decisions

Paperclip can mark a recovery action resolved while still forbidding a retry. The
upstream recovery list looks for active or escalated records and keeps only workspace
repairs in its history. Campo also checks the issue's execution blocker when no stored
action is active. `GET /api/issues/:id/recovery-actions` then shows an action-backed
hold in `active` with `executionBlockerOnly: true` and `evidence.runId`. This is a
read-only view, not permission to retry. Workspace repair history keeps its original
evidence.

## Provider-limit holds

After a provider limit resets, the router can release the hold that the stopped run left
behind. It reads the issue and its execution separately, and releases only when both
name the same run and show the same recovery action, with the same cause and status. If
a reply is missing, malformed or contradictory, the hold stays and the next pass checks
again.

Before a release, the router writes one comment that names the stopped run. The comment
stays even when the release fails, so a retry does not add another. When the reply to a
release is lost, the router reports `unknown:resolve-reply-lost`. The next pass reads
the hold again and repeats the release only if the hold is still there. When a reply
does not confirm the action, run and outcome that the router sent, it reports
`unknown:release-unconfirmed`.

Paperclip wakes the agent from the stored release. The router sends no resume request.

`held:settled-by-paperclip` means that Paperclip has already closed the recovery action
and forbids a retry. The router leaves that hold for the owner, who can record what the
stopped run did.

## Errors and reviews

If `POST /api/agents/:id/resume` returns `status: error`, follow `nextAction`: the board
should inspect the failure and use `POST /api/agents/:id/clear-error`. Resuming does not
clear an error.

A reviewer assigned to a Paperclip stage approves with `done` or requests changes with
`in_progress` and a reason. Close a finished standalone audit with `done` and its
findings. Use question cards only for a real decision or an action only a person can
take. A card is not a confirmation or a substitute for a valid `in_review` path. When
waiting on a person, follow the `campo-paperclip` REST instructions:
`paperclipAskUserQuestions` cannot restrict answers to people.
