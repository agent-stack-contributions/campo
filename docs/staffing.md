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

### Load the team from a package

A team package keeps each teammate's instructions in a Markdown file. It uses the
[Agent Companies format](https://github.com/paperclipai/paperclip/blob/master/docs/companies/companies-spec.md)
that Paperclip imports, so you can also use the files outside Campo. Point
`organization` at the folder, with a path relative to the settings file:

```yaml
organization:
  package: team
```

Campo turns the package into the same seed as `lead_instructions` and `peers`, then
hires through the same path. Use either form, not both.

| In the package                                       | In the sandbox                              |
| ---------------------------------------------------- | ------------------------------------------- |
| The agent without `reportsTo`                        | Instructions for the lead, **Campo Agent**  |
| Each other folder under `agents/`                    | A peer with the folder name as its identity |
| `name`, `reportsTo` and the text in `AGENTS.md`      | `name`, `reports_to` and `instructions`     |
| `role` in `.paperclip.yaml`                          | `access`                                    |
| `permissions.canCreateAgents`                        | `can_hire`, off unless set to `true`        |
| `metadata.campoRole`, `campoSeniority`, `campoModel` | `role`, `seniority` and `model`             |

The lead keeps its own name and permissions. Choose its model with `agent_models.lead`.
Campo ignores `title` and `adapter`, which matter to Paperclip alone. It refuses fields
and files it doesn't know, such as projects, tasks, skills and budgets. It also refuses
symbolic links, so a shared package can't pull other files from the host into an agent's
instructions. A `README.md`, a `LICENSE` and Git's own files can stay.

Finish the package before the first `apply`. Campo saves the team it read, and a later
edit counts as a changed seed, which needs a new sandbox. See the
[product team](../examples/sandbox/product-team/README.md) for a complete example.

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

New managed Hermes hires get 28,800 seconds (eight hours) per run. Paperclip saves that
limit when it binds the managed profile, using the same Hermes deployment defaults as
`staff add`. An explicit operator-set timeout takes precedence. An agent hiring a report
sends `managedProfile: true` without adapter overrides. This change leaves unmanaged
adapters and existing workers alone.

The `run_timeout_seconds` column is the saved limit. An unset limit shows as `-` (`null`
in JSON), not as eight hours. `./campo sandbox doctor NAME` shows the limit for each
ready managed worker and flags missing limits on older hires. To give an existing worker
the same budget, save 28800 in its Paperclip adapter's Timeout (seconds) field before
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

Pause hires, removals and model changes before upgrading. An older Dashboard page could
include its session token. The first upgrade stops and removes each Dashboard container
and replaces both token files before starting the new services. Campo records completion
in `private/team/dashboard-tokens-rotated`. A retry repairs missing or mismatched
copies. To force a fresh rotation, remove that marker and upgrade again. Keep the worker
data and both token files.

Check each running Dashboard from the trusted Paperclip container. Use the slot's admin
port and send `GET /api/profiles` without following redirects. Expect HTTP 401 without a
token and with the old token, then 200 with the new token. Use a private test client
that reads the old token into memory before the upgrade and reads the new one from
`/etc/paperclip/secrets/dashboard-<uid>` afterward. Send the token in
`X-Hermes-Session-Token`. Never put it in command arguments or logs. Record the slot
number and status code. `/api/status` is public by design. If the connection fails, you
still need to test the login gate.

If a check fails, keep profile changes paused and stop the affected Dashboard. A
restored snapshot can bring back exposed tokens. Repeat the upgrade and checks before
resuming work.
