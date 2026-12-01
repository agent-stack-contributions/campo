# Forgejo access for managed Hermes agents

This plugin gives each managed Hermes agent a Forgejo account and a key. Approve the
repo and its roles once. A manager can then hire through Paperclip. The agent waits
until its key is ready before it gets work.

## Approve a repository and its roles

Use a private Forgejo organization repository with a protected main branch. Create two
teams for this repository. Disable access to all repositories and permission to create
organization repositories.

| Role      | Team permission | Code  | Pull requests |
| --------- | --------------- | ----- | ------------- |
| Developer | Write           | Write | Write         |
| Reviewer  | Read            | Read  | Write         |

Use dedicated teams. A team already managed by the static delivery recipe rejects
members outside its configured list. Forgejo combines access from all teams, so keep the
plugin's accounts out of unrelated teams.

The access policy pairs a Paperclip company and project with one Forgejo repository. Its
`roles` map pairs native Paperclip roles with the approved Forgejo roles. Set
`defaultRole` to give other Paperclip roles access to the same repo. The sandbox uses
the team that can push branches for all roles. The managed Hermes policy supplies the
project and the reserved gateway and Dashboard. The request body and task workspace
can't select a grant.

```json
{
  "forgejoOrigin": "https://forgejo.example.org",
  "operatorTokenFile": "/run/secrets/campo-forgejo/operator",
  "setupSeedFile": "/run/secrets/campo-forgejo/seed",
  "hermesPolicyFile": "/etc/paperclip/hermes-profile-policy.json",
  "stateDirectory": "/var/lib/campo/forgejo-access",
  "companies": {
    "00000000-0000-4000-8000-000000000001": {
      "00000000-0000-4000-8000-000000000002": {
        "owner": "example-org",
        "repo": "example-project",
        "teams": { "developer": 101, "reviewer": 102 },
        "roles": { "engineer": "developer", "qa": "reviewer" },
        "defaultRole": "reviewer"
      }
    }
  }
}
```

Replace the example IDs with the company and project already in the managed Hermes
policy. The operator token must administer the Forgejo accounts and approved teams.
Generate a setup seed from 32 random bytes and save it as hex. Keep the seed through
retirement so the plugin can authenticate as the generated accounts to revoke tokens.
The token, seed, and Dashboard credentials stay in the trusted Paperclip service. Use
file mode `0600` and directory mode `0700`. Back up the state directory and seed.

## Install in Paperclip

Use the pinned Paperclip image and the
[managed Hermes example](../../examples/native-hermes-hire/README.md). Use the optional
`forgejo-access.compose.yml` overlay with that example. Set `CAMPO_FORGEJO_POLICY_FILE`
to the access policy above, `CAMPO_FORGEJO_SECRET_DIR` to its private operator and seed
directory, and `CAMPO_FORGEJO_STATE_DIR` to a private writable directory owned by
Paperclip's service account. The slot Dashboard tokens mounted in Paperclip must also
use mode `0600`. If the Dashboard runs under a different user, keep its credential mount
separate.

When you start Paperclip with this overlay, it installs the bundled plugin and loads it
through its normal plugin lifecycle. The overlay makes the plugin mandatory for managed
hires. Paperclip refuses a hire before reserving a slot if the plugin is unavailable,
the policy gives the role no team, or the setup credentials fail validation. Check the
hire error for the missing input. Forgejo hosting on its own doesn't use the overlay.

An authorized manager uses Paperclip's normal hire flow and chooses a role such as
Engineer or QA. The account name is `pc-` followed by the agent's UUID without hyphens.
The plugin stores the repo key as `CAMPO_FORGEJO_TOKEN` in the agent's own Hermes
profile. Use the token as a Git HTTPS password or an API authorization token. Keep it
out of remote URLs, command arguments, logs, and persistent Git configuration.

## Retirement and recovery

The plugin records the granted account and team before it changes Forgejo. It checks the
token's repository permissions and reads it back from the expected Hermes profile before
allowing dispatch. Repeated preparation reuses a valid credential. The state directory
holds authorization metadata and secret references.

Paperclip stops the agent's work before invoking the retirement effect. The plugin
revokes the token and removes the saved Forgejo team grant, then clears the Hermes
credential. If the Dashboard is unavailable, the Forgejo grant is still revoked and
retirement waits for the Dashboard to recover before archiving the profile. The Forgejo
account remains for attribution. Retry an incomplete lifecycle operation through
Paperclip. Retire the profiles that use this policy before removing the overlay.

## Test the lifecycle

On a disposable Linux Docker host, use the pinned Forgejo and PostgreSQL images and
build the Paperclip `reporting-line` and Hermes `managed` images with the
[shared build recipe](../runtime-images/README.md). From the repository root, run:

```sh
python3 -m tests.native_hermes_hire.forgejo_access \
  --paperclip-image agent/paperclip:managed \
  --hermes-image agent/hermes:managed \
  --task-bridge /path/to/paperclip-task.mjs
```

Use the task helper from the pinned Paperclip checkout. The test uses both ordinary
Paperclip hire paths with two isolated slots and checks credential cleanup and reuse.
The on-demand
[release qualification workflow](../../.github/workflows/release-qualification.yml) runs
the same test in its `profiles` lane and saves the output with the run.
