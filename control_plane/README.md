# Control plane

Python control-plane packages that run Campo's CLI (`./campo`), sandbox lifecycle,
role-pool routing, delivery reconciliation, and advisory reporting.

- `sandbox/`: VM lifecycle, host-guest transport, staffing CLI, vault, packages, and
  sandbox operations.
- `routing/`: role-pool configuration, provider cooldown availability, deterministic
  candidate selection, and ticket routing.
- `review_wake/`: Forgejo pull-request review wake-up, reviewer pools, and opt-in
  autonomous merge.
- `forgejo_access/`: role-scoped Forgejo access verification.
- `advisory/`: trace export and identity reporting.
- `clients/`: leaf HTTP, Paperclip, and Forgejo API clients.

Shared capabilities (`routing`, `review_wake`, `forgejo_access`, `clients`) stay
independent of `sandbox/`, enforced by `.importlinter`.
