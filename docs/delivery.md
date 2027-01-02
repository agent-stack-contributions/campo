# Wake the reviewer on every new commit

When an author pushes to a pull request, nobody tells the reviewer. A review of an older
commit no longer counts, because Forgejo marks it stale when the head moves. This check
reads one repository's open pull requests and drives each one to its next action in
Paperclip: a review task for the new head, the author woken when a reviewer requests
changes, or the tracker updated to say who lands an approved head.

This check never approves, never merges, and never writes a branch. Landing is the
owner's choice of export or `campo-merge` on Forgejo. GitHub enforces its own merge
rules.

## Review and merge on GitHub

The host runs the same command with `--git-provider github`. It reads pull requests,
reviews, and checks and writes to Paperclip, never to GitHub. It ignores sandbox landing
options. An `approved` result records a review of this commit, not permission to merge.
Campo recognizes `campo/check` and `campo/docs` for failure routing. Other job names and
checks missing from the workflow fallback still need verification on GitHub.

Use a separate reviewer profile with its own repository-scoped identity. Limit access to
the permissions needed to read the change and submit reviews. Never share the author's
token. Compare the full commit in the task with the head on GitHub before using
`gh pr review NUMBER --repo OWNER/REPO --approve` or requesting changes. If the head
moves, review again. A peer can't replace the code owner's review.

The repository owner must confirm the protected branch requires pull requests, current
code-owner approval (`* @owner`), dismissal of stale approvals, and required checks from
trusted sources, without a bypass for the automation. The owner decides which checks to
require and whether to require two approvals so the owner needs a peer vote. Don't
narrow CODEOWNERS or rely on a workflow alone to enforce ownership.

Live verification remains with the repository owner. In a disposable protected
repository, confirm that GitHub refuses a green but unapproved pull request, a peer
approval without the owner, and an approved pull request with a failing required check.
Confirm a new push invalidates approval and GitHub requires both approval and passing
checks to merge. Verify reviewer access and automatic merges under the same rules. The
offline tests verify what Campo does, not server settings or how GitHub enforces them.

## The state machine

Campo computes the state for one pull request from its number and current head commit. A
review verdict counts while live: `APPROVED` or `REQUEST_CHANGES`, from someone other
than the author, not dismissed, not stale, and on that exact commit. Each reviewer's
latest live verdict wins.

If checks pass on the same commit after an agent requests changes, Campo asks that
reviewer to look again once per review. This includes results recorded in the same
second as the review. Forgejo doesn't say whether the reviewer had other concerns. The
request still blocks landing until the reviewer resolves it. Campo notifies the author
and leaves completed reminders closed.

| State               | When                                                                                    | What the check does                                                                   |
| ------------------- | --------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| `draft`             | the pull request has the draft flag set                                                 | nothing                                                                               |
| `needs-review`      | no live verdict                                                                         | opens the review task for the head, assigned to the routed reviewer                   |
| `changes-requested` | a live request for changes                                                              | assigns the tracker to the author's agent and names the review that asked             |
| `stale-approval`    | an approval exists, but on an older commit                                              | same as `needs-review` (routed via requested reviewer, pool, then default)            |
| `checks-pending`    | no live verdict and CI is still running on the head                                     | waits without opening a review task until checks settle                               |
| `check-failed`      | `campo/check` or `campo/docs` failed on the head                                        | assigns the tracker to the author without opening a review task                       |
| `review-escalated`  | distinct change-request rounds hit `--max-review-rounds` (incl. dismissed prior rounds) | pauses ping-pong and assigns the tracker to the lead once (default `4`; `0` disables) |
| `approved`          | a live approval and no live request for changes                                         | opens the land task for the lead, pinned to the head; `campo/check` gates it          |
| `stalled`           | any of the above with no Git host activity for `--sla-hours`                            | nudges once; at twice the SLA it escalates to the lead once                           |

If a reviewer closes a task without a verdict, Campo reopens it once for that reviewer
on that commit. This also applies to a requested reviewer whose review still blocks an
approved pull request. A comment alone isn't a verdict. A new draft review allows one
guidance retry. If the task closes again in the same state, Campo leaves it closed and
tells the lead once on the tracker. The usual reminders for inactivity still apply. A
different reviewer gets their own retry, and a new commit gets a new task.

