# Hermes agent runtime component

Encapsulates the Hermes agent runtime integration for Campo.

- [`image/`](image/): `hermes.Dockerfile` and upstream patch overlays built via
  [`components/build/build.sh`](../../build/build.sh).
- [`deploy/`](deploy/): Ansible tasks and Compose/Dockerfile templates for Hermes
  profiles and memory provider integration, plus gateway defaults.
- [`hire/`](hire/): managed-profile Compose overlays, routing config, and reporting
  helper used when Paperclip hires isolated Hermes workers.
