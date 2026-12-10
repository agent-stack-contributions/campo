# Maintained components

| Component          | Start here                                                                              |
| ------------------ | --------------------------------------------------------------------------------------- |
| Stack recipes      | [Installation guide](../README.md#installation)                                         |
| Managed agents     | [Paperclip and Hermes](../components/agent-runtime/hermes/hire/README.md)               |
| Task reporting     | [Restricted reporting route](../components/orchestration/paperclip/reporting/README.md) |
| Board governance   | [Agenda, minutes and follow-ups](../components/governance/board/README.md)              |
| Protected delivery | [Native Forgejo](forgejo-delivery.md)                                                   |
| Private memory     | [Hindsight setup](hindsight.md)                                                         |

The catalog pins the sources and images. The
[runtime builds](../components/build/README.md) list the patches this stack uses. Update
one component at a time and recheck the paths it serves.

Keep site settings, model inputs, keys, backups and metrics out of Git. The owner must
approve a public release for each repository.
