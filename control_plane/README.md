# Control plane

Python control-plane packages that run Campo's CLI (`./campo`), sandbox lifecycle,
connected-host deployments, role-pool routing, delivery reconciliation, and advisory
reporting.

- `common/`: leaf utilities, safe `ruamel.yaml` loading, slug/XDG helpers, atomic `0600`
  file writers, operating rules, and model-route resolution.
- `catalog/`: single loader for pinned component digests and `config/catalog/` metadata.
- `sandbox/`: VM lifecycle, host-guest transport, staffing CLI, vault, packages, and
  sandbox operations.
- `host/`: connected Linux host deployment (`./campo host plan|apply|doctor`).
- `routing/`: role-pool configuration, provider cooldown availability, deterministic
  candidate selection, and ticket routing.
- `intake/`: the host timer script that creates Paperclip tasks for approved GitHub
  issues only.
- `deploy_access/`: asks a deployment system what the current workload identity may do
  and deploys within that (`./campo deploy-access`; see
  [deployment access](../docs/deploy-access.md)).
- `delivery/`: pull-request delivery sync, reviewer pools, PR checklist validation, and
  opt-in autonomous merge.
- `discussions/`: moderated multi-agent Zulip roundtable runner, swappable moderator
  backend, deterministic round and turn limits, and offline decision replay. Use
  `ideate` to compare three or four product ideas and a demo for each instead of picking
  a winner. In all modes, the moderator can use `pivot_topic` to bring debates about
  made-up scores back to buyers and product differences.
- `git_provider/`: pluggable Git host adapters (Forgejo and GitHub).
- `git_access/`: role-scoped Git host access verification.
- `advisory/`: trace export, telemetry, and identity scorecards.
- `local_meter/`: local GPU metering gateway for inference cost attribution.
- `clients/`: leaf HTTP, Paperclip, and Forgejo API clients.

Shared capabilities (`advisory`, `catalog`, `common`, `delivery`, `deploy_access`,
`git_access`, `git_provider`, `host`, `local_meter`, `routing`, and `clients`) stay
independent of `sandbox/`, enforced by `.importlinter`.

Some modules can reach the sandbox without the owner reading the change first (the
inside-only list in `sandbox/update_protected.py`). No other module may import them.
`.importlinter` enforces that too, so update it when the list changes.
