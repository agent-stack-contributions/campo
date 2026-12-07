# Third-party inventory

Original deployment material uses Apache-2.0. Deployed software keeps its own license.
Registry references don't make a whole installation Apache-2.0.

| Component                                   | Source                                 | License and treatment                                                                                             |
| ------------------------------------------- | -------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| Ansible Core                                | `ansible/ansible`                      | GPL-3.0-or-later; external install                                                                                |
| community.docker                            | `ansible-collections/community.docker` | GPL-3.0-or-later; external install                                                                                |
| Paperclip                                   | `paperclipai/paperclip`                | MIT; upstream checkout                                                                                            |
| Hermes                                      | `NousResearch/hermes-agent`            | MIT; upstream image                                                                                               |
| Hindsight                                   | `vectorize-io/hindsight`               | MIT; external packages and pinned memory integrations                                                             |
| Hermes Memory UI                            | `xraysight/hermes-memory-ui`           | MIT; optional viewer loaded from the pinned upstream revision                                                     |
| Zulip server                                | `zulip/zulip`                          | Apache-2.0; upstream image                                                                                        |
| Docker Zulip                                | `zulip/docker-zulip`                   | Apache-2.0; pinned license inspected                                                                              |
| Hermes Zulip adapter                        | `niyazmft/zulip-hermes-integration`    | MIT; upstream checkout                                                                                            |
| `hermes-otel`                               | `briancaffey/hermes-otel`              | MIT; external install                                                                                             |
| Hermes Claude Subscription DirectSDK plugin | `NousResearch/hermes-official-plugins` | MIT; pinned upstream archive in the Hermes images                                                                 |
| Claude Code CLI                             | Anthropic native release               | Anthropic Commercial Terms; unmodified binary in the Hermes images; each operator signs in with their own account |
| Grafana                                     | `grafana/grafana`                      | `AGPL-3.0-only`; source duties apply to redistribution and changes                                                |
| Prometheus                                  | `prometheus/prometheus`                | Apache-2.0                                                                                                        |
| MLflow                                      | `mlflow/mlflow`                        | Apache-2.0                                                                                                        |
| Forgejo                                     | `codeberg.org/forgejo/forgejo`         | GPL-3.0-or-later; keep notices and source access                                                                  |

Don't redistribute subscription credentials or model weights. External harness
integrations don't grant rights to ship their binaries. Review container layers and
transitive packages with their own license and dependency inventories.

Core CI uses `jlumbroso/free-disk-space` v1.3.1 at
`54081f138730dfa15788a46383842cd2f914a1be` (MIT). It acts on a fresh disposable runner.
It doesn't remove Docker images, Python tools or swap, and never acts on deployment
hosts.

## Documentation rules

The pinned Vale packages use MIT. Source and licenses live in `.vale/styles`; release
tags and archive hashes live in `.vale/packages.json`. They're development tools, not
runtime dependencies.
