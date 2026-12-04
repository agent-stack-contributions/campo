# Model and agent advisory

Run the same advisory command from your Campo checkout for a host deployment or a
sandbox. It shows what evidence would help you choose a model setup for a new hire or an
agent for a task. The included sample uses synthetic data. The command writes the report
to standard output. It needs Python and runs without a connection to Campo services.

```bash
./campo advisory
./campo advisory --format json
./campo advisory --fixture examples/staffing-advisory-fixture.json
./campo advisory --fixture examples/staffing-advisory-fixture.json --format json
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
