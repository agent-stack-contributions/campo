# Model and agent advisory

Run the advisory command from a Campo checkout with Python. It shows what evidence would
help you choose a model setup for a new hire or an agent for a task. The included sample
uses synthetic data. The command writes the report to standard output.

```bash
./campo advisory staffing
./campo advisory staffing --format json
./campo advisory staffing --fixture tests/fixtures/advisory/staffing-advisory-fixture.json
./campo advisory staffing --fixture tests/fixtures/advisory/staffing-advisory-fixture.json --format json
```

The report covers one code change per issue. Each change needs a review and native
checks on the same revision. The report compares setups for a new hire and agents for a
task in separate views. A setup groups the model, effort, context, host, Hermes, and
tools. A change to any of these fields makes a new group. An agent's score uses its
intended setup. Tasks with mixed agents or setups stay in the report but don't count
toward either score.

The `advisory-v1` window keeps comparisons tied to recent work. It covers 90 days
through the sample's `captured_at` time in UTC. A task enters the sample when it ends,
even if it fails. Open tasks and tasks with unclear ownership appear in separate counts.
A floor of five verified acceptances keeps a single success from deciding the
comparison. A recommendation also needs complete evidence. The low end of its 95 percent
Wilson interval must exceed the high end for each other candidate.

In each score, `finalized` counts all eligible tasks that ended. `observed_accepted` and
`unsuccessful` count recorded outcomes. `accepted` counts outcomes with proof. If proof
is missing, the report shows no interval. Time, retries, and costs don't affect rank.
The four cost panels don't add up receipts. Check each receipt for its units, dates, and
rates.

This version uses no live sources. The default report returns insufficient evidence,
with unknown task counts and costs. The sample lets you inspect how the report weighs
evidence. The measured result stays the same when you load it.

Find a task in `FIXTURE.samples` in either view. Each attempt lists a run, a pull
request, and a revision. It lists checks and reviews when it can link them. If two tasks
claim the same revision on the same pull request, neither can use its checks or reviews.
Both keep their recorded outcomes. If two attempts claim the same run, the report shows
the attempts but doesn't assign them to a setup or agent or give counts for retries or
reviews. It doesn't give elapsed time for those tasks. A receipt must cover one run
within its task's start and end times.

The sample file can use up to 64 KiB, 64 rows per table, and 16 links per list. Use the
fields and IDs that the report supports. It counts exact repeats once and rejects bad
input without printing it.

For private use, send the output from `--format json` to a local file you control. For a
future measured report, the operator would need to approve which data to share. That
data would cover past setups and agents, links between tasks and runs, checks and
reviews on the exact revision, and costs. Check the links before you assign IDs. This
command can't read measured data. Don't pass in source records, credentials, or private
text.

## Trace of a real task run

`./campo advisory trace BUNDLE.json [--format json]` reads one local JSON file and
prints a summary of a real task run. It makes no network calls and writes nothing. Build
the file yourself from Paperclip and Forgejo exports: `issue`, `comments`, `runs`
(Paperclip heartbeat runs), `reviews` (Forgejo PR reviews), optional `agents` metadata
(`campoIdentity`), and an optional `agent_names` map from agent ID to name.

The trace shows the task ID and title, agents and models, review rounds and verdicts,
elapsed time (issue start to completion), Owner relays (comments from a human user) and
reported cost. It never estimates. Any field the input doesn't measure is `"unknown"`,
and a missing list isn't the same as an empty one. `measured_tokens` sums the input,
output and cached token counts that runs report (`usageJson`, then the run's own token
columns), per trace and per agent/model, and records the count of reporting runs. A
count no run reports stays `"unknown"`, never 0. `billed_usd` sums the `costUsd` values
that runs report and records the count of reporting runs, staying `null` when none do.
Tokens are measurements, not money: subscription runs report `costStatus: unpriced`, and
the trace never turns tokens into dollars. Each model comes from a run's
`usageJson.model`; on `hermes_gateway` runs that value can be a profile name rather than
a model ID. The exporter groups runs by agent, model and provider. Review rounds count
every APPROVED or REQUEST_CHANGES verdict, including ones later dismissed or gone stale.
The CLI rejects a wrong-shape bundle (a non-list `runs`, `comments` or `reviews`,
non-object items, a non-object `agents` entry, a non-string review `state` or
`agent_names` value, or a non-finite `costUsd` such as `1e400`) as `invalid_bundle` with
exit code 2.

