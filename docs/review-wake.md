# Wake the reviewer on every new commit

When an author pushes to a pull request, nobody tells the reviewer. A review of an older
commit no longer counts, because Forgejo marks it stale when the head moves. This check
opens a Paperclip task for the reviewer at the exact new head.

## What it does

`python -m campo_app.review_wake.reconcile` reads each open pull request in one
repository. It skips a pull request when an approval or a request for changes, from
someone other than the author, covers its current head. A comment isn't a verdict, so
the author replying on a review thread never silences the wake-up. The review must not
be stale or dismissed. A `PENDING` draft doesn't count, because nobody sent it. For
every other head it creates one task in the project with the reviewer set as assignee,
preventing Paperclip from answering 422 on `in_review`.

- The task's idempotency key is `PR-<number>@<sha>`. Running the check again returns the
  same task and never adds a second one.
- The check reopens a closed task when its head still has no review.
- A pull request that names a managed agent's account (`pc-` and the agent's UUID) as
  requested reviewer goes to that agent. Others go to the default reviewer.
- A push creates a new key, so it creates a new task. The task for the older commit
  stays as history. Close it when you see it.

The check keeps no state, so a schedule, a lead's heartbeat or a later Forgejo webhook
can all run it. A webhook makes the check run sooner, nothing more. Don't rely on one
alone, because a delivery lost during a restart is never retried. Don't use a Hermes
webhook either, because it wakes an agent without a task.

## Run it

```sh
CAMPO_FORGEJO_TOKEN=... PAPERCLIP_API_KEY=... PAPERCLIP_API_URL=... \
  python -m campo_app.review_wake.reconcile \
  --forgejo http://forgejo:3000 --repository campo-team/campo \
  --company <company-id> --project <project-id> --reviewer <agent-id>
```

The Forgejo token needs read access to code and pull requests. The Paperclip key must be
able to create and update issues in the project. Both come from the environment, so they
stay out of the command line. The output lists each head it opened or reopened.

Schedule it as often as the longest wait you accept for a reviewer. Every new head gets
its task within one interval.

## Where it runs

A Paperclip routine runs as an agent, so the agent's profile holds the Forgejo token.
The lead's profile already has one from the Forgejo access plugin. Run the command from
the lead's heartbeat or from a routine assigned to the lead. This needs no new secret
store. A routine that holds a read token of its own is a later change.
