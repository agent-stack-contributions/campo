# Model and agent advisory

Run the advisory command from a Campo checkout with Python. It shows what evidence would
help you choose a model setup for a new hire or an agent for a task. The included sample
uses synthetic data. The command writes the report to standard output.

```bash
./campo advisory
./campo advisory --format json
./campo advisory --fixture tests/fixtures/advisory/staffing-advisory-fixture.json
./campo advisory --fixture tests/fixtures/advisory/staffing-advisory-fixture.json --format json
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

`./campo advisory-trace BUNDLE.json [--format json]` reads one local JSON file and
prints a summary of a real task run. It makes no network calls and writes nothing. Build
the file yourself from Paperclip and Forgejo exports: `issue`, `comments`, `runs`
(Paperclip heartbeat runs), `reviews` (Forgejo PR reviews) and an optional `agent_names`
map from agent ID to name.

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
non-object items, a non-string review `state` or `agent_names` value, or a non-finite
`costUsd` such as `1e400`) as `invalid_bundle` with exit code 2.

## Per-identity rollup

`./campo advisory-aggregate BUNDLES.json [--format json]` reads one local JSON list of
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

## Optional routing score cache

The delivery form of `advisory-aggregate` takes a local JSON object with `as_of`,
`complete`, and `bundles`. Each bundle describes one pull request and can include its
linked issue, author metadata, reviews, and check statuses for the head and merge base.
Use sanitized evidence: omit bodies and keep structured fields. The command doesn't
collect live data.

```bash
./campo advisory-aggregate COLLECTION.json --format json
./campo advisory-aggregate COLLECTION.json --format json --snapshot-directory DELIVERY_DIR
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