### Check token coverage across wakes

Run `./campo advisory trace BUNDLE.json --format json` for one issue. A wake is one
Paperclip run, including failed attempts. Assign each run a `phase` of `coordination`,
`execution` or `review` from the work record. Other runs stay `unknown`. Identical
repeats of the same run `id` count once. Resolve conflicting copies before running the
report.

To check a fresh thread and its resumes, record cumulative counters before and after
each run. Include every tool call. Keep other work off the thread during that interval.
Attach the following fields to each Paperclip run. Leave out message text, credentials
and provider requests.

```json
{
  "id": "r1",
  "phase": "execution",
  "nativeBefore": {
    "provider": "codex",
    "threadId": "t1",
    "runId": "r1",
    "counters": {
      "input_tokens": 0,
      "cached_input_tokens": 0,
      "output_tokens": 0,
      "reasoning_output_tokens": 0
    }
  },
  "nativeAfter": {
    "provider": "codex",
    "threadId": "t1",
    "runId": "r1",
    "counters": {
      "input_tokens": 100,
      "cached_input_tokens": 40,
      "output_tokens": 12,
      "reasoning_output_tokens": 3
    }
  },
  "gateway": { "input_tokens": 100, "cache_read_tokens": 40, "output_tokens": 12 },
  "usageJson": { "inputTokens": 60, "cachedInputTokens": 40, "outputTokens": 12 }
}
```

Use Codex total thread usage, not the last response. Both Codex and the Hermes
`/v1/runs` usage above include cache reads in input. Paperclip separates them. For
`claude`, use cumulative `input_tokens` plus `cache_creation_input_tokens` for uncached
input and `cache_read_input_tokens` for reads. Supply a measured zero for no writes, not
a guess. Generated tokens are total output. Never add reasoning to that total. If the
sources count reasoning the same way, use `reasoning_tokens` for Hermes or Claude and
`reasoningTokens` for Paperclip. Otherwise, omit these fields.

`accounting.runs` compares each native change with the gateway receipt and Paperclip
ledger. `coverage` counts matches across all three, missing evidence (`incomplete`),
conflicting counts (`mismatch`) and invalid windows or resets (`incomparable`).
`reporting` counts observations by source. `phases` sums the counts you supply, so check
coverage before comparing totals. In this example reasoning is incomplete. Omit
snapshots if you can't tie the interval to that run. The trace checks the supplied
labels, not the timing of the capture. It can't measure subscription use or establish a
charge from tokens.

List runs in time order. For each provider and thread, `boundary` shows the change from
the last accepted end to the next start. A `gap` means some use falls outside the
recorded runs. The next match becomes incomplete. An `overlap` means counters went
backwards, which can also signal a reset or out-of-order runs. The trace excludes that
native window from phase totals. It keeps receipts visible. Check the original snapshots
before assigning use.

`runs_reporting` for measured tokens requires both input and output. Paperclip can omit
a zero cache count. Without an explicit count, cache coverage stays incomplete.

## Per-identity rollup

`./campo advisory identity BUNDLES.json [--format json]` reads one local JSON list of
trace bundles and groups finished tasks by `campoIdentity`. It makes no network calls
and writes nothing. Add two keys to each bundle beyond the ones above: `agents`, a map
from agent ID to `{"campoIdentity", "campoRole"}` copied from Paperclip agent metadata,
and optionally `task_type` (a label you choose) and `defects` (one object per defect
found after approval). Identity, role and model stay separate: the rollup groups by
identity, lists the roles it saw, and never ranks by model.

For each identity it reports review rounds to approval (verdicts up to and including the
first APPROVED), rework rate (tasks with a REQUEST_CHANGES verdict over tasks with known
verdicts), elapsed time, defect escapes, and tokens per approved task by task type.
Token counts use the same source as the trace. All runs must report usage, and both
input and output totals must be present. Otherwise tokens are `"unknown"`, not zero. A
task counts for an identity when every run came from agents with that one identity.
`unattributed` holds tasks with no runs, an agent without an identity, or more than one
identity. Each metric shows the count of measured tasks. Small samples aren't evidence
for routing.

