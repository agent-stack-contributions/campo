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

`./campo sandbox staff <sandbox> list [--all] [--json]` prints the roster: identity,
name, role pool, seniority, model key, access, lifecycle state and Forgejo login.
`--all` adds retired agents; `--json` prints the rows as JSON.

`./campo sandbox staff <sandbox> add --name N --identity S [--role R] [--access A] [--seniority L] [--model M] [--instructions FILE] [--can-hire] [--reports-to IDENTITY]`
sends one hire request to `staffing.hire`, waits for the managed profile to reach
`ready` and prints the agent. It refuses nothing itself: Paperclip's checks refuse a
duplicate identity, a name in use, and a pool or model the sandbox doesn't carry. Each
refusal names what to change, and a hire waiting on an approval names the approval to
confirm.

`./campo sandbox staff <sandbox> remove <identity> [--reassign-to IDENTITY]` retires the
identity through `staffing.retire`, waits for `terminated` and prints the count of
Paperclip keys it revoked. Paperclip's `terminating` phase then removes the Forgejo team
membership and retires the Hermes profile. `--reassign-to` hands the agent's direct
reports to another identity first.

The three commands change no host state and hold no staffing rules of their own.

## Sandbox YAML

The YAML lists models and pools. It never lists teammates.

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
    "campoModel": "ernie-direct-medium",
    "campoSeedRole": "nadia"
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

Paperclip refuses any change to `campoIdentity`, `campoModel` or `campoSeedRole` after
the hire. `campoSeniority` can change through a promotion. `campoRole` can move to
another pool with the same `access`. Moving a teammate to other Forgejo access means a
retire and a new identity, because the Forgejo grant can't change in place.

Campo keeps writing `campoSeedRole` with the identity, so older Campo revisions still
find seeded agents.

## Saved state and upgrades

The first `apply` that writes the catalog into the policy moves the host record to
`state_version` 3. An older Campo then refuses to run `apply`, because it would reset
hired teammates to the default model. To go back, restore `<name>.json.v2.bak` and
remove the catalog from the policy. Hired teammates then fall back to the default model,
and their track record starts a new period.

The `staff` commands don't write host state. Agents hired before this change keep their
model through `agent_models` until the owner confirms their seniority and catalog key.
