# Hindsight memory provider

Hindsight provides optional per-agent memory for enrolled Hermes profiles. To add or
compare an alternative memory provider, create a sibling directory under
`components/memory/<provider>/` and wire it through the deployment configuration.

- [`deploy/`](deploy/): native systemd service tasks, optional HTTPS ingress tasks, and
  environment/Nginx/unit templates.

See [the Hindsight setup guide](../../../docs/hindsight.md) for deployment settings and
[the component catalog](../../../config/catalog/components.yml) for pinned digests.