Reviewers come from one routing pool, `delivery.reviewer_pool` (a role such as `qa`),
read through the same membership and availability module as the router: a cooling quota
group takes its agents out of the pool without persisting state. The order picks the
agent Forgejo lists as a requested reviewer (`pc-` plus the agent's UUID, which is what
a CODEOWNERS request looks like) while available, then the pool's best available member
(fewest open tickets, then the most junior). Campo always skips the author, with no
agent-ID list and no default reviewer.

Campo wakes nobody while their quota group is cooling:

- every eligible reviewer cooling: the head waits, with one comment per head naming who
  Campo skipped and why. The first pass after a reset opens the review task;
- the author cooling on a `changes-requested` or `check-failed` head: the head waits
  (one comment) and the fix stays with that identity, never handed to someone else;
- no one except the author left in the pool: the check reports the head as failed
  instead of looping.

A pass that can't read availability reports `failed` and wakes nobody. Delivery sync
needs `--routing`, so it requires a sandbox or connected host with routing enabled.

Keys are per head: the review task is `PR-<number>@<sha>`, the land task is
`PR-<number>@<sha>:land`, and the tracker is `PR-<number>`. Campo creates each one
through an idempotency key, so running the check twice returns the same issues. Campo
closes any previous task for an older commit as superseded and keeps its history.

## Coalescing

Every comment carries a marker naming the task and the transition, in the shape
`<!-- campo:delivery:PR-<number>@<sha>:<purpose> -->`. The check reads the issue's
comments before writing: a marker already there never posts again. Paperclip's own
comment dedupe compares whole bodies, so the marker is what makes a second run against
the same facts silent. An issue whose state and assignee already match the target gets
no write at all.

## Run it

```sh
CAMPO_GIT_TOKEN=... PAPERCLIP_API_KEY=... PAPERCLIP_API_URL=... \
  python -m control_plane.delivery.reconcile \
  --git-provider forgejo --git-url http://forgejo:3000 --repository campo-team/campo \
  --company-id <company-id> --project-id <project-id> --reviewer-pool qa \
  --routing <routing.json> --lead <agent-id> --sla-hours 24
```

`--git-url` must be the bare origin: the HTTP client refuses every redirect, so it never
forwards a token to another host. Read the Git host token from `CAMPO_GIT_TOKEN` (or
`--git-token-file`, falling back to `CAMPO_FORGEJO_TOKEN` or `GITHUB_TOKEN`) with read
access to code and pull requests; the Paperclip key must be able to create and update
issues in the project. Credentials stay in private files or the environment, out of the
command line. The output maps every commit head to the action taken for it, and the exit
code is 1 when any head failed.

## Where it runs

The sandbox installs it as a guest `oneshot` service and timer,
`campo-delivery-reconcile.service` and `campo-delivery-reconcile.timer`
(`OnActiveSec=2min`, `OnUnitActiveSec=2min`, `RandomizedDelaySec=20s`). `Type=oneshot`
is what stops two runs overlapping: the timer skips an activation while the previous one
is still going. `campo sandbox apply` stops the timer while it changes the sandbox and
starts it at the end, so agents get no new work halfway through. Configure it in the
sandbox YAML:

```yaml
delivery:
  reviewer_pool: qa # the routing pool whose available members review heads
  lead: <agent-id> # the agent handed an approved head; defaults to the project lead
  sla_hours: 24 # hours of silence before the first chase
  token_file: ../secrets/forgejo-read.token # read-scoped Git host credential
  enabled: true # false stops and removes the timer on the next apply
```

The service doesn't borrow an agent's run key: it acts as its own `process` agent,
"Campo Delivery Service," which never wakes on assignment. Its Paperclip key and the
Forgejo token live in one mode-600 environment file in the guest's private directory,
because a unit's `ExecStart` is world-readable while its `EnvironmentFile` need not be.
`enabled: false` (or an apply with no `delivery:` block) stops the timer and removes
both unit files, so a later apply can't resurrect them.

