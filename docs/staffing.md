# Staffing contract

Status: Milestone 3. `control_plane/sandbox/staffing.py` and the `./campo sandbox staff`
commands follow this page. Change this page in the same pull request as any change to
the contract.

A teammate has three separate parts:

- **Identity:** who the teammate is. It has a name, a Hermes profile, memory, a
  Paperclip agent and a Forgejo account. It never changes.
- **Role:** the pool of work the teammate takes, plus a seniority level. A promotion can
  change it.
- **Model:** the backing model and its thinking mode, picked from the sandbox catalog.
  It's fixed for the life of the identity, so the teammate's track record stays clean.

## One path for every hire

Paperclip holds the roster. Hiring agents inside Paperclip and the operator CLI send the
same request to Paperclip's native `agent-hires` route. Paperclip checks it, and its
managed-profile lifecycle sets up the whole teammate in one pass. Nobody has to run
`apply` again after a hire.

| Concern                                                       | Owner                                               |
| ------------------------------------------------------------- | --------------------------------------------------- |
| Who is on the team, with role, seniority, model, instructions | Paperclip agent record                              |
| Hire checks and fields that never change                      | Paperclip, through the Campo staffing patch         |
| Model catalog, role pools, Forgejo access per pool            | Sandbox YAML, rendered by `apply`                   |
| Model config, SOUL with manager brief, Paperclip key          | `staffing.settle` after the profile is ready        |
| Forgejo account, team and token                               | Forgejo access plugin, `preparing` phase            |
| `staff list`, `staff add`, `staff remove`                     | A thin CLI over `control_plane/sandbox/staffing.py` |

## The commands

`./campo sandbox staff list <sandbox> [--all] [--format text|json]` prints the roster:
identity, name, role pool, seniority, model key, run timeout in seconds, access,
lifecycle state and Forgejo login. `--all` adds retired agents; `--format json` prints
the rows as JSON.

`./campo sandbox staff add <sandbox> --name N --identity S [--role R] [--access A] [--seniority L] [--model M] [--instructions FILE] [--can-hire] [--reports-to IDENTITY]`
sends one hire request to `staffing.hire`, waits for the managed profile to reach
`ready` and prints the agent. It refuses nothing itself: Paperclip's checks refuse a
duplicate identity, a name in use, and a pool or model the sandbox doesn't carry. Each
refusal names what to change, and a hire waiting on an approval names the approval to
confirm.

`./campo sandbox staff remove <sandbox> <identity> [--reassign-to IDENTITY]` retires the
identity through `staffing.retire`, waits for `terminated`, tears down the retired
worker slot's containers, Compose entries, runtime volumes and secrets, and prints the
count of Paperclip keys it revoked. Paperclip's `terminating` phase removes the Forgejo
team membership and retires the Hermes profile; the `slot-<uid>-store` archive volume
stays on disk for audit. `--reassign-to` hands the agent's direct reports to another
identity first.

The three commands change no host state and hold no staffing rules of their own.

## Sandbox YAML

The YAML lists models and pools. The optional organization seed names the teammates to
hire on a clean start; Paperclip owns the live roster.

```yaml
models:
  codex-medium: { connection: codex, name: <id>, reasoning_effort: medium }
  claude-sonnet-medium: { connection: claude, name: <id>, reasoning_effort: medium }
  ernie-direct-medium: { connection: local, name: <id>, reasoning_effort: medium }
routing:
  enabled: false
  pools:
    engineer:
      access: engineer
      models: [codex-medium, claude-sonnet-medium, ernie-direct-medium]
    qa:
      access: qa
      models: [claude-sonnet-medium]
```

- A catalog key names one model with one thinking mode. Once a teammate uses a key,
  `apply` refuses to change or delete it. Add a new key instead.
- `access` names the Paperclip role that picks the teammate's Forgejo team. It defaults
  to `general`.
- Staffing reads the pools even when routing stays off.

In `organization.peers`, use `id` for `--identity` and `name` for `--name`. The optional
`role`, `access`, `seniority`, `model`, and `reports_to` fields match `staff add`. Put
the instructions text in YAML instead of giving a file path. Set `can_hire: true` for
`--can-hire`. Omit it to use Paperclip's defaults; an explicit `false` keeps the seed's
task assignment grant without the hiring grant.

Use a model key from `models` and a staffing identity for `reports_to`, not a Paperclip
agent ID from another sandbox. To report to another seeded peer, list that peer first.
Use `lead` to report to the sandbox lead. For shared files, keep `files.inputs` and
`files.outputs` at the sandbox level. Workers can read inputs but can't write to them.
Workers can read and write outputs. `staff add` has no per-peer mount flags. See
[the mixed models example](../examples/sandbox/mixed-models.yml).

`apply` renders the catalog into the managed Hermes policy that Paperclip reads. Each
entry carries its Hermes configuration and the path of its credential file. Without this
block, Paperclip keeps its current behavior.

## Hire request

