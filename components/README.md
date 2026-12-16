# Stack components

Campo groups each stack integration by capability domain and provider under
`components/<domain>/<provider>/`. Keep a provider's runtime overlays, patches, helper
scripts, and component-specific configuration inside its own directory so you can add a
sibling provider or replace an existing one with minimal changes elsewhere.

- [`agent-runtime/hermes/`](agent-runtime/hermes/) — Hermes runtime image overlays,
  patches, and managed-profile hiring Compose files.
- [`orchestration/paperclip/`](orchestration/paperclip/) — Paperclip image overlays,
  patches, CLI, backup/restore, and reporting helpers.
- [`memory/hindsight/`](memory/hindsight/) — Hindsight memory provider integration.
- [`git-host/forgejo/`](git-host/forgejo/) — Forgejo agent-access reconciliation,
  policy, and snapshot playbooks.
- [`chat/zulip/`](chat/zulip/) — Zulip host-side HTTPS ingress playbook and role.
- [`knowledge/vault/`](knowledge/vault/) — Shared markdown knowledge vault role.
- [`governance/board/`](governance/board/) — Board governance service, deploy playbook,
  and Zulip bridge.
- [`packages/repository/`](packages/repository/) — Local package repository service.
- [`build/`](build/) — Shared image build driver, pinned inputs, and check image
  Dockerfile.
