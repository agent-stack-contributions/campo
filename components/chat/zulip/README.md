# Zulip chat component

Encapsulates host-side Zulip ingress configuration for Campo.

- `deploy/zulip-ingress.yml`: entry playbook to admit host-side HTTPS traffic to Zulip.
- `role/zulip_ingress/`: Nginx ingress templates, checks, and activation tasks.