```json
{
  "name": "Nadia",
  "title": "Junior Engineer",
  "role": "engineer",
  "reportsTo": null,
  "adapterType": "hermes_gateway",
  "adapterConfig": { "managedProfile": true },
  "permissions": { "canCreateAgents": false, "canAssignTasks": true },
  "metadata": {
    "campoIdentity": "nadia",
    "campoRole": "engineer",
    "campoSeniority": "junior",
    "campoModel": "ernie-direct-medium"
  },
  "instructionsBundle": {
    "entryFile": "SOUL.md",
    "files": { "SOUL.md": "Markdown, up to 16 KiB" }
  }
}
```

The `instructionsBundle` shape matches Paperclip's
`POST /api/companies/{id}/agent-hires` validator (`staffing.hire` builds this exact
object).

Paperclip refuses the hire with HTTP 409, before it reserves a slot or an account, when:

- a `campo` key is missing or isn't a lowercase slug;
- the identity equals a pool name or a built-in identity (`lead`, `board-secretary`);
- another agent, including a retired one, already uses the identity;
- the pool doesn't exist, or the model isn't in that pool's list;
- the `role` field doesn't match the pool's `access`;
- Paperclip can't read the model's credential file;
- the Forgejo access check fails.

A model or pool error lists the allowed keys, so a hiring agent can fix its request.

## Setup in one pass

During `preparing`, Paperclip creates the managed Hermes profile, starts its gateway,
and runs the Forgejo access plugin to create the account, join the team, issue the token
and prove it. Once the profile reaches `ready`, `staffing.settle`:

1. verifies `campoModel` against the model catalog and routes rendered by `apply`;
2. issues the teammate's own Paperclip API key and stores it in the profile;
3. writes `SOUL.md` plus the shared manager brief to the profile;
4. pushes the selected model route and credential to the Hermes profile when present.

Each step is idempotent and can run again. If a step fails, the agent stays in
`preparing` or fails `settle` with an error so a teammate never finishes
half-configured.

## Run limits and timeout recovery

New managed Hermes hires get 14,400 seconds (four hours) per run. Paperclip saves that
limit when it binds the managed profile, using the same Hermes deployment defaults as
`staff add`. An explicit operator-set timeout takes precedence. An agent hiring a report
sends `managedProfile: true` without adapter overrides. This change leaves unmanaged
adapters and existing workers alone.

The `run_timeout_seconds` column is the saved limit. An unset limit shows as `-` (`null`
in JSON), not as four hours. `./campo sandbox doctor NAME` shows the limit for each
ready managed worker and flags missing limits on older hires. To give an existing worker
the same budget, save 14400 in its Paperclip adapter's Timeout (seconds) field before
the next run. This limit is separate from the sandbox install timeout.

To retry a timed-out task:

1. Open the original issue in Paperclip and check the run history. Confirm the old run
   is terminal and that the Hermes run and any external job it started have stopped or
   finished. If a replacement is already queued or running, wait for that run.
2. Record the last durable checkpoint on the issue: the branch and commit, output path,
   or external job ID, and the next step. Check that the artifacts still exist. If there
   is no checkpoint, identify which steps are safe to repeat. A retry doesn't restore
   the old process or recover unsaved work.
3. Keep the issue assigned to the same worker and ready to run. If that didn't queue a
   wake, request one issue-scoped wake using the Paperclip CLI. Use the issue UUID and a
   unique key based on the timed-out run ID; reuse that key if the request times out
   before you get a response.

   ```sh
   paperclipai agent wake "$AGENT_ID" --payload "{\"issueId\":\"$ISSUE_ID\"}" \
     --reason "Continue from the checkpoint on the issue" \
     --idempotency-key "timeout-$OLD_RUN_ID"
   ```

4. In the original issue, look for a new run in the run history. Check its output or the
   worker's next update for evidence that it used the checkpoint rather than repeating
   completed work. Use the original issue throughout.

## Retire

`staff <sandbox> remove <identity>` retires a teammate. Paperclip refuses when the
teammate has a live run, open issues or direct reports. Pass `--reassign-to <identity>`
to move its direct reports to another teammate before retiring; reassign open issues
first. It never moves work that's in progress or in review.

The `terminating` phase then:

- removes the team membership (the live run on the reference sandbox confirmed the
  retired account belongs to no team);
- revokes the teammate's Paperclip API keys;
- retires the Hermes profile and deletes its credentials.

The agent ends as `terminated` and keeps its metadata. Campo keeps the Forgejo user for
the audit trail, with no team. You can't reuse the identity: Paperclip's agent list
omits terminated agents, so Campo records each retirement in `retired-identities.json`
in the guest's private team directory, and `staff add`, the YAML seed and
`staff list --all` read it. A returning teammate gets a new identity, so two track
records never mix.

After the agent reaches `terminated`, `staff remove` calls `capacity.retire(uid)` in
process under the deployment lock. That removes the worker's `slot-<uid>`,
`slot-<uid>-dashboard` and `slot-<uid>-store` containers, plus its relay halves when
present, with `docker compose rm --stop --force`. It then drops those services from both
Compose files, removes the `slot-<uid>-supervisor` and `slot-<uid>-relay-sockets`
volumes, deletes both token files and the relay configs, and refreshes the registry,
hire policy and research-zone entries. The locked step keeps the Compose files and the
registry in step, and a failed step restores the saved files.

