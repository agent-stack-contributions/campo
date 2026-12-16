# Deployment orchestration

Ansible playbooks, roles, and tasks that wire enabled Campo stack components together
for both sandbox guests and host deployments.

- `playbooks/`: top-level cross-stack orchestration playbooks (`deploy.yml`,
  `verify.yml`, `upgrade.yml`, `recover.yml`, `preflight.yml`, `organization.yml`).
- `roles/`: shared Ansible roles (`preflight`, `component`). The `component` role only
  dispatches to provider-owned tasks, templates, and files stored under
  `components/<domain>/<provider>/deploy/`.
- `tasks/`: shared cross-component task includes (`organization-role.yml`).

Operators normally invoke these playbooks through `./campo sandbox apply` or the host
commands documented in [the configuration guide](../docs/configuration.md).