A synthetic fixture and its committed output are in `tests/fixtures/advisory/trace/`:
`identity-fixture.json`, `identity-sample.md` and `identity-sample.json`. A test
regenerates the output and fails if the committed sample drifts.

## Team throughput

Use the complete task bundles for the teams and period you want to check:

```sh
./campo advisory telemetry BUNDLES.json --since 2026-01-21T09:00:00Z --as-of 2026-01-21T10:00:00Z
```

Add `--format json` for the same team report as data. The report includes the start but
excludes the end. The collector uses the Paperclip project (`projectId`) as the team
unless the task provides `teamId`. The export stores either value in `issue.teamId`.
Tasks without either value appear together as unknown. The collector reads all seven
task states. For tasks outside `done` and `in_progress`, the collector marks runs for
this report (`throughputOnly`). These tasks don't change scorecards or pull request
ownership. The report omits runs without a link to a supplied task. A partial export can
overstate idle time. If Paperclip repeats the newest page, the collector saves the
oldest visible run timestamp as `runHistorySince` on each task. An older run missing
from the export may still be active after that time. All windows then show unknown run
counts, worker activity and idle time (`null` in JSON). Delivery links still appear.

If Git records are unavailable, add `--runs-only` to `collect --out BUNDLES.json` with
your usual connection settings. This mode can't publish scores because it skips comments
and Git records that scores need. Linked deliveries stay unknown unless you add
receipts.

Successes count finishes. Wakes from task checks (`wakeReason: issue_monitor_due`),
external job completions (`wakeReason: external_job_completed`) and retries
(`retryOfRunId`) count observed starts and may overlap. When a bundle includes
`monitorPolls` activity rows (`issue.monitor_poll_recorded` and
`issue.external_job_completed`), the report counts `changed_monitor_results` and
`unchanged_monitor_polls` from those rows within the window. Without `monitorPolls`, the
report uses `monitorChanged` (or `contextSnapshot.changed`) on started runs:
`external_job_completed` starts count as changed unless marked `false`, while
`issue_monitor_due` starts without an explicit boolean stay uncounted. The collector
keeps these markers and `startedAt` and `finishedAt`. Runs marked `setupProbe: true` or
`wakeReason: setup_probe` don't count. The mean is distinct active worker seconds
divided by all seconds in the window. Two workers running together for 15 minutes in one
hour give a peak of two, a mean of 0.5 and 45 idle minutes. Running attempts extend to
the snapshot. Cancelled runs and scheduled retries without a start didn't use a worker.
For runs that used a worker, missing worker or timing evidence makes activity unknown.
Idle means no observed running worker, not wasted time.

If a scheduler records ready tasks that couldn't get a worker, add a
`readyWithoutWorker` list to each bundle. Each entry has `start` and `end` timestamps
with offsets. Overlaps count once. Use an empty list for confirmed zero and omit the
field for unknown. Task lead time isn't a substitute.

The report links merged changes from `pull.merged_at` and `pull.html_url`. For other
evidence add `deliveries` to a bundle, for example:

```json
{
  "deliveries": [
    {
      "kind": "published_decision",
      "at": "2026-01-21T09:30:00Z",
      "url": "https://example.org/decisions/42"
    }
  ]
}
```

Confirm each outcome before you label it `merged_change`, `verified_release` or
`published_decision`. Use a distinct permanent link per outcome without query strings or
fragments. Repeated links count once per team. No links means unknown delivery. This
view doesn't rate people or change routing.

## Delivery telemetry

The role and wake reason rows use the same delivery runs as the identity rows. The role
comes from the collected agent record. A missing label stays unknown. An unrecognized
wake reason appears as `other`. Use `--format json` for token counts, outcomes and
billing by group. Add the excluded counts to either set of run totals to reconcile a
complete collection. `activity only` counts runs on tickets used for throughput alone.
Unmatched means no ticket or a ticket outside the collection. Older exports lack this
count. If there are no tickets to export, the collector prints the unmatched count
instead.

Read a local JSON list of advisory trace bundles and print a table or export JSON:

```bash
./campo advisory telemetry BUNDLES.json --as-of 2026-01-21T00:00:00Z
./campo advisory telemetry BUNDLES.json --as-of 2026-01-21T00:00:00Z --format json
```