The `slot-<uid>-store` volume stays in place: it holds the retired Hermes profile with
`active/` and `retired/` for audit. An operator who no longer needs that archive can
export it first and then run
`docker volume rm campo-sandbox-paperclip_slot-<uid>-store`. A later hire can reuse the
ports, but never the UID. `hermes-retired-slots.json` records each identity's UID and
profile as `pending` before termination and marks it `done` after teardown, so a
repeated `staff remove` resumes or finishes without touching any other slot.

## Fields that never change

Paperclip refuses any change to `campoIdentity` or `campoModel` after the hire.
`campoSeniority` can change through a promotion. `campoRole` can move to another pool
with the same `access`. Moving a teammate to other Forgejo access means a retire and a
new identity, because the Forgejo grant can't change in place.

## Saved state and upgrades

The first `apply` that writes the catalog into the policy moves the host record to
`state_version` 3. An older Campo then refuses to run `apply`, because it would reset
hired teammates to the default model. To go back, restore `<name>.json.v2.bak` and
remove the catalog from the policy. Hired teammates then fall back to the default model,
and their track record starts a new period.

The `staff` commands don't write host state. Agents hired before this change keep their
model through `agent_models` until the owner confirms their seniority and catalog key.

### Rotate managed slot Dashboard tokens

Rotate these tokens after upgrading from a revision that served them in the slot
Dashboard page. First deploy a revision that sets `HERMES_DASHBOARD_PUBLIC_URL` on all
slot Dashboards. The reserved `dashboard.invalid` address enables the Hermes login gate
without exposing a new hostname or changing Paperclip's loopback admin address. Don't
start a replacement token on a Dashboard that lacks the gate.

Before deleting any files, stage an upgrade to a different revision that also has the
login gate. For example, use the revision containing this runbook if the sandbox is
running an earlier gated revision. Applying the same revision doesn't render the team
again, so it won't regenerate the files.

During an operator maintenance window, pause managed profile changes and capacity
growth. In the sandbox guest, use `/home/campo.guest/.local/share/campo` as the base
directory. Read the slot UIDs and admin ports from `slots` in
`private/team/hermes-profile-policy.json` and from `private/team/hermes-runtimes.json`.
Include parked slots and UID 11001 if present (the first managed slot, referenced by
`HERMES_ADMIN_TOKEN_FILE`.

For each running Dashboard, confirm that `HERMES_DASHBOARD_PUBLIC_URL` is
`https://dashboard.invalid` and run the unauthenticated status check below before
removing any files. Don't dump the container environment. Note the container ID so you
can check that the upgrade made a new one. From the guest, stop and remove the Dashboard
containers. For example, for UID 11001 (replace the service with each service from your
inventory):

```sh
cd /home/campo.guest/.local/share/campo/stack/paperclip
docker compose --project-name campo-sandbox-paperclip \
  -f upstream/docker/docker-compose.yml -f compose.yaml -f site.compose.yaml \
  stop slot-11001-dashboard
docker compose --project-name campo-sandbox-paperclip \
  -f upstream/docker/docker-compose.yml -f compose.yaml -f site.compose.yaml \
  rm -f slot-11001-dashboard
```

Don't remove volumes or worker containers. Removing the Dashboard containers makes the
upgrade create new file mounts. A restart alone can keep the old file mounted.

Still in the guest, remove both `private/team/secrets/dashboard-<uid>` (Paperclip's
copy) and `private/team/secrets/dashboard-<uid>.dashboard` (the Dashboard's copy) for
each UID, before starting the apply. Don't copy their contents into backups, terminal
output, or logs. The render creates each missing file. If you remove the Paperclip copy
alone, the Dashboard copy still holds the old token.

From the host, deploy the staged revision by
[applying the sandbox config](sandbox.md#update-an-existing-sandbox). The apply stops
the VM to take a disk snapshot. After it succeeds, confirm each Dashboard has a new
container ID with a creation time after its replacement token file.

If the apply fails or restores a snapshot, verify that the login gate is still in place
and stop any affected Dashboards. Restoring a snapshot replaces the guest disk: a
snapshot taken before deletion can bring back retired tokens. Restrict access to all
such snapshots until Campo prunes them. Campo keeps the previous release snapshot until
the next update. Don't copy retired credentials back into use. Repeat the rotation
before resuming work, or keep those Dashboards stopped.

For each slot, verify that Paperclip can make an authenticated `GET /api/status` request
using its configured token file. Expect HTTP 200; keep the token out of command
arguments and discard the response body. Have Quality run the following from a worker on
the shared loopback (replace `18643` with the slot's admin port):

```sh
curl --silent --show-error --output /dev/null --write-out '%{http_code}\n' \
  http://127.0.0.1:18643/api/status
```

Expect HTTP 401 or 403, not HTTP 200 or a connection failure. Record slot IDs and
pass/fail results. Return parked slots to their previous state and resume profile
changes after all checks pass.