## Set review depth in the task brief

Before review starts, add a line such as `review depth: exploratory` to the task brief.
Use `production` if the line is absent. Apply the same guidance to pull requests and to
work without one, such as a research spike or verification task.

- `exploratory` (at most 2 rounds): limit blockers to findings that change the
  conclusion, affect correctness on real data, or change the direction the team should
  take.
- `prototype` (at most 2 rounds): limit blockers to reproducible faults in the main user
  or data flow.
- `production` (4 rounds by default): apply the full review checklist and follow the
  repository's configured review limit.

Security, data loss and permission findings always block. No depth waives a required
approval. Record unresolved minor findings under **Known limitations** in the task
result instead of starting another round.

Count each review pass that requests changes as one round, not one per finding. Report
all blockers together. Two rounds let the reviewer flag problems and check fixes without
polishing a disposable result. At the cap, stop before opening another review task. The
author or reviewer should summarize what remains and ask the Lead to accept as-is if no
blockers remain, allow one targeted follow-up, or raise the review bar. The cap never
turns a blocker into approval.

The author and reviewer track these limits. Delivery sync ignores the brief. Its
`--max-review-rounds` setting applies to pull requests, not to other work.

## The review stage

Paperclip refuses `PATCH` to `in_review` with
`422 No eligible review participant is configured` until the issue names who may review
it, and it has no project-level or company-level default. So every issue the check
creates carries `reviewPolicy: not_creator` and an `executionPolicy` review stage naming
the head's reviewer, and every Campo creation path uses the same helper
(`control_plane/delivery/policy.py`). The backfill checks open issues at the start of
each run and stamps the ones that lack a usable stage. It skips its own delivery
trackers and review tasks (Paperclip drops `idempotencyKey` from issue list responses
and truncates long descriptions, so Campo recognizes them by the tracker description
prefix, the exact description opening `board.provide` and `provide_requested` write for
each review task, or a `Review PR` title under a tracker) and issues already in review.
Any other task under a tracker gets a review stage like ordinary work. The same
recognition picks the primary review task and a requested reviewer's extra task when
nudging or closing a head. An issue already assigned to the reviewer gets the lead
instead, because a stage participant may not be the issue's own assignee.

Backfill also skips red-main pauses. It reads each candidate again and leaves closed
issues and pending stages alone. Paperclip checks `expectedExecutionPolicy` against the
last read and rejects a change that would move the issue or its owner. The check rejects
fields outside the policy pair, so delivery sends `reviewPolicy` in a separate request.

Delivery checks live runs on the issue before each policy change, reassignment,
reopening or close. The company snapshot can miss recent starts and stops at 50 rows.
Running turns and failed reads block the write. Queued and starting turns get 30 seconds
from creation: 98% of sampled starts fit this window, and a stuck queue must not hold a
handoff forever. A run can still start between the read and PATCH. Each deferral names
the issue, action and reason on stderr. Each reconcile and merge pass logs
`deferred_writes`.

Paperclip owns an active review handoff. If the reviewer has paused or terminated status
or a cooldown, delivery clears `executionPolicy` to `null` first and then moves the task
to `todo` for the new reviewer, because clearing policy in a single `in_review` write
bounces back to `in_progress` on the previous assignee and drops the reassignment.
Clearing the stage lets the new reviewer close the task directly without bouncing into a
self-review stage. Unknown availability leaves the stage alone.

To close a tracker, review task or red-main pause, delivery reads it again and sends
`done` alone for `in_review`. Otherwise it clears the stage in the same write so
Paperclip can't hand the issue to a former reviewer on the way to closing it. A busy
task stays open without failing the merge pass. Delivery reports other errors and keeps
closing sibling tasks. Later enabled passes look for open trackers and review tasks,
including children of closed trackers. A retry requires both a `campo-merge` landing on
the tracker and confirmation from Forgejo that the same head merged. Ordinary work keeps
its review stages. When a person merges a pull request instead, someone still has to
close its tracker.

## Router phase

