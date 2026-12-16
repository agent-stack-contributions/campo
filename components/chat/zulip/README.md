# Zulip chat component

Encapsulates host-side Zulip ingress configuration and Compose deployment for Campo.

- [`deploy/zulip-ingress.yml`](deploy/zulip-ingress.yml): entry playbook to admit
  host-side HTTPS traffic to Zulip.
- [`deploy/templates/zulip.compose.yml.j2`](deploy/templates/zulip.compose.yml.j2):
  Compose overlay for Zulip containers.
- `role/zulip_ingress/`: Nginx ingress templates, checks, and activation tasks.
