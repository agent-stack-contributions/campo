# Recover host feedback drafts

Use these commands on the
[feedback bridge host](host-deployment.md#optional-platform-feedback-bridge). Set
`runtime` to the path to `feedback/runtime.json` under the host state directory. The
commands list IDs or change local records. They never send feedback to GitHub.

## Check an uncertain publication

After `outcome_unknown` or an interrupted publish, list the affected review IDs:

```sh
python -m control_plane.host.feedback review --runtime "$runtime" --status unknown
```

Set `id` to the affected review ID. Check the target repository, including closed
issues, against the private draft in `review/$id.json` beside `state.json`. If unsure,
leave the record alone. It blocks retries and counts against the UTC day of the attempt.
Don't rely on the draft file status: it can still say `queued` if publication stopped
after reserving quota.

If the issue exists, record its number (here, 42). This removes the private draft and
keeps the original quota charge and duplicate protection.

```sh
python -m control_plane.host.feedback resolve --runtime "$runtime" --review-id "$id" --issue-number 42 --confirm CONFIRM
```

Before you return the draft to the queue, verify that GitHub didn't create an issue.
Free a queue slot if necessary. Returning the draft releases its quota charge.
Publishing still requires a separate confirmed command.

```sh
python -m control_plane.host.feedback resolve --runtime "$runtime" --review-id "$id" --not-created --confirm CONFIRM
```

## Allow another report with a discarded title

Discarding a draft deletes its text but keeps its fingerprints indefinitely. This also
happens when publication finds an open duplicate. To accept a new report with the same
title, list discarded IDs, set `id` to the original review ID and clear that record.
This doesn't restore the old draft or bypass the open issue check.

```sh
python -m control_plane.host.feedback review --runtime "$runtime" --status discarded
python -m control_plane.host.feedback clear-discarded --runtime "$runtime" --review-id "$id" --confirm CONFIRM
```
