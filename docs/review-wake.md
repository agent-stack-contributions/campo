# Wake the reviewer on every new commit

When an author pushes to a pull request, nobody tells the reviewer. A review of an older
commit no longer counts, because Forgejo marks it stale when the head moves. This check
reads one repository's open pull requests and drives each one to its next action in
Paperclip: a review task for the new head, the author woken when a reviewer requests
changes, or the lead woken when an approved head may land.

This check never approves, never merges and never writes a branch. Landing is
`campo-merge`'s job, behind the owner's opt-in (CAM-79).

## The state machine

Campo computes the state for one pull request from its number and current head commit. A
review verdict counts while live: `APPROVED` or `REQUEST_CHANGES`, from someone other
than the author, not dismissed, not stale, and on that exact commit. Each reviewer's
latest live verdict wins.

| State               | When                                                        | What the check does                                                          |
| ------------------- | ----------------------------------------------------------- | ---------------------------------------------------------------------------- |
| `draft`             | the pull request has the draft flag set                     | nothing                                                                      |
| `needs-review`      | no live verdict                                             | opens the review task for the head, assigned to the routed reviewer          |
| `changes-requested` | a live request for changes                                  | assigns the tracker to the author's agent and names the review that asked    |
| `stale-approval`    | an approval exists, but on an older commit                  | same as `needs-review` (routed via requested reviewer, pool, then default)   |
| `approved`          | a live approval and no live request for changes             | opens the land task for the lead, pinned to the head; `campo/check` gates it |
| `stalled`           | any of the above with no Forgejo activity for `--sla-hours` | nudges once; at twice the SLA it escalates to the lead once                  |

Routing order is the agent Forgejo lists as a requested reviewer (`pc-` plus the agent's
UUID, which is what a CODEOWNERS request looks like), then the configured pool, then the
default reviewer. Campo skips the author. If nobody remains except the author, the check
reports the head as failed instead of looping.

Keys are per head: the review task is `PR-<number>@<sha>`, the land task is
`PR-<number>@<sha>:land`, and the tracker is `PR-<number>`. Campo creates each one
through an idempotency key, so running the check twice returns the same issues. Campo
closes any previous task for an older commit as superseded and keeps its history.

## Coalescing

Every comment carries a marker naming the task and the transition, in the shape
`<!-- campo:review-wake:PR-<number>@<sha>:<purpose> -->`. The check reads the issue's
comments before writing: a marker already there never posts again. Paperclip's own
comment dedupe compares whole bodies, so the marker is what makes a second run against
the same facts silent. An issue whose state and assignee already match the target gets
no write at all.

## Run it

```sh
CAMPO_FORGEJO_TOKEN=... PAPERCLIP_API_KEY=... PAPERCLIP_API_URL=... \
  python -m campo_app.review_wake.reconcile \
  --forgejo http://forgejo:3000 --repository campo-team/campo \
  --company <company-id> --project <project-id> --reviewer <agent-id> \
  --lead <agent-id> --pool <agent-id,agent-id> --sla-hours 24
```

`--forgejo` must be the bare origin: the HTTP client refuses every redirect, so it never
forwards a token to another host. The Forgejo token needs read access to code and pull
requests; the Paperclip key must be able to create and update issues in the project.
Both come from the environment, so they stay out of the command line. The output maps
every head to the action taken for it, and the exit code is 1 when any head failed.

## Where it runs

The sandbox installs it as a guest `oneshot` service and timer,
`campo-delivery-reconcile.service` and `campo-delivery-reconcile.timer`
(`OnUnitActiveSec=2min`, `RandomizedDelaySec=20s`, `Persistent=true`). `Type=oneshot` is
what stops two runs overlapping: the timer skips an activation while the previous one is
still going. Configure it in the sandbox YAML:

```yaml
delivery:
  reviewer: <agent-id> # the agent woken when the head needs a review
  lead: <agent-id> # the agent handed an approved head; defaults to the project lead
  stall_after: 24 # hours of silence before the first chase
  token_file: ../secrets/forgejo-read.token # read-scoped Forgejo credential
  enabled: true # false stops and removes the timer on the next apply
```

The service doesn't borrow an agent's run key: it acts as its own `process` agent,
"Campo Delivery Service," which never wakes on assignment. Its Paperclip key and the
Forgejo token live in one mode-600 environment file in the guest's private directory,
because a unit's `ExecStart` is world-readable while its `EnvironmentFile` need not be.
`enabled: false` (or an apply with no `delivery:` block) stops the timer and removes
both unit files, so a later apply can't resurrect them.

## The review stage

Paperclip refuses `PATCH` to `in_review` with
`422 No eligible review participant is configured` until the issue names who may review
it, and it has no project-level or company-level default. So every issue the check
creates carries `reviewPolicy: not_creator` and an `executionPolicy` review stage naming
the head's reviewer, and every Campo creation path uses the same helper
(`campo_app.review_wake/policy.py`). The backfill stamps open issues created before that
rule at the start of each run; it skips its own `PR-` issues, and an issue already
assigned to the reviewer gets the lead instead, because a stage participant may not be
the issue's own assignee.
