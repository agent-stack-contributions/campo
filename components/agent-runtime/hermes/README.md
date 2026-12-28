# Hermes agent runtime component

Encapsulates the Hermes agent runtime integration for Campo.

- [`image/`](image/): `hermes.Dockerfile` and upstream patch overlays built via
  [`components/build/build.sh`](../../build/build.sh).
- [`deploy/`](deploy/): Ansible tasks and Compose/Dockerfile templates for Hermes
  profiles and memory provider integration, plus gateway defaults.
- [`hire/`](hire/): managed-profile Compose overlays, routing config, and reporting
  helper used when Paperclip hires isolated Hermes workers.

## Per-run credentials

`hermes-run-credentials.patch` lets one `POST /v1/runs` carry its own Paperclip
identity: `run_credentials` with `run_id`, `token` and an optional `task_id`. That run's
terminal commands and Codex process receive `PAPERCLIP_RUN_ID`, `PAPERCLIP_TASK_ID`
(unset without a task) and `PAPERCLIP_API_KEY`, over the profile's own values. Paperclip
does not send the field yet; runs without it are unchanged.

- A retry with the same `Idempotency-Key` returns the same run, even with a new token.
  Another `run_id` or `task_id`, or adding or dropping the field, is a conflict (409).
- If the gateway cannot confirm that it admitted the run, the run is failed and a retry
  returns it instead of starting the work again.
- The values stay in gateway memory. The database records only that the run needs them,
  so a run that lost them, for example in a restart, is refused.
- Such a run is also refused on a non-local terminal backend, on a managed worker and on
  a session that a live Bot Chat holds. The caller sees a failed run; the reason is in
  the gateway log.
- A Codex process started for the run is closed when the run ends, with Codex shell
  snapshots off so the token is not written under `CODEX_HOME`. The next run resumes the
  stored thread in a new process.
- A background subagent delegated by the run keeps its values, also after the run ends.
  A later turn that reports the subagent's result has none.
- Other tools, such as `execute_code` and MCP servers, keep the profile's values.
- A command that prints the token puts it into the transcript.

This stops accidental use of another run's identity. It is not a security boundary:
commands of one profile share a Linux user, and the profile key stays on the worker.