This command makes no network calls and writes to standard output. The operator selects
a task cohort and exports its records as of the given timestamp. Include open, failed,
and cancelled tasks alongside deliveries. Supply one bundle per issue, with its
`issue.identifier` and full `runs` list, including unsuccessful attempts. Use an empty
list when the task had no runs. Include run IDs when available; the command rejects
duplicate issue identifiers and duplicate run IDs.

Each run counts toward its own `campoIdentity` (from the bundle's `agents` map) and
`usageJson.model`. The command doesn't look up current model bindings. The run failure
or timeout rate uses all supplied runs as its denominator, even if an outcome is missing
or still running. Timeouts count apart from failures. A task counts as done when
`issue.status` is `done`, or, if status is absent, `issue.completedAt` records
completion. Each task counts once per view. A task has no attribution in a view if it
has no runs, mixed labels, or a run without a label for that view. In JSON, the group
name for unattributed rows is `null`.

Billing groups separate API, subscription, and unknown usage. Use `billingMode: api` or
`billingMode: subscription` on the run if known. The command treats
`costStatus: unpriced` as subscription and, without a subscription marker, treats
`costStatus: priced` or a measured `costUsd` as API. Billing groups report observed
token counts and sum reported `costUsd` values. The JSON totals are decimal strings, or
`null` when no run reported cost. Missing costs aren't zero, and Campo doesn't convert
tokens or subscription fees into per-run prices. Table cost cells show reported dollars
and the count of runs reporting cost over all runs in that group.

For review and fix measurements, add these fields to each bundle:

- `reviews`: the complete Forgejo review history for the delivery PR. Rounds count
  `REQUEST_CHANGES` and `APPROVED` verdicts in `submitted_at` order through the first
  approval. Comments don't count.
- `merged_at`: the PR merge timestamp, and `agent_reviewers`: the Forgejo logins of
  agent reviewers. A catch is one agent `REQUEST_CHANGES` verdict before merge, even if
  it came after the first approval. An explicit empty reviewer list means there were no
  agent reviewers. Without merge or reviewer evidence, the catch count is unknown.
- `follow_up_fixes`: linked corrective work, with each item's `createdAt`, and
  `follow_ups_observed_through`: the timestamp through which those links had full
  coverage. An empty list means no fixes appeared within that coverage. The 7-day and
  14-day rates count a completed task once if a linked fix opened after completion and
  through the window's end. A task enters each denominator when both the observation
  coverage and `--as-of` reach that end. Table cells show the affected task count over
  measured tasks.

Use timestamps with UTC offsets. Unknown results appear as `-` in the table and `null`
in JSON. The `campo-delivery-telemetry/1` export is descriptive; it doesn't write a
`campo-identity-score/1` routing snapshot or change routing.

## Optional routing score cache

The delivery form of `advisory identity` takes a local JSON object with `as_of`,
`complete`, and `bundles`. Each bundle describes one pull request and can include its
linked issue, author metadata, reviews, and check statuses for the head and merge base.
Use sanitized evidence: omit bodies and keep structured fields. The command doesn't
collect live data.

```bash
./campo advisory identity COLLECTION.json --format json
./campo advisory identity COLLECTION.json --format json --snapshot-directory DELIVERY_DIR
```

The second command publishes `score-snapshot.json` beside the router's `routing.json`.
Use the directory the delivery unit already uses and keep the report and cache private.
An incomplete collection can't publish a snapshot. `--allow-incomplete` permits a report
without a snapshot. The writer uses a lock and replaces the file atomically. A valid
snapshot less than six hours old stays in place. Delete the file to turn off score-based
ordering right away.

Scores use the lower 95 percent Wilson bound of clean deliveries over 90 days. An
identity needs five measured deliveries in the pool and at most 20 percent unmeasured.
Scores order eligible peers with equal seniority and workload. The router gives the
whole tie group its usual order if any member has no score. It also does this if the
cache is missing, invalid, or at least 48 hours old. Review counts, follow-up counts,
and reported cost stay out of routing scores.

## Per-identity and per-model scorecard

`./campo advisory scorecard BUNDLES.json --as-of TIMESTAMP` reads a local JSON list of
trace bundles and prints a per-identity (`by_identity`) and per-model (`by_model`) table
matching the telemetry axes, or JSON with `--format json`. It makes no network calls.
Each bundle needs an `issue.identifier`, a full `runs` list (use an empty list when a
task had no runs), and an `agents` map from agent ID to the Paperclip metadata. A bundle
with a `pull` object also feeds quality; a bundle without one still contributes run cost
and reliability.

The table separates quality from cost. Delivered and accepted count finalized tasks, and
the Wilson 95 column is the lower bound of clean deliveries. Review rounds show the mean
and median. Marginal USD sums metered spend: cloud API charges and local electricity and
hardware wear. Subscription and unknown buckets appear in the JSON breakdown but never
enter the marginal total, because a subscription run has no per-run charge and an
unknown run has no pricing evidence. USD per accepted divides marginal cost by accepted
tasks and stays `null` when the task set has no acceptance or no run reported a cost.
Money uses exact decimal arithmetic; missing costs are `null`, never zero.

## Live scorecard collection

`./campo advisory collect` reads a running sandbox and prints the same scorecard without
a hand-built bundle file. It collects issues, heartbeat runs, and agents from the
Paperclip API and the matching pull requests, reviews, and commit statuses from the
Forgejo API, then assembles the bundles for you.

```bash
export PAPERCLIP_API_KEY=... # or pass --paperclip-token-file
export CAMPO_GIT_TOKEN=...   # or pass --git-token-file (CAMPO_FORGEJO_TOKEN / GITHUB_TOKEN also accepted)
./campo advisory collect \
  --paperclip-url http://127.0.0.1:39349 \
  --git-provider forgejo \
  --git-url http://forgejo:3000 \
  --company-id COMPANY_ID \
  --repository campo-team/campo \
  --as-of 2026-12-16T00:00:00Z \
  --format text
```

Read tokens from the environment or a token file, never from the command line, and the
command never prints them. Add `--out PATH` to save the collected JSON bundles for
offline inspection with `advisory scorecard`, or `--publish-scores DIR` to refresh
`score-snapshot.json` atomically for Wilson-ranked routing. A task links to its pull
request through a comment that names it, such as `PR #117`. A task with no such comment
is still collected: its runs count toward cost and reliability, and it shows no quality
row until a pull request exists.

Each pull request counts once, for the task that owns it. Other tasks that name it, such
as a lead's or reviewer's, still contribute their runs.

The collector pages every Paperclip read with an explicit status filter and a hard page
cap. A sandbox with 500 or more issues then never triggers the unfiltered read that
times out. It reads the heartbeat-run collection once and groups runs by task on the
client side, since some Paperclip deployments repeat the first page and ignore the
per-task filter. When collection hits the page cap before the data ends, the command
stops with an error instead of looping or returning a partial result. The Paperclip
version in the Campo sandbox returns at most the newest 1,000 runs. If there are more,
the command warns that cost and failure figures leave out older runs.

### Use it with Paperclip Cloud and GitHub

The scorecard also works for a team on Paperclip Cloud, without the rest of Campo. It
reads data and changes nothing.

1. Create a Paperclip API key for the board, limited to your organization and with an
   expiry date. It carries your own rights, so save it in a file with `0600`
   permissions.
2. Create a fine-grained GitHub token for the one repository, with read access to pull
   requests, checks, commit statuses, and contents.
3. Run the command. `--check-name` is the name GitHub shows for your project's main
   check:

```bash
./campo advisory collect \
  --paperclip-url https://YOUR-ORGANIZATION.paperclip.app \
  --paperclip-token-file ~/.config/campo/paperclip-token \
  --git-provider github \
  --git-token-file ~/.config/campo/github-token \
  --company-id COMPANY_ID \
  --repository your-org/your-repo \
  --check-name test
```

You don't need to label the agents. Without labels from Campo, the scorecard uses each
agent's name, role, and model from Paperclip. With GitHub, it also reads these facts
from Paperclip, because agents often share one GitHub account:

- **Author:** the agent whose run registered the pull request on its task. If no run
  did, it's the first agent to name the pull request in a comment. The comment needs its
  address or a number such as `PR #117`.
- **Reviews:** the decisions from the task's review step, together with reviews on
  GitHub. A decision after the merge doesn't count, and neither does an agent's approval
  of its own work.
- **Model:** the one that ran, even if you changed the agent's settings later.
- **Cost:** Paperclip shows an estimated price for subscription runs. The scorecard
  doesn't count it as money spent.

## External benchmark mixes

Public benchmarks act as a starting prior before a role accumulates live site deliveries
in Campo. Because software coding, architecture review, enterprise operations, data
science, design, and usability review favor different models and reasoning effort
levels, Campo stores six separate role mixes in `config/catalog/role-mixtures.yml`
alongside the JSON schema `config/schemas/role-mixtures.schema.json`:

- `engineering` (`engineering`): repository coding, terminal engineering, behavior
  tests, long documents, and how well a model keeps to instructions.
- `architecture-review` (`lead`, `architecture`, `reviewer`): frontier coding, hard
  reasoning, long documents, and factual non-hallucination for independent reviewers.
- `ops-enterprise` (`secretary`, `operations`): multi-app automation, office files,
  complex PDFs, real deliverables, and how well a model keeps to instructions.
- `data-science-research` (`data-science`, `research`): scientific terminal workflows,
  research projects, financial models in Excel, hard science reasoning, and long
  documents.
- `product-design` (`designer`): blind votes by users and professional designers on
  working web apps, plus whether the app works, long agent sessions, and reading images.
- `usability-review` (`usability-reviewer`): reading screens and documents, judging what
  people would do, long agent sessions, and not inventing facts.

Two limits apply to the newer mixes. Most design benchmarks tested a model at a single
effort level, so use `product-design` to choose a model, not its effort. No public
benchmark measures usability reviews, so `usability-review` is indirect evidence.
Compare the agent's first reports with what you find yourself. The catalog file explains
each weight and which benchmarks it leaves out.

Benchmarks stop testing new models over time. Priors then fills the gap with estimates
that add weight but no evidence. Before you rely on a mix, check the `measured_share` of
the leading models in the snapshot file. It gives the percentage of the weight that
comes from real results. The catalog file records the last coverage check and the reason
for each replacement.

Each mix ranks `(model, reasoning_effort)` variants by subscription cost per task rather
than raw token prices, and includes all reasoning-effort levels per model by default
(`default_filters.variants: all`) so operators can compare effort tiers directly against
cost. Open and inspect a mix on Priors through its `builder_url` when planning new hires
or comparing models. Keep external priors for hiring, tier assignment, and model-refresh
decisions rather than automatic per-request switching, so live per-identity scorecards
stay cleanly attributed.

On connected hosts, operators can grant Lead or Architecture profiles query access to
the live Priors index through `hermes.profiles[].mcp_servers` (see
[the host deployment guide](host-deployment.md#optional-mcp-servers)). Offline sandboxes
never call external benchmark endpoints; instead, fetch and inspect cached snapshots
from a connected machine:

```bash
./campo advisory priors fetch --out priors-snapshot.json
./campo advisory priors show priors-snapshot.json --role engineering --frontier-only
```

`priors fetch` calls the configured external provider (`mypriors` by default) and writes
a validated `campo-priors-snapshot/1` JSON file matching
`config/schemas/priors-snapshot.schema.json`. `priors show` runs offline and displays
either top variants or the cost-score Pareto frontier for a role or mixture slug.

## Comparing external priors with site scorecards

Compare a cached `priors-snapshot.json` file against live or exported site outcomes with
`./campo advisory compare`, which makes no network calls:

```bash
./campo advisory compare --priors priors-snapshot.json --scorecard scorecard.json --role engineering
./campo advisory compare --priors priors-snapshot.json --bundles bundles.json --as-of 2026-12-18T00:00:00Z --role engineering
```

Pass an optional `--model-map MAP.json` file (JSON or YAML) to map site model IDs (for
example, OpenRouter slugs or local aliases) to exact Priors variant IDs or model IDs.
When a model has at least five finalized site deliveries, `compare` reports one signal
per observed model:

- `aligned`: site performance sits within expected bounds for its benchmark rank.
- `outperforming_prior`: clean delivery Wilson lower bound reaches 75 percent or higher
  even though the prior score trails the role leader by 10 points or more.
- `underperforming_prior`: a top-tier prior model shows a Wilson upper bound under 70
  percent or a run failure and timeout rate of 30 percent or higher.
- `insufficient_site_data`, `unmatched_prior`, or `unattributed`: fewer than five
  deliveries, no safe match in the prior catalog, or runs missing a model name.

Each row also lists up to three frontier variants (`dominated_by`) that score higher at
equal or lower cost per task, plus unused frontier candidates for hiring reviews.
