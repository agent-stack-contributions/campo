# Autonomous research starter kit

This example configures a Campo team for open-ended data science and AI research where
the first working result is a baseline rather than the finish line.

## Files in this directory

- `sandbox.yml` — Starter sandbox configuration with split networking (`network_zones`),
  a private job queue (`compute.queue`), private MLflow tracking (`experiments.mlflow`),
  and four separated roles (Lead, Public Researcher, Private Data Scientist, Independent
  Challenger and Evaluator).
- `charter.md` — Reusable starting brief separating mandatory constraints, preferences,
  and experiment discipline without baking in domain answers.
- `decision-record.md` — Sample walkthrough from the first working baseline to a second
  experiment, showing a pre-run coverage check and negative-result capture.
- `charter.md` also includes the ownership check required before autonomous discovery
  claims, modifies, delegates, or publishes work. Operators define the actual remits and
  exclusions in the [ownership policy](../../../docs/ownership.md).

## Network and credential boundaries

- The **Public Researcher** runs on `campo-research`, can reach public documentation and
  papers, and writes summaries to `/opt/files/staging`. It has no access to private
  inputs, private outputs, Forgejo, MLflow, or hosted project tools.
- The **Private Data Scientist** and **Independent Challenger and Evaluator** stay on
  private bridges with access to private data, MLflow, the shared job queue, and any
  explicitly approved hosted project tool gateways.
- When combining hosted tools with queued jobs, use a two-step pattern: an authorized
  private worker calls the hosted tool and writes approved intermediate files to disk,
  then submits a local queued job to process those files without passing credentials
  into queue arguments or logs.

## Measuring whether a team setup improves

To evaluate changes to prompts, rosters, or routines, compare two setups on unseen tasks
under equal time, tool, and model budgets across multiple domains (for example, ranking
and performance diagnosis). Track four numbers with hidden final judgments:

1. Time to the first valid, reproducible result.
2. Independent quality score at the first valid result versus final handoff.
3. Marginal cost in USD (cloud API plus local metered electricity and wear).
4. Number of owner interventions required to suggest the next research question.

## Sizing workloads and measuring contention

- Separate bounded validation checks and remote model calls from heavy local training or
  sweep jobs when scheduling work.
- Before deferring a task due to slow execution, run a small time-bounded probe and
  record its elapsed time together with `campo sandbox doctor` resource checks
  (`cpu contention`, `memory pressure`, and host cgroup throttling).
- Replace repeated identical deferrals with either a smaller probe or a concrete
  escalation and revised plan for the lead or operator.
