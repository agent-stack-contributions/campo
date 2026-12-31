# Recovery and review decisions

Paperclip can mark a recovery action resolved while still forbidding a retry. The
upstream recovery list looks for active or escalated records and keeps only workspace
repairs in its history. Campo also checks the issue's execution blocker when no stored
action is active. `GET /api/issues/:id/recovery-actions` then shows an action-backed
hold in `active` with `executionBlockerOnly: true` and `evidence.runId`. This is a
read-only view, not permission to retry. The limit router uses this projected hold to
block resume while ignoring it as a stored resolution target. Workspace repair history
keeps its original evidence.

If `POST /api/agents/:id/resume` returns `status: error`, follow `nextAction`: the board
should inspect the failure and use `POST /api/agents/:id/clear-error`. Resuming does not
clear an error.

A reviewer assigned to a Paperclip stage approves with `done` or requests changes with
`in_progress` and a reason. Close a finished standalone audit with `done` and its
findings. Use question cards only for a real decision or an action only a person can
take. A card is not a confirmation or a substitute for a valid `in_review` path. When
waiting on a person, follow the `campo-paperclip` REST instructions:
`paperclipAskUserQuestions` cannot restrict answers to people.
