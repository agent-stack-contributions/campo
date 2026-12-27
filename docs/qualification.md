# Installation and recovery checks

## Tested setups

| Check                | What ran                                                                                                                                                                                                                                                                                                                             |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Native Linux install | Fresh Debian 12 and Ubuntu 24.04 guests installed Paperclip, Zulip, Forgejo and Grafana. Repeating the deploy and probing the services checked the recipes and the pinned images.                                                                                                                                                    |
| Forgejo delivery     | A real Forgejo runner checked a fork pull request. The tests also exercised the independent review and protected merge rules with test identities.                                                                                                                                                                                   |
| Managed hires        | Both Paperclip hire paths reached a native Hermes gateway, reported tasks and revoked the keys on retirement. A manager hired a lead, the lead hired a worker, and Paperclip refused a change across reporting lines.                                                                                                                |
| Slot reuse           | After retirement, a second hire used the same slot and port. The first hire's key and store were absent from the new profile.                                                                                                                                                                                                        |
| Multi-host operation | Paperclip and Zulip ran on one Linux guest and Hermes on another. A Zulip message reached Hermes and received a reply. Paperclip dispatched a task over TLS and tied the worker's report to its current run. Paperclip refused the worker's write to another project's issue. A separate two-host run exercised Forgejo and Grafana. |
| Grafana restore      | The fixture upgraded Grafana and restored its backup to a fresh instance.                                                                                                                                                                                                                                                            |
| Hermes sessions      | Distinct profile keys, session stores and seeded memory files survived a restart.                                                                                                                                                                                                                                                    |

The hire and multi-host checks used a deterministic local model. The Hermes session
check ran without model calls.

The [first release results](../qualification/reports/first-release-results.json) record
the tested source, run IDs, test counts and security checks.

## Sandbox quickstart

Use a fresh sandbox to qualify changes to the quickstart. Apply the shipped YAML with a
reachable model, complete a task in Paperclip, and confirm the agent can reply in Zulip.
Apply the same settings again and check that the task and profile are still there. For
an upgrade change, select the new commit in YAML and apply it to the same sandbox. Check
that you can still open the existing task and continue the work.

To check startup order, use a disposable 3-vCPU VM with 16 idle workers. Choose a
release upgrade that recreates both Zulip and the workers. Record the old and new commit
IDs and the worker container IDs before and after the update. After the VM restarts for
the update, capture container events in the guest:

```sh
docker events --since 10m --filter type=container --format "{{.TimeNano}} {{.Actor.ID}} {{.Action}}"
```

Stop the capture when apply ends. Docker keeps a short event history. If the trace lacks
the Zulip start event or any worker creation event, start the capture sooner on the next
run. Match events to the full container IDs. Check that Zulip reports
`health_status: healthy` before Docker creates the first new worker. Record both
timestamps, the apply result, and the final health of each service.

For each of the 16 new workers, set `id` to its container ID. Check the memory limit in
bytes and the task limit against `worker_limits` in the sandbox settings. Share these
fields, not the full output. It can include credentials.

```sh
docker inspect --format "{{.Id}} {{.HostConfig.Memory}} {{.HostConfig.PidsLimit}}" "$id"
```

For the managed team path, the
[managed-profile recipe](../components/agent-runtime/hermes/hire/README.md) has its own
tests. Before promoting team development to the quickstart, rehearse the full path in a
disposable sandbox. Import a repository, give the lead a brief in Paperclip, and have a
hired teammate work in Forgejo with its own credentials. Export the tested commit and
check that it still builds on the imported base.

### Sandbox model selection

A fresh Linux Lima install at `eda1b78` ran Paperclip tasks through two Hermes profiles.
Engineering used Chat Completions. Quality sent authenticated Responses requests with
medium reasoning effort. Paperclip tied each report to its current run.

Removing Quality's override moved its next task to Chat Completions. Its profile, store
and memory stayed the same, and Campo removed its old override key. `sandbox apply`
refused a 32,768-token context window before creating a VM. These checks used local
model fixtures. Provider sign-in and subscription access are separate checks. The
[native run transcript](../qualification/reports/sandbox-model-selection.txt) records
the install, model requests and Paperclip run readbacks.

## Whole-stack restore

The rehearsal took backups of a test stack and restored its data into empty volumes.
Both deployments ran in disposable Compose projects on one Linux host. The source and
target used matching versions.

