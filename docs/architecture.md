# Architecture and trust boundaries

Paperclip owns tasks and reporting lines. Hermes runs each agent with its own profile,
keys and sessions. Zulip is where people and agents talk. Hindsight gives enrolled
profiles private memory. Forgejo hosts repositories and enforces reviews and checks on
protected branches.

These services give a team identities and places to keep its work and decisions. The
[Campo vision](vision.md) describes how teams could build on them to learn and carry a
purpose over time.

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

The default Campo install should give a team a working deployment of this architecture.
The sandbox is the quickest way to get there. The sandbox and host deployments use the
same component pins and recipes. Sites supply their network layout, model endpoint,
credentials and data. An operator can also use an existing service or disable a feature
through configuration. For example, a team can keep its repositories on GitHub.

Use a native integration if the component already supports it. When enabling a feature
requires a plugin or other companion component, install it through the same apply path
and check the inputs before letting work start. For example, the managed Forgejo access
recipe loads its plugin when the operator configures repository access. The operator
decides which repositories and teams to grant.

An ordinary start or update should use the same command and YAML. Keep the precise
revision in the applied state. Use the recovery path if an update fails. Keep the host
and production-specific configuration outside the shared recipes.

The sandbox creates a standing Hermes lead when you supply a model. Paperclip authorizes
hires and the
[managed-profile recipe](../components/agent-runtime/hermes/hire/README.md) sets up
their identities and Forgejo credentials. The sandbox uses its existing Compose project
to start workers as needed.

## Access and credentials

A manager with Paperclip's **Can create new agents** permission can use the
reporting-line policy to hire within its own branch. Managers must use approved presets
and projects within their existing grants. The operator sets those grants. Each managed
profile has its own store and credentials. The role policy sets which tools, models and
projects the agent may use.

Forgejo records checks and independent reviews on the proposed commit. A separate
delivery account merges through native branch protection. Keep the Docker socket,
operator credentials, Dashboard keys, collector admin keys and merge credentials outside
worker containers. The review job runs candidate code in a separate environment. Keep
review and publication credentials outside that environment.

The optional [board-governance recipe](../components/governance/board/README.md) records
Zulip agenda items, decisions and minutes and files approved follow-ups in Paperclip.
The adapter's topic lock serializes inbound turns on one host. Scheduled messages,
direct sends and direct messages bypass it. A live process holding the lock can stall
that topic. Co-locate profiles that share a locked topic.

Keep network placement, model choices, credentials and application data in private site
configuration. Restrict who can reach each service. Collect telemetry metadata by
default. Leave prompt and conversation capture off unless the operator approves it.
