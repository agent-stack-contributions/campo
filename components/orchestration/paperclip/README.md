# Paperclip orchestration component

Encapsulates the Paperclip orchestration integration for Campo.

- [`image/`](image/): Paperclip Dockerfiles and upstream patch overlays built via
  [`components/build/build.sh`](../../build/build.sh).
- [`deploy/`](deploy/): Compose template (`paperclip.compose.yml.j2`).
- [`cli/`](cli/): pinned Paperclip CLI package dependencies.
- [`reporting/`](reporting/): reporting-line Compose overlay, HAProxy config, and task
  helper staging script.
- [`backup/`](backup/): PostgreSQL backup and restore scripts for Paperclip state.
