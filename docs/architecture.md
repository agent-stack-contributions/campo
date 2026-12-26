# Architecture and trust boundaries

Campo runs a modular stack driven by a Python control plane (`control_plane/`) and thin
Ansible playbooks (`deploy/`). Each service lives under
`components/<domain>/<provider>/` with a small interface so you can swap or compare
providers as siblings.

- **Paperclip** (`components/orchestration/paperclip/`): source of truth for staffing,
  roles, pools, tasks, and reporting lines.
- **Hermes** (`components/agent-runtime/hermes/`): agent runtime with per-agent
  profiles, sessions, skills, tools, and keys.
- **Zulip** (`components/chat/zulip/`): team chat for people and agents.
- **Forgejo** (`components/git-host/forgejo/`): Git hosting, CI checks, independent
  reviews, and branch rules.
- **Hindsight** (`components/memory/hindsight/`): optional private memory per enrolled
  agent.
- **Metrics and traces**: optional OpenTelemetry collector feeding MLflow, Prometheus,
  and Grafana.

```mermaid
flowchart LR
  Owner --> Paperclip
  Owner --> Zulip
  Paperclip -->|task runs and managed profile lifecycle| Hermes
  Hermes -->|task-scoped reports| Paperclip
  Hermes <-->|chat adapter| Zulip
  Hermes -->|profile-specific key| Hindsight
  Hermes -->|proposal branch| Forgejo
  Checks[Isolated Actions checks] --> Forgejo
  Reviewer[Independent review] --> Forgejo
  Hermes -->|telemetry| Collector[OpenTelemetry Collector]
  Collector --> MLflow
  Collector --> Prometheus
  Prometheus --> Grafana
```

## Reference deployment

The default install sets up this full stack from pinned versions in `config/catalog/`.
Sandboxes (`./campo sandbox apply`) are the fastest path and share the same components
and pins as host installs.

- **Three modes per service:** run **managed** by Campo, point to an **external**
  service you already run, or leave **disabled**.
- **Native features first:** when you enable a feature, its plugins or helper services
  install in the same apply path and check inputs before work starts.
- **Repeatable updates:** starts and upgrades use the same command and YAML. Campo
  records the applied commit and keeps agent identities and work intact.
- **Managed hiring:** Paperclip approves hires inside a manager's reporting line. The
  [Hermes hire component](../components/agent-runtime/hermes/hire/README.md) sets up
  each worker's profile and Forgejo key on demand.

## Availability-aware routing

Campo routes work around agents that can't take it, so one member's quota window or
pause doesn't stall the team.

- **Quota-aware pause and resume.** When an agent stops on a provider usage limit, Campo
  reads the reset time from the error and pauses that agent with a `quota` reason and a
  resume time. Paperclip then sends it no new work until the window resets, and Campo
  resumes it after that time. Campo leaves an agent that a person paused in place.
- **Local model health pause and resume.** When an agent's local model endpoint stops
  answering, Campo pauses the members that use it with a `model_unavailable` reason.
  When the endpoint answers again, Campo resumes those members. Campo never touches a
  member a person paused or one that stopped on a quota window.
- **Pool and standby fallback.** A role pool lists its primary members and, if you want
  one, a standby member. The standby is a separate agent with its own model. When every
  primary member of the pool sits in `paused` or `error` state, or cools on a quota
  window, work goes to the standby member instead of waiting. A member's model never
  changes during a handoff.

## Quality and cost scorecard

Campo keeps a per-agent and per-model scorecard so you can weigh quality against
marginal cost. The scorecard reads the same delivery bundles as the advisory and
telemetry views.

- **Quality.** Each row reports delivered and accepted counts, a 95% Wilson interval,
  and the mean and median review rounds to approval. A delivery counts as accepted when
  it clears independent review and checks.
- **Marginal cost.** Each row sums exact reported spend from cloud API runs and local
  metered runs. Local metered spend is the electricity and hardware wear from the local
  meter. Subscription and unknown spend stay in a separate breakdown and never enter the
  marginal total. Cost per accepted delivery stays blank when the row has no accepted
  delivery or no run reports a cost.
- **Output.** The advisory CLI renders the scorecard as a plain table or as JSON. Money
  uses exact decimal arithmetic, so long cost values keep every digit.

## Access and credentials

- **Least privilege per identity:** each managed agent gets its own Hermes store,
  Paperclip key, and role-scoped Forgejo token. Role policy sets which tools, models,
  and repos it can use.
- **Separate work from host control:** keep the Docker socket, owner keys, Dashboard
  admin tokens, collector keys, and merge tokens outside worker containers. Checks run
  candidate code in isolated runners with no review or publish keys.
- **Protected merges:** Forgejo requires checks and independent review on protected
  branches. A separate merge account merges when branch rules pass.
- **Private site data:** keep network routes, model choices, secrets, and data outside
  Git. Traces collect metadata by default; prompt capture stays off unless you opt in.

## Tool-output secret redaction

Campo scrubs known credential shapes and unambiguous literal secrets at the earliest
boundary it controls so raw keys stay out of model context, transcripts, and chat
replies. When `agent/redact.py` replaces values in `redact_sensitive_text`,
`redact_terminal_output`, `redact_code_output`, or `redact_for_egress`, it logs one
warning per call with the redaction categories, source (`terminal`, `execute_code`,
`file_read`, `code_file`, `secret_file`, `egress`, or `tool_output`), and a count (exact
match counts for code-literal matches plus one per modified pattern pass, including
terminal diagnostic `repr` masking) without repeating the secret itself.

- **Covered before model input (Hermes):** Hermes runs `agent/redact.py` on output from
  `read_file`, `search_files`, `terminal`, `execute_code`, and Model Context Protocol
  (MCP) tool calls. That pass masks vendor keys, connection strings, private key blocks,
  and literal credentials inside ordinary source files, configs, and build logs.
  Non-reusable category markers apply to code-literal matches and `file_read` token
  passes; other Hermes pattern passes and non-`file_read` tools (`terminal`,
  `execute_code`, authorization headers, JSON Web Tokens, and key-value connection
  strings) keep upstream ellipsis or star masks. It leaves placeholders, environment
  lookups, and ordinary constants alone.
- **Covered after execution (Paperclip):** Paperclip runs streaming redaction across
  stdout and stderr chunks before writing run logs, excerpts, and run events. It also
  scrubs agent-authored comments and outgoing chat messages.
- **Uncovered direct command-line paths:** direct `codex_local` and `claude_local`
  subprocesses invoke their own local file and shell tools directly into their own model
  session. Campo can't intercept those tool outputs before the model sees them, so Campo
  scrubs Paperclip transcripts, logs, comments, and chat egress instead. Keep real
  credentials outside those workspaces whenever possible.

## Planned work

- **Durable async validation jobs and yield-while-waiting coordination.** Long-running
  builds and test suites can time out an agent turn before results return. Planned work
  separates execution from observation so agents can submit a durable validation job,
  yield their turn while it runs, and resume automatically with the stored outcome
  instead of polling or holding an active run open.

For optional board meetings, see
[the board governance component](../components/governance/board/README.md).