The delivery timer runs the router before pull-request review sync, in the same
`oneshot` run. The router stays off unless the config turns `routing:` on; apply then
stages the block as `routing.json` beside the service environment (mode 0600, no
secrets) and the unit gains `--routing <file>`. Turning routing off removes the file and
the flag.

Each pass reads agents, heartbeat runs and open tickets, then handles every `todo`
ticket that has one `pool:<name>` label (a `tier:<level>` label raises the required
seniority). It records a `campo:routing-intent` comment with the target and previous
agent IDs. It then updates `assigneeAgentId` and writes a
`campo:routing:<ticket>:<identity>:<n>` comment with the ranking and skipped-member
reasons. When stored markers are readable, a later pass reconciles a missing intent,
PATCH, or final-comment response without repeating a stored write; an abort marker
cancels an intent awaiting a completed PATCH.

If the process stops after the intent but before the PATCH, or a PATCH or abort write
fails, a later pass reads Paperclip activity. When the intent's comment activity is
present and no assignment decision follows it, Campo can finish the same intent or
cancel it and route to an eligible member. A later transition involving the target is
evidence of a landing or restoration, so Campo leaves the current assignment unchanged
instead of retrying the assignment. Release and checkout rows count as assignment
decisions too, even when their detail fields differ from an assignee PATCH.

If the recorded previous owner still holds the ticket and is available again, Campo
writes the abort marker and leaves the ticket. If a stored standby target has a primary
member available again, Campo cancels that intent and ranks the pool afresh instead of
replaying the handoff. If activity is missing, truncated, or inconclusive, Campo posts
one `recovery-uncertain` comment and leaves the assignee unchanged for manual
reconciliation. A person clears that report by inspecting the activity and writing the
matching HTML comment marker:

- When the PATCH didn't land:
  `<!-- campo:routing-abort:<ticket>:<seq>:<target-agent-id> -->`
- When the PATCH did land: `<!-- campo:routing:<ticket>:<identity>:<seq> -->`

Notice that the sequence number and target appear in opposite order in those two
markers. Assigning an owner alone doesn't resolve inconclusive evidence. A later human
assignment, including a later assignment of the target after another owner, stays
unchanged; Campo doesn't treat it as the router's PATCH.

Live activity sample (agent key; no writes):

- Assignee update: `action=issue.updated`; `details.changes.assigneeAgentId.from` and
  `details.changes.assigneeAgentId.to`.
- Intent comment: `action=issue.comment_added`; `details.commentId`.
- Release: `action=issue.released`; `details.status` and `details._previous.status`.
- Checkout: `action=issue.checked_out`; `details.agentId`.

Paperclip has no expected-assignee precondition here, so a human change after the last
fresh read can race the PATCH; the router preserves the resulting ambiguity instead of
claiming atomicity.

- No available member: one waiting comment, never retried. After `escalate_after_hours`,
  the ticket goes to the Lead once. The Lead escalation PATCH/comment pair is outside
  intent recovery. If the escalation comment write fails, the router can repeat the same
  PATCH or leave the note missing.
