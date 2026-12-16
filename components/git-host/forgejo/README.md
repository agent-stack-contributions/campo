# Forgejo Git host component

Encapsulates Forgejo integration helpers for Campo.

- [`agent-access/`](agent-access/): Paperclip plugin and reconciler that provisions
  role-scoped Forgejo accounts and tokens for managed agents.
- [`deploy/`](deploy/): Ansible policy/snapshot playbooks and Compose template
  (`forgejo.compose.yml.j2`).