| Service                        | What the rehearsal checked                                                                                                                                       |
| ------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Paperclip                      | The original task and attachment bytes. Paperclip used a restored encrypted secret to authenticate to a test Hermes endpoint.                                    |
| Zulip                          | The realm, user and bot accounts, a message and its uploaded file. The restored accounts could authenticate.                                                     |
| Forgejo                        | A private repository, its original branch tip and its review and check requirements.                                                                             |
| Hermes and Hindsight           | The same profile history and memory record. A fresh Hermes session recalled the restored fact with a real model. The gateway and the bank rejected foreign keys. |
| MLflow, Grafana and Prometheus | A run, metric and artifact in MLflow, a saved Grafana dashboard and a historical Prometheus sample.                                                              |

Use the [operations guide](operations.md) to rehearse recovery with your own backups
before upgrading. The restore run covered matching versions. Earlier tests covered the
Grafana upgrade and multi-host operation.

## Memory across Desktop, Zulip and scheduled tasks

One existing Hermes profile opened three new sessions and recalled the same synthetic
fact from its Hindsight bank using Qwen. The requests described the fact without giving
its value. Desktop and the scheduled task called the Hindsight recall tool. Zulip
supplied the fact to the model through automatic recall. The scheduled task ran once at
its due time.

The [restore and recall results](../qualification/reports/recovery-results.json) record
the recipe revision from the rehearsal. It predates this evidence. All three native
session records came from the same profile store and matched its name and model
endpoint. The endpoint resolved to private addresses. The
[evidence manifest](../qualification/reports/recovery-manifest.sha256) contains
checksums for the private readbacks.

## Remaining coverage

- Rehearse upgrades between versions for the full stack. The restore above used matching
  versions.
- Test first enrollment of a Hermes profile in Desktop before repeating the three recall
  checks. The run above used an existing enrollment and three fresh sessions.
- For optional telemetry, send new data through the shared setup and read it back from
  MLflow and Prometheus.

## Run the checks

Use the [hosted project tools guide](hosted-tools-qualification.md) to check grants,
spend limits, key blocking, sandbox reset, and replay with a separate reviewer grant.
Use the [data science guide](data-science-qualification.md) to check the research zone,
the shared job queue, private experiment tracking, and an independent replay.

Routine CI runs the fast checks. It skips the jobs that exercise native installs,
recovery, and distributed setups. Breaks in those native test paths can go undetected
between manual runs. Start **Release qualification** on demand because it boots Linux
guests and runs real services. Run the affected jobs when you change the workflow, guest
setup in `qualification/ci/`, or native tests. Run all jobs for a release, and attach
the results to the candidate commit.

Use the [managed profile test guide](../qualification/native-hermes-hire/README.md) for
hire, reporting, retirement and slot reuse. An executed review needs a test run of the
exact source and a separate review of the changes and test output.

To check the reporting proxy, preload the HAProxy image from its Compose file and the
curl image pinned in the test. On a disposable Linux Docker host, run:

```sh
RUN_NATIVE_PAPERCLIP_REPORTING=1 mise exec -- pytest -q -s tests/test_paperclip_reporting_native.py
```

Campo clears a sandbox model's fallback by sending Hermes an empty `fallback_model`
list, and replaces one by sending a list with the new entry. The unit tests check that
against copies of the Hermes rules. To check the copies against the pinned Hermes image,
pull the `hermes` image from `config/catalog/components.yml` and run:

```sh
RUN_NATIVE_HERMES_FALLBACK=1 mise exec -- pytest -q tests/test_sandbox_hermes_fallback_native.py
```

To check the project starter, build the two images its workflow uses. The test runs the
workflow's own scripts in them on a TypeScript and a Python project, with the Runner's
container limits. It downloads packages, so it needs internet access:

```sh
docker build --platform linux/amd64 -t campo-runner-base:test - < qualification/ci/forgejo-runner.Dockerfile
components/build/build.sh check campo-check:test
RUN_PROJECT_CHECK=1 \
  PROJECT_CHECK_LAN_IMAGE=campo-runner-base:test \
  PROJECT_CHECK_OFFLINE_IMAGE=campo-check:test \
  mise exec -- pytest -q tests/test_project_check_containers.py
```