- A ticket the router assigned moves again while in `todo` if its last final marker
  names its current identity (legacy agent-ID markers also work), no run of it has
  started (a provider-limit failure doesn't count), and that member is now unavailable.
- Campo leaves alone a ticket without a pool label, a direct assignment, a reassignment
  after the marker, or a manual removal of the assignee after a final marker.
- It never sets `assigneeAdapterOverrides` or changes a model or profile. Campo reports
  any router failure under `routing`, and pull-request delivery sync still runs.

## Merged work not yet deployed

Merging doesn't deploy code. `control_plane/delivery/undeployed.py` gives an inventory
that never changes state. Run it with:

```sh
python -m control_plane.delivery.undeployed --repo . \
    --target tenant-a=<running-ref> [--release tenant-a=<release-sha>] \
    [--targets-json ...] [--commits-json ...]
```

The tool reads merged commits and ancestry from git. It compares each target's running
artifact with release artifacts and reviewed source. It groups pending work by owner and
target. It shows age and unresolved gates.

The tool flags bundled risk. Risk shows up when work has more than one owner. Risk also
shows up when a shared, config, or migration change rides with other work. The tool
labels intentional pins and staged rollouts. Forgotten work needs pending work at least
one day old with no unresolved gates.

Unknown provenance, missing ancestry, commits without a SHA, and unknown effects show up
as unknown. The tool never assumes a clean state. The tool splits pending work into
released-but-not-running and merged-but-unreleased when release ancestry holds. With no
release, or an unresolvable release, release state shows as unknown. The tool makes no
split guess.

An unreadable git log makes every target unknown-provenance. The tool lists running or
release artifacts with commits outside the reviewed branch as unreviewed.

Merge commits don't count as work. The tool credits each pending commit to its author.
Age comes from the merge that put the commit on the branch.

A previous impact assessment goes stale when the candidate changes. The candidate
includes target, running ref, release SHA, pending commits, owners, effects, gates, and
unreviewed commits. Feed a prior `--format json` report back with
`--previous-assessment-json`. The tool rejects unknown input.

Targets with overlapping pending sets converge on one canonical owner. The tool never
picks the unknown owner. Inventory never triggers a deployment.

The operator does work by hand. The operator states each target's running and release
refs. No Campo source records those refs per target. The operator supplies holds, gates,
and owner and effect overlays. Git alone can't show intent or approval state. The tool
reports those gaps as unknown.

## Share validation environments

Before adding a blocker, ask which operation would disrupt a check. Sharing a service
alone is no reason to block a whole issue. Sequence overlapping edits. If a database
reset needs exclusive access, wait for tests that use that database to finish. Keep
independent preparation, publication, review and CI moving. The usual environment
permissions, reviews and deployment gates still apply.

If a measurement needs an exact build, name the build and explain what must stay in
place and why. Tell the team to proceed as soon as you record the result. One compatible
deployed build can supply evidence for two or more issues. Record the build and the
relevant result on each issue.

For example, one change fixes a search filter and another fixes the result count. A
third issue needs a startup time for build A. Its owner asks the team to keep A in place
until the owner records the time. The deployment that would replace A waits, but both
fixes go through review and CI. Once the owner records the time and lifts the hold, an
authorized operator can deploy build B with both fixes. One search on B can verify both
the filtered rows and the count.

For long-running detached builds or test suites, register a one-time callback instead of
polling inside a model turn. See [external job handoffs](external-job-handoffs.md).

## Check a release after users see it

A merge doesn't grant permission to deploy. The optional Python interface in
`control_plane.delivery.releases` connects a site's existing release tool to a separate
timer. The pull request timer doesn't run this check. Campo doesn't install a production
release tool or grant it credentials.

Define a class that follows `Site` in trusted operator code, outside the build checkout.
Give the worker a private, persistent local directory per target. Use one host and keep
the SQLite database there across upgrades. Don't remove old rows: they prevent a late
callback from deploying a failed artifact again.

```python
from pathlib import Path
from control_plane.delivery.releases import Candidate, Monitor, Plan

# site is the operator's adapter for this target.
monitor = Monitor(Path("/var/lib/releases/shop.db"), site)
candidate = Candidate(
    "image-v2",
    ["commit-a", "commit-b"],
    ["buyers"],
    "Sam",
    shared=True,
    irreversible=False,
    uncertain=False,
)
plan = Plan(
    candidate,
    "image-v1",
    "Lee",
    {"errors": [0, 1]},
    {"sales": [90, 5]},
    minimum_samples=100,
    window_seconds=600,
)
monitor.tick(plan)  # Register once, or read the recorded result on replay.
```

Use immutable artifact identifiers and the actual combined changes and affected users.
Capture the previous known-good artifact and name a recovery owner. For each signal
supply the baseline and allowed absolute change in the same units.

Set the site's existing scheduler to call `monitor.tick()` without a plan every minute,
including after a restart. Start it before submitting releases. Each call advances at
most one step. Alert on worker errors. Closing the build task doesn't cancel a check.
Wait for `accepted` before expanding. Recheck live holds and site policy before
expanding. `recovered` clears the target for a new artifact, not another attempt with
the failed one.

The adapter must enforce these rules:

- Return `Authority` from current site policy and authenticated decisions for the exact
  candidate. Never use build results or comments as grants. Set `held=False` and
  `permitted=True` after verifying permission. Set `protected_users` for groups needing
  a human decision. Uncertainty and irreversible changes also need one. Shared changes
  require a separate impact checker by default, not another code review. You need a site
  policy waiver to set `check_shared=False`.
- In `request`, enforce live holds and check the current artifact before acting. Use the
  approved release tool. Before rolling back to `plan.previous`, check that
  `recovery_allowed` confirms the recovery path and any required human approval. Scope
  operation keys to this target: `request`, `receipt`, and `observe` receive
  `deploy:<artifact>` for rollout and `rollback:<artifact>` for rollback (and
  `Reading.operation` must echo the same string). `notify` receives
  `rollback:<artifact>` when verification triggers rollback, `deploy:<artifact>:failed`
  when a deploy receipt reports `failed`, and `rollback:<artifact>:failed` when rollback
  fails its receipt or verification. Deduplicate requests and owner notices by key, even
  after timeouts. Raise on notification failure so the timer retries: rollback still
  proceeds if its notice fails (retrying the notice on later ticks), while `:failed`
  escalation notices keep the release in `escalate` until delivered before entering
  `stopped`.
- Look up the exact operation and artifact in `receipt`. Return `applied` after
  confirming exposure, `absent` after ruling out execution, or `failed` for definitive
  failure requiring operator intervention. Other results keep polling without another
  request. A stopped target requires manual inspection; once resolved, call
  `monitor.resolve(artifact, reason)` to clear the active slot while keeping the row so
  a late callback still can't replay the failed artifact.
- In `observe`, return a `Reading` for that operation and start time in Unix seconds.
  Exclude users outside the exposed group. The timer waits a full window from
  confirmation. Sparse traffic or incomplete data can't pass. A failure stops expansion
  and routes the reason to the owner. Rollback starts a fresh check; another failure
  alerts the owner instead of looping.

## Check evidence before you ask for a review

A reviewer may be able to plan a test from the task alone but can't verify a result when
the evidence sits on another task or in another agent's workspace. Before you ask for a
review, check what the reviewer can open:

```sh
./campo delivery evidence-check --reviewer <agent-id> --task CAM-12 --mode verify \
  --git-url https://forgejo.example --evidence evidence.json
```

`evidence.json` lists references. Each one is a string, or an object with `ref`, an
optional `owner`, and optional `needs` (`docker`, `vm`, `host` or `internet`):

```json
[
  "paperclip:CAM-12/documents/baseline",
  { "ref": "paperclip:CAM-20/comments/<comment-id>", "owner": "Ana" },
  { "ref": "forgejo:campo-team/campo@<commit>:docs/result.md", "needs": ["vm"] }
]
```

You can also pass `--ref` once per reference. The forms are `forgejo:OWNER/REPO#NUMBER`,
`forgejo:OWNER/REPO@COMMIT`, `forgejo:OWNER/REPO@REF:PATH`, `paperclip:ISSUE`,
`paperclip:ISSUE/comments/ID`, `paperclip:ISSUE/documents/KEY`, `workspace:PATH` and
`external:PROVIDER:RESOURCE@COMMIT`.

The check prints a table to paste on the review task. For each reference it shows
whether the reviewer can open it (`yes`, `no`, `missing` or `unknown`), whether the
offline sandbox can produce it, and who owns it. The check reads and never writes: it
never copies content and never changes grants. It uses your Paperclip key and the
Forgejo token in `CAMPO_FORGEJO_TOKEN` (or the variable named by `--token-env`).

- `--mode design` asks for a test design before a candidate exists. For valid input the
  review can always go out, so the reviewer can plan with what they can read. The exit
  code is 0.
- `--mode verify` is a request to verify an exact candidate. A `no` or `missing` row, or
  a row that needs a live host, holds the request, and the exit code is 1. Ask the owner
  to attach a small packet that holds that evidence and nothing else as a document on
  the review task, or move the row to host qualification. Then run the check again and
  resume on the same review task.
- An `unknown` row warns but doesn't hold the request. The verdict stays preliminary
  until someone settles the row.
- Exit code 2 means the check itself failed, in either mode: bad input, or Paperclip
  didn't answer. In verify mode it also means there are Forgejo references but
  `--git-url` or the token is missing. The message names the missing one.

The check answers from the reviewer's scope, not yours. Your successful read doesn't
show that the reviewer can read it. Company membership alone doesn't make a task
readable:

- A managed Hermes profile (a `hermes_gateway` agent with `managedProfile: true`) reads
  through a `task_bridge` key. Paperclip lets that key open an issue in two cases. The
  profile is the issue's assignee, or that same key made the issue: its `originKind` is
  `task_bridge` and its `originId` is the key's ID. The issue's creator doesn't count.
  This means a Paperclip row is `yes` when the issue is the review task or the reviewer
  is its assignee. Sending the review assigns the review task to the reviewer.
- When the reviewer created an issue but someone else is its assignee, the row is
  `unknown` if the issue's `originKind` is `task_bridge`. You can't tell if `originId`
  is the key the reviewer uses now: a retry issues a new key. Otherwise the row is `no`.
- A comment or document on any other task is `no`.
- A `task_bridge` key can also read documents, but not comments, on a directly linked
  parent, sibling or blocker. This needs the reporting-line image, and someone else must
  have made the link. Such a document row is `unknown`. The check looks at links to the
  review task and nowhere else. With the reporting-line image, a document linked to
  another of the reviewer's own open tasks may be readable too, but the check says `no`.
  This errs on the safe side: attach a packet, or ask the reviewer to confirm.
- A reviewer is low trust when its `trustPreset` or `reviewPreset` (top level or inside
  `authorizationPolicy`) is `low_trust_review`, or when it has any `trustBoundary`. It
  can't read outside that boundary. Evidence outside the boundary is `no`. A boundary
  that names no issue, project or root issue is `unknown`: Paperclip refuses it unless
  another policy, such as the project's, adds the scope, and you can't see those
  policies.
- When the agent record doesn't show the reviewer's key scope, trust preset or company
  membership, the row is `unknown` and says why. A row is also `no` when the evidence is
  in another company, or the reviewer's membership isn't active.

Another agent's workspace is always unreadable. Forgejo shows another account's
repository access to an admin or a repository admin and to nobody else. With a plain
collaborator token, Forgejo rows for other reviewers show `unknown`.

### Delegate with evidence the assignee can open

Before you assign a review, list each reference the task needs. Include links from the
parent description that the child omits. Use `evidence-check` to check what the assignee
can open with their own access. If you can't run the command, ask the assignee to
confirm access to each reference.

Skip this step for evidence the child already includes. If the assignee can't open a
reference, attach the selected evidence to the child or send the work to someone with
connector access. Don't automate copying or grant new rights.

Label the result `verified review` if the reviewer opened the exact evidence. Use
`conceptual critique` if they didn't. If the check returns `unknown`, ask the reviewer
to confirm what they opened before you count the review as verified.

### Report how the reviewer can open evidence

Pass `--reviewer-tool` once for each tool the reviewer has: `terminal`, `repository`, or
`paperclip-documents`. If the reviewer has no tool to read the evidence, pass
`--reviewer-tool none` alone. The check rejects `none` with any other tool.

The check reports which tools on your list can open each reference. It doesn't verify
that the reviewer has those tools. Your list changes neither account access nor whether
you can request a review.

### Ask about an external pull request or build artifact

Run the check with `--mode design`. Assign the review task and list the exact references
and the result format below. For example:

```text
external:git:team/repo/pr/7@0123456789abcdef0123456789abcdef01234567
```

Use a provider name and a stable resource without credentials. For CI, name the exact
run or artifact. After the last `@`, give the full source commit (40 or 64 hex digits).
Don't include user info, queries or fragments in the address. Avoid whitespace,
backticks and vertical bars. The check rejects `@` in the host or first resource
component, even without `//`. It hides rejected external references in both output
formats.

The reviewer opens each item with their own access. Never share author or lead
credentials. Post one comment per reference on that task. Use a single JSON object. You
can wrap it in one `json` fence. Replace the example ID and time. Use `yes` for a
successful read, `no` for a clear denial and `unknown` for an unclear error or no way to
check.

```json
{
  "version": 1,
  "reviewer_agent_id": "11111111-2222-3333-4444-555555555555",
  "provider": "git",
  "resource": "team/repo/pr/7",
  "source_revision": "0123456789abcdef0123456789abcdef01234567",
  "observed_at": "2026-12-30T12:00:00Z",
  "verdict": "yes"
}
```

Rerun with `--mode verify` on the same task. The check reads all comments and uses the
newest result from that reviewer for the exact provider, resource and commit. It checks
the original comment author and the reviewer's run on the task. An edit, deletion,
unsupported version or unverified attribution gives `unknown`, not an older `yes`.
Paperclip clears deleted comments, and an edited comment can alter or clear its
reference, so a newer deleted or edited comment by the reviewer makes all older results
from that reviewer on the task `unknown`. The check skips malformed JSON and may still
use an older result. Post a new, valid comment to correct a result.

Include a time zone. Post within an hour of observing access. Reposting an old result
won't renew it. The check allows up to five minutes of clock skew after posting but
rejects future times. Both `yes` and `no` expire after 24 hours because access can
change, even within that window. A `yes` doesn't remove `needs`. For example, `internet`
still holds verification.

This is a statement attributed to the reviewer, not cryptographic proof of access.
Anyone who can create keys for the reviewer can act as the reviewer. Campo never calls
the external provider. Recheck Paperclip's comment fields and edit rules when updating
its pinned version.

## Prefer accounts with allowance left in a sandbox

This is off by default. Add `allowance` under the existing `routing` settings. Remove it
before a downgrade. Older versions reject unknown keys.

```yaml
routing:
  allowance:
    windows:
      short: { length_minutes: 300, max_age_minutes: 60 }
      weekly: { length_minutes: 10080, max_age_minutes: 1440 }
    margin: 0.25
    review_reserve_percent: 15
    unlimited_groups: []
```

After apply, run these commands inside the sandbox from the Campo checkout. Set `file`
to the private delivery directory’s `routing.json`. Replace `account` with a listed
group and the example reset with the actual future reset time. Use the percentage left
for the whole account. Don't enter a model cap or a provider message.

```sh
python -m control_plane.routing.readings --routing "$file" list
python -m control_plane.routing.readings --routing "$file" set account short 42 2027-01-01T04:00:00Z
python -m control_plane.routing.readings --routing "$file" clear account short
```

Use `--observed-at` with a time zone for an earlier reading. Newer readings win. The
private `allowances.json` beside the settings survives apply and restart. Pace compares
the share left with the time left at observation, counting at least 5% of the window.
The lowest fresh pace counts. An account below pace and more than the margin behind the
best peer goes later, as does one below the reserve. This reserves nothing. Work can
overflow to that account.

Campo compares available peers of equal seniority before it checks open work. One group
alone changes nothing. List accounts without limits in `unlimited_groups`. Missing,
stale or mismatched windows skip the comparison. Reset windows and readings before a
provider limit no longer count. Check the ticket comment for ages and reasons. Existing
owners stay put. The reviewer pool ignores this preference. An account below the reserve
can still get reviews.

## Use the same preference on a connected host

Use the same `routing.allowance` settings in host configuration. Set `quota_group` to
the same lowercase name on each model that shares a subscription. Otherwise Campo keeps
the provider and model name as the group. Use distinct model keys for separate accounts.
Run the reading commands beside the generated routing file that the delivery service
uses. Apply keeps the readings. Don't combine this setting with a custom
`delivery.routing_file`.

## Check role coverage

With the delivery service environment, run:

```sh
python -m control_plane.routing.availability status --routing "$file" --company-id "$company" --reviewer-pool "$pool"
```

The report shows available identities at the default tier, flags roles with one identity
or one shared account, and suggests a group for new direct work. It includes leads. For
direct roles without a pool, the report includes all levels of experience and uses the
default limits on open work. It skips models that lack a group in the routing file. The
command never assigns work or wakes anyone.
