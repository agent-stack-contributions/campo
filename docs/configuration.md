# Configuration contract

## Prepare the starter inventory

Copy the [single-host example](../examples/host/inventory/single-host/hosts.yml) and the
[Vault example](../examples/host/inventory/vault.example.yml) to a private directory.
Put the Vault variables in `group_vars/all/vault.yml` next to the inventory. Keep the
service files that the Vault references in a private directory too.

1. Give the host Docker Compose, `buildx` and SSH access. Point the HTTPS names at a
   private ingress that can reach the services' loopback ports. Set the Zulip
   administrator and SMTP details.
2. Supply Paperclip and Zulip credentials as described below. For Forgejo, set
   `FORGEJO__database__DB_TYPE=sqlite3` in its private environment file for a standalone
   install. Use the [PostgreSQL recipe](forgejo-production.md) for a deployment that
   needs PostgreSQL.
3. Set the first Hermes role's model name and address. Its private environment file sets
   `API_SERVER_HOST=0.0.0.0`, `API_SERVER_PORT=8642` and a fresh `API_SERVER_KEY`.
   Supply the model credential using the model provider's configuration. In the starter
   inventory, the host sends requests from its loopback port `18642` to port `8642` in
   the container.
4. Set up the owner, one Paperclip company and one Zulip realm. Add a Zulip bot for the
   profile and store its connection settings in the role's private configuration. Give
   Paperclip a reachable authenticated route to the Hermes gateway. For a shared
   internal Docker network, follow the configuration below.
5. To add memory, merge the
   [Hindsight inventory](../examples/host/inventory/hindsight/hosts.yml) into your
   private inventory and follow the [Hindsight setup guide](hindsight.md). For managed
   hiring, choose the pinned build variants and follow the
   [managed-profile example](../components/agent-runtime/hermes/hire/README.md).

## Ownership and endpoints

`stack_id` is a stable name. `stack_root` is its dedicated absolute state path.
`stack_components` maps catalog names to `managed`, `external` or `disabled`. Managed
mode needs `installation: new`, or `installation: adopt` with `adoption_reviewed: true`.
New installation refuses an unowned existing path. Another stack's path always blocks.
Removing settings doesn't delete state.

Use `compose_project` during adoption to keep a project's native name.
`stack_sensitive.<component>.compose_overlay` points to a private Compose file on the
controller. It loads after the shared recipe. Use it for local routes, mounts and device
limits. Check the full Compose configuration before applying it. Use
`stack_render_only: true` to prepare the files without starting containers. Apply a
subset of services with `stack_apply_services` during a staged cutover.

Each enabled component declares an endpoint without credentials. It may set a native
`health_url` and expected `health_status`, which defaults to 200. TLS and loopback HTTP
are valid; redirects fail and certificate checks stay on. The operator must configure
trust for a private CA. `port` sets a loopback binding. Health proves reachability, not
permission or model execution. Paperclip and Hermes accept an optional `image` in
inventory for a reviewed build. It must be a registry reference pinned by `@sha256:`.
Paperclip runs that image directly. Hermes builds its Zulip adapter layer on the pinned
base image. The default pins are in `config/catalog/components.yml`.

Use the [shared runtime builds](../components/build/README.md) to build the same runtime
changes as the reference deployment. Select the built Paperclip registry digest with
`image` and the local Hermes image ID with `runtime_image`. The
[Paperclip backup recipe](../components/orchestration/paperclip/backup/README.md) covers
the bundled database and application volume.

### Limit Paperclip backup disk use

The stock server runs backups every 60 minutes by default. It keeps **every dump** in
the daily window, not one per day. `PAPERCLIP_DB_BACKUP_RETENTION_DAYS` changes the
startup banner, not server pruning. Deploy warns when it sees that name in the managed
environment file or Compose inputs. An entry in `.env` alone won't pass it to the
server.

**Copy dumps out first.** The next backup run can delete older files under a shorter
policy. API and default CLI dumps use the same `paperclip-` prefix as scheduled dumps
and have no protection in the same directory. On the Docker host, identify the stack's
`server` container with `docker ps`. Use its ID below and a private destination on
another disk with enough space. Adjust the stock directory if you changed the instance
or backup path.

```sh
server=REPLACE_WITH_CONTAINER_ID
dumps=/paperclip/instances/default/data/backups
docker exec "$server" ls -lh "$dumps"
saved=$(mktemp -d /mnt/private/paperclip.XXXXXXXX) &&
  docker cp "$server:$dumps/." "$saved/" &&
  ls -lh "$saved"
```

Compare the listings and verify the copies before continuing. As an instance admin, open
**Settings > General > Backup retention** at `/company/settings`. The default for
`backupRetention` is 7 days / 4 weeks / 1 month. The smallest stock choices are 3 days /
1 week / 1 month. Weekly and monthly copies can outlive the daily window. There is no
48-hour cutoff or off switch for those tiers.

To write fewer dumps, merge this example into the private Compose file named by
`stack_sensitive.paperclip.compose_overlay` and redeploy. It schedules backups every 12
hours, so a restore may lose more recent work. The interval change leaves existing files
in place.

```yaml
services:
  server:
    environment:
      PAPERCLIP_DB_BACKUP_INTERVAL_MINUTES: "720"
```

### Use an existing Paperclip service

Replace the `paperclip` entry under `stack_components` in the
[single-host starter inventory](../examples/host/inventory/single-host/hosts.yml) with
this entry.

```yaml
paperclip:
  mode: external
  endpoint: https://paperclip.example.org
  # health_url: https://paperclip.example.org/api/health
```

Use the address of your existing Paperclip service. Campo still deploys components
marked `managed`. Configure accounts and company settings in Paperclip. The service
operator handles Paperclip upgrades and backups.

The [inventory schema](../config/schemas/inventory.schema.json) defines the service
mode, endpoint and optional health check. If your Campo host can reach a health endpoint
for the service, uncomment `health_url`, set its address and run
`deploy/playbooks/verify.yml`. That check confirms reachability. To verify the
integration, check that the Paperclip environment supports your chosen adapter, then
assign one task and confirm that the intended agent runs it and reports back.

## Secrets and identities

`stack_sensitive.<component>.env_file` points to a private control-machine file.
Paperclip needs `BETTER_AUTH_SECRET`, `PAPERCLIP_DB_PASSWORD` and
`PAPERCLIP_DATABASE_URL`. Encode the matching password in the database URI. The service
uses authentication; PostgreSQL has no public port.

Set Paperclip's `port` to the loopback port you want to publish. The server uses the
same port inside the container to preserve the sign-in origin. Set
`run_scheduler: false` while rehearsing a restore.

Zulip reads six files from `stack_sensitive.zulip.secret_directory`:
`postgres_password`, `memcached_password`, `rabbitmq_password`, `redis_password`,
`secret_key` and `email_password`. Set its hostname, administrator and SMTP details.
Complete the native realm and owner setup before inviting bots. Set
`secrets_on_host: true` under `stack_sensitive.zulip` if those files already live on the
target. For an offline host, preload the exact Git checkout and images, then set
`offline: true` and configure the local image references in the private Compose overlay.

Hermes `roles` declare `profile`, `instructions`, native `configuration` and a distinct
private `env_file`. For a new install each role starts with an empty profile root. It
can't fall back to an owner login store: the recipe mounts no owner `.hermes` path. A
shared model endpoint is a setting, not another inference service. Qualify each
provider's native login and entitlement. A subscription alone doesn't grant API access.

To adopt existing Hermes profiles, set `preserve_profile_state: true` and
`runtime_image` to the current local `sha256:` image ID. Provide the existing per-role
state and credential mounts through the private overlay. Set `:ro` on the credential
mounts. This path leaves profile files and plugin registrations intact. Check that the
overlay keeps the role's original gateway address and admits no other role's data or
keys.

Use a distinct `port` per role for a loopback gateway. For isolated roles, set
`stack_components.hermes.gateway_network` to an existing internal Docker bridge and omit
the role ports. A role can specify `gateway_address` when the bridge has a configured
IPv4 subnet and a gateway policy needs a stable address. Roles on that bridge publish no
host ports. Put the services the roles need on that bridge, or provide access through a
trusted, fixed-destination ingress or egress service. Set endpoint URLs and credentials
per profile. Services on the bridge still need their own authorization.

On one Docker host, set the same `gateway_network` on Paperclip and Zulip to admit their
application containers to that bridge. Paperclip uses the `paperclip` alias and Zulip
uses its configured hostname. Their databases and other dependencies stay on their own
networks. Use `ca_bundle_file` on Paperclip or Hermes to trust the approved private
gateway CA bundle. Paperclip needs an authenticated HTTPS route to remote Hermes
gateways. Distributed deployments provide those routes through their private network.
For Hermes task reports on a separate host, use the
[restricted Paperclip reporting route](../components/orchestration/paperclip/reporting/README.md).

Create each Zulip key and Paperclip gateway credential through native interfaces. Never
clone credentials between roles. Initial owner, company and realm setup remain operator
steps. Managed slots and project UUIDs follow Paperclip's operator policy. Role
instructions don't grant permissions.

For a role that uses chat, add `zulip` to `plugins.enabled` and set
`gateway.platforms.zulip.enabled: true` in its native `configuration`. Set `ZULIP_SITE`,
`ZULIP_EMAIL` and `ZULIP_API_KEY` in its private environment file. Use the bot's Zulip
identity for that profile. List the people who may contact it in `ZULIP_ALLOWED_USERS`.

MLflow uses native basic authentication. Its private `auth.ini` sets unique
`admin_username`, `admin_password` and `database_uri` under `/data/auth.db`. Supply
`stack_sensitive.mlflow.auth_config_file` and a random `MLFLOW_FLASK_SERVER_SECRET_KEY`.
Grafana needs a private initial admin password; anonymous access and signup stay off.
Prometheus reads an approved `config_file`. Forgejo keeps open registration off. These
settings don't establish merge gates. The opt-in
[native Forgejo policy](forgejo-delivery.md) adds repository roles and branch rules; its
runner boundary needs separate admission.

The organization examples are designs, not live rosters. Use IDs from native creation
results. Keep real memories and sessions in private backups. Enable schedules after
checking their destinations and permissions.

## Native organization reconciliation

After company bootstrap and gateway-key storage in Paperclip, run
`deploy/playbooks/organization.yml`. It reconciles `stack_roles` through native APIs.
Private variables supply `stack_paperclip_origin`, `stack_paperclip_company` and
`stack_paperclip_operator_token_file`. Each role names `profile`, `title`, `gateway_url`
and `gateway_secret_id`. `manager_profile` may refer to an earlier role. The operator
token stays on the control machine; Hermes doesn't receive it.

The playbook reuses native IDs through deployment and profile metadata. It refuses
conflicting names and parents. New roles start paused with broad grants off.
Configuration changes refuse to interrupt an active role. The operator drains and pauses
it first. Project admission, scoped task keys and approved Hermes slot settings remain
separate from standing role reconciliation.

The eight-hour default lets complex engineering, verification, and slower local-model
tasks finish without Paperclip stopping productive runs, while still bounding stalled
runs. The organization playbook, the starter agent in a new sandbox, and the Paperclip
Hermes Gateway adapter and UI share `stack_hermes_gateway_timeout_seconds` (28,800
seconds) from the
[recipe defaults](../components/agent-runtime/hermes/deploy/hermes-gateway.json). For
roles in your inventory, override it with `task_timeout_seconds`. For agents you manage
directly in Paperclip, set **Timeout seconds** in the Hermes Gateway settings. Existing
agents keep their saved `timeoutSec` until updated.

Synthetic API tests cover the request and response shapes. To verify that a real hire
reaches readiness, reports its task and retires, run the
[managed profile test](../qualification/native-hermes-hire/README.md) against native
Paperclip and Hermes.

## Routing pools and standby members

The `routing:` block in a sandbox's YAML lists the role pools that share work. Each pool
names its `models`, a `default_tier`, and a per-tier `max_open` cap on open tickets. A
pool may also name one `standby` model:

```yaml
routing:
  enabled: true
  pools:
    engineer:
      models: [local, gateway]
      standby: backup-model
      default_tier: standard
  cooldown:
    default_minutes: 30
    max_hours: 168
```

The `standby` key is optional. It must name a model in the sandbox's `models` catalog
that's not already a primary model of the pool. The standby is a separate agent with its
own model binding. When every primary member of the pool sits in `paused` or `error`
state, or cools on a quota window, work routes to the standby member instead of waiting.
Without a `standby` key, a pool with no free member waits and, after
`escalate_after_hours`, escalates to the lead.

### Initiative ownership

An optional `routing.ownership` block defines team remits, excluded projects, and
ownership signals for discovery, routing, and delivery delegation. It uses parent
initiatives, linked active work, repository ownership, contextual evidence, and the
assignee together. An assignee alone isn't proof of ownership. Campo skips other-team
and excluded candidates privately. Missing or conflicting evidence produces non-blocking
`uncertain`, not a wait or escalation. See [Initiative ownership](ownership.md) for the
complete YAML schema and decision rules.

## Filesystem identity

Profile creation and containers use the same non-root Unix UID and GID. Defaults match
the deployment user; a root deployment defaults to 1000:1000. A root operator may set
`stack_components.hermes.uid` and `gid`. A non-root operator must use its own IDs.
Private files and shared topic locks use that identity. Changing it needs an ownership
migration review; installation doesn't reassign existing memory files.

Each role has a separate container and native profile store. The official Hermes image
starts its s6 supervisor and drops the Hermes process to the selected UID and GID. The
role's foreground gateway uses `gateway.standalone: true`; a conflicting value fails
before state creation. Hermes Dashboard provisioning and its API for creating more
profiles in the same container need separate setup.

## Command approvals

Hermes asks a person to approve commands it flags as risky. Leave
`stack_components.hermes.approvals` unset to keep each role's own Hermes setting, which
defaults to `manual`. Set it to `off`, `smart` or `manual` to use one mode for every
role. A change applies on the next run and restarts the role's container.

```yaml
hermes:
  mode: managed
  approvals: smart
```

Paperclip runs can't show approval requests. A flagged command in a Paperclip run waits
for `approvals.timeout` (five minutes by default) and is then refused. On
[connected hosts](host-deployment.md#command-approvals), `hermes.approvals` sets
`approvals.mode` to `off`, `smart` or `manual`, and a profile's `approvals` overrides
it. Omit both to leave the mode unset. Avoid `off` on `runtime: host`: commands run as
your Linux user without a container boundary. Choose `off` where the host's boundaries,
such as containers and scoped credentials, limit what an agent can do. Hermes refuses
its most destructive commands in every mode. For managed hires, set `approvals.mode` in
the approved `profileConfig`. The
[sandbox](sandbox.md#choose-how-agents-approve-commands) runs its agents with approvals
off.

## Model settings for a host install

Put shared addresses and private environment file paths in your site inventory. Use them
in each Hermes role. Put the model ID and its limits on the role itself. For example,
these values can be part of a host in the starter inventory.

```yaml
model_services:
  local: http://inference.example.test:11434/v1
  review: https://review.example.test/v1
profile_env_files:
  engineering: /srv/campo/private/engineering.env
  review: /srv/campo/private/review.env
```

In `stack_components.hermes.roles`, set each role's `env_file` to its own file. This
example shows the review role's model settings. Keep the port and instructions from the
starter inventory.

```yaml
profile: review
env_file: "{{ profile_env_files.review }}"
configuration:
  model:
    default: example-review-model
    provider: custom
    base_url: "{{ model_services.review }}"
    key_env: CAMPO_MODEL_API_KEY
    context_length: 65536
  agent:
    reasoning_effort: medium
```

Set `CAMPO_MODEL_API_KEY` in the review role's private file if its server requires a
key. For managed hires, set the default in the approved Hermes `profileConfig` from the
[managed hire guide](../components/agent-runtime/hermes/hire/README.md). The sandbox
shorthand uses the same native Hermes model settings.

## Split sandbox networks

Omit `network_zones` to keep the current network rules. To use split rules, set
`network_zones` and leave `internet_access` unset or set it to `false`. Campo rejects
`internet_access: true` when `network_zones` is present.

```yaml
network_zones:
  research:
    roles: [researcher]
    vault: none
    git_host: false
```

List the Campo role pools that belong in the research zone. Campo matches the agent's
`campoRole`, not its name or job title. An agent with no matching role belongs in the
private zone. An empty list selects no roles.

Private bridges can reach model routes, the package proxy, and explicitly approved
hosted project tool gateways. They can't reach public sites or the DNS resolver. The
`campo-research` bridge can reach public sites and use the DNS resolver. The guest
blocks DNS requests that it sends on behalf of its containers. Private network,
metadata, and hosted project tool addresses stay blocked for research traffic, apart
from the named model and package service routes and the DNS resolver.

With `network_zones` set, Campo creates `/opt/files/staging` inside the sandbox. Private
workers, including the standing lead, can read staging but can't write to it. Research
workers can write to staging, with no access to `/opt/files/inputs` or
`/opt/files/outputs`. The research vault setting defaults to `none`. If you choose
`read-only`, research workers can read the entire shared vault. The research `git_host`
setting must stay `false`.

Treat files in staging as untrusted. A private worker should check a file before using
it. Removing `network_zones` unmounts staging without deleting its contents. Staging
shares the sandbox disk, so filling it can stop the sandbox.

Worker placement and Forgejo access stay the same. Keep workers with private data off
any bridge with internet access.

### Capability compatibility

| Capability                         | Works with `internet_access: true` | Works with `network_zones`    | Who can reach it                                                              |
| ---------------------------------- | ---------------------------------- | ----------------------------- | ----------------------------------------------------------------------------- |
| `network_zones`                    | No (rejected)                      | Yes                           | Research roles use `campo-research`; all other roles stay private             |
| `compute.queue`                    | No (rejected)                      | Yes (requires managed Hermes) | Private workers; jobs run as the shared queue user without worker credentials |
| `experiments.mlflow`               | Yes                                | Yes                           | Private workers and queued jobs; blocked from `campo-research`                |
| `hosted_tools` (approved gateways) | Yes                                | Yes                           | Granted private workers; blocked from `campo-research`                        |

Queued jobs run as a separate shared user without the submitting worker's profile or
credentials, and every private worker can inspect the shared queue. Never pass personal
tokens or gateway credentials in queued command arguments, shared files, or logs. To
combine hosted tools with queued compute, use a two-step pattern: an authorized private
worker calls the hosted tool and writes approved intermediate results to disk, and the
queued job processes those files locally.

A research slot runs on the `campo-research` bridge alone, with the guest resolver
`192.168.5.3` as its DNS server. The guest removes the host resolver from its output
chain, so a container that keeps Docker's default `127.0.0.53` can't resolve anything.
Campo sets the resolver on every research slot, and `campo sandbox doctor` checks where
each slot runs and which resolver it carries.

A research slot can't reach Paperclip, and Paperclip can't reach that slot. Campo runs a
scoped HAProxy relay beside the slot to carry the reports the agent sends to Paperclip.
One half shares the slot's network and forwards those reports over a Unix socket; the
other half shares Paperclip's network and forwards the slot's gateway and Dashboard
traffic back. The halves can reach the routes their generated configuration names, and
they share one socket folder that no worker mounts. Private slots keep sharing
Paperclip's network and need no relay.

Research slots use the same Dashboard and gateway ports as private slots, so a slot that
changes zone changes bridge. Apply stops the relay halves that belong to the old bridge
before it writes the new stack, and start order runs the database, the slot, the
gateways, the relays, then the dashboards.

### Private job queue

To share a queue across private workers, use a managed Hermes image that includes
`pueue` and set `compute.queue` to `true`. Leave `internet_access` unset or set it to
`false`. Sandboxes have no queue by default.

```yaml
compute:
  queue: true
```

Submit jobs from a private worker with a path that also exists in the runner, such as a
file in the shared vault:

```sh
pueue -c /etc/campo-pueue.yml add -g cpu --working-directory / -- command
pueue -c /etc/campo-pueue.yml status --json
```

Jobs run as the queue user, not as the worker who submits them. Jobs can use the shared
folders, but can't use individual worker credentials or profile files. Keep private data
out of job commands and logs: all private workers can inspect and control the whole
queue. Research workers don't have queue access.

The `cpu` group runs one job at a time. Each worker can use one CPU, and the runner can
use one fewer CPU than the VM has. Use at least two VM CPUs with those limits, or set
`compute.cpu_limits: false` to turn off the Docker limits. The queue still runs one
`cpu` job at a time without those limits. Sandbox doctor shows the number of jobs
waiting and the total time Docker has throttled the runner, in microseconds.

### Private MLflow experiment tracking

To run an opt-in MLflow tracking server inside the private sandbox network, set
`experiments.mlflow` to `true`. Sandboxes leave experiment tracking off by default.

```yaml
experiments:
  mlflow: true
```

MLflow runs on the private `campo-team` bridge (`http://mlflow:5000`) with basic
authentication and `--artifacts-destination /data/artifacts`. Private-zone workers
receive `MLFLOW_TRACKING_URI`, `MLFLOW_TRACKING_USERNAME`, and
`MLFLOW_TRACKING_PASSWORD` automatically. Workers in `network_zones.research` receive no
tracking credentials and can't reach MLflow.

## Hosted tools for sandbox projects

Use `project_tools` to declare what a project's code can call, apart from the models
that run the agents themselves. Leave out this section if the project needs no tools.
Campo gives each granted profile its own tool settings and allows traffic to the
declared gateway addresses and ports. Campo checks HTTP tool budgets but doesn't install
command-line tools.

First, name the connection under `connections` in `~/.config/campo/connections.yml`. For
example, `workload: { port: 4000 }` uses a gateway on the host. A connection can also
name a private endpoint, with the same address rules as a model connection. Keep
provider addresses and keys out of `project_tools`.

For HTTP tools, use LiteLLM 1.113.1 or later. Set `min_litellm_version` on the host
connection if your deployment needs a different floor. Enable budget reservation and set
`fail_closed_budget_enforcement: true` in LiteLLM. If readiness doesn't report this
setting, also set it to `true` on the host connection to confirm the gateway uses it.
Campo checks the running version, but can't read settings that readiness doesn't report.
Allow the grant key to read its own key and team details. If the public readiness
response omits the version, allow the grant key to read the detailed readiness route.

```yaml
project_tools:
  pipeline-llm:
    kind: http
    api: openai
    connection: workload
    models: [example-model]
    expect:
      max_budget_usd: 25
      max_parallel_requests: 4
    grants:
      lead: ./private/tools/llm-lead.key
```

Each grant names a declared identity or a role pool from the sandbox's staffing
settings. The identity wins over the role when both have a grant for the same tool. An
agent without a staffing identity gets no grant. No default grant exists. For each
grant, the operator creates a scoped gateway key and saves it in a private file
(`chmod 600`) outside Git. Give an absolute path or start it with `./` or `../`. Campo
saves the tool name, grant name, and absolute key path in the host sandbox record, not
the key itself.

For an HTTP tool, set a positive dollar budget and a positive limit on requests at the
same time. List the exact models for `api: openai`. For `api: passthrough`, give its
local `path` and a `check` with a `method` (`GET` or `HEAD`) and `path` that cost
nothing to call. The gateway owns the budget; these settings describe what to expect.
For `kind: cli`, set `command: codex`, pin an exact `npm:@openai/codex` package version,
list the models, and set `expect.max_parallel_requests` without a dollar budget. Use a
separate ChatGPT login for the tool and leave out `quota_group`. If the tool and a brain
model share a login, set the same `quota_group` on both and use the same Responses API
gateway. Configure that gateway to apply a rate limit to both keys when the shared login
hits its limit. The agent router learns of a rate limit from a brain run, not from a
standalone Codex command.

Campo installs the pin in each granted profile using the sandbox's package settings. Use
a package proxy or allow internet access for the install. The pin must be old enough for
the package policy. Campo skips npm install scripts and uses a lockfile to check package
integrity. For a tool named `codex`, run the `codex` launcher at
`$HERMES_HOME/campo-codex/codex/codex`. For another tool name, replace the middle
`codex` with that name. The launcher uses its own Codex settings, defaults to the first
model in `models`, and uses the tool's key without changing the agent model. Set the
model allowlist and request limit at the gateway.

Campo sets `CAMPO_TOOL_<NAME>_URL` and `CAMPO_TOOL_<NAME>_KEY` for each granted tool.
The name becomes uppercase, with dashes replaced by underscores.
`CAMPO_WORKLOAD_BASE_URL` and `CAMPO_WORKLOAD_API_KEY` refer to the first granted
OpenAI-compatible tool in file order. Keep `OPENAI_BASE_URL` and `OPENAI_API_KEY` out of
the worker profile. Those variables can change which gateway the agent itself uses. Set
them in the environment of the child process that needs them.

Run `campo-tool budget pipeline-llm` to see spend, budget limits, and remaining dollars
for your key and its project team. The command also shows reset times and rate limits
when the gateway reports them. It makes no paid requests and keeps your key private.
When the gateway can't price a request up front, it can let spending go over budget.
This includes pass-through requests. The extra spend can include the cost of requests
already in progress and spend the gateway hasn't recorded yet. Cap both the cost of one
request and the number of requests that can run at once. Subscription tools have no
dollar budget. Check the tool's responses for rate limits; the helper doesn't track past
requests.

Run `campo-tool run pipeline-llm -- python pipeline.py` to give that command the address
and key without changing the worker profile. The helper returns the command's exit code.
Leave out the tool name to use the default workload grant: `campo-tool budget` or
`campo-tool run -- python pipeline.py`. Naming a tool without a grant gives an error;
the helper doesn't fall back to another tool. Run commands you trust with the key.

Run `./campo sandbox preflight work work.yml` before applying, or let `apply` run these
checks. Each HTTP grant needs its own active key. Its dollar budget and request limit
must not exceed the tool's limits. Keys on the same gateway must share a project team
with a positive budget. The team budget caps shared spend; it need not match any one
tool's budget. A model key with no verified budget produces a warning.

After apply, run `./campo sandbox doctor work`. Doctor checks each ready worker's
profile and calls the health or model list route as that worker. It also checks that
workers without a grant lack its variables and that the route refuses a request without
a key. Doctor never lends another worker's key to run this check. For subscription
tools, Campo also checks the installed version, lockfile, and gateway settings. The
worker can change its own installation. Reapply to repair drift. Run doctor again after
restarting or resetting the sandbox.

To remove access, block the key at the gateway first. Then remove the grant or tool from
the file and apply again while the workers are idle. Campo removes its Codex
installation for that grant, clears the variables, and closes any gateway port that no
other setting still uses. All workers share the firewall rule. The gateway key, not the
firewall, limits who can use the tool. A restored snapshot or an older Campo release can
leave a copy of the key behind. Blocking the key at the gateway stops those copies from
working too. To rotate a key, replace the contents of its file and apply again.

### Record a hosted tool run

Use `config/schemas/run-record.schema.json` for each step you record. Save the JSON as
an issue document on the Paperclip task. Keep output files under `/opt/files/outputs`.
Link to the document from task comments. Don't paste the record, prompts, inputs, or
outputs into comments.

Use `control_plane.run_record` to build and check the record. Hash the exact bytes you
used and delivered. For a definition or snapshot already in JSON, `hash_json` sorts
object keys so their order doesn't change the hash. Use `hash_bytes` for the output
file. If a step produced no output, leave both its output path and hash null.

For a hosted step, use `build_gateway` with the tool's pin, the definition version and
hash, the input and output hashes, and the requests you saw. For an HTTP tool, record
the pinned model or, if the tool has no model, the endpoint version. For a command-line
tool, record the installed version and the pinned model if known. Set `key_alias` to the
gateway's public label, such as `pipeline-lead`, not the key, a key file, or an
authorization header. The label uses lowercase letters, digits, and dashes. Use null for
a command-line tool that has no LiteLLM grant.

Count each observed request, including retries and refusals. Add LiteLLM call IDs and
`x-litellm-response-cost` values when the gateway provides them. The record stores the
sum as a decimal string in dollars. Missing cost headers don't prove a request was free.
A budget refusal can also be a 429, so one request can count in both groups. Use the
call IDs to look up spend in LiteLLM, which keeps the official spend logs.

A reviewer needs their own grant to rerun a hosted step and uses the same project
budget. Mark any step that calls an LLM with `uses_llm: true`. These steps always use
metric replay. Before running the step, name the metrics to compare and set the largest
allowed absolute difference for each.

Pass `environment` to `build_run_record` to write a version 2 record. Without it, the
helper still writes version 1. Add the fields you have:

| Field              | What to record                                                                        |
| ------------------ | ------------------------------------------------------------------------------------- |
| `commit`           | The 40-character Git commit hash.                                                     |
| `lock_sha256`      | The SHA-256 hash of the exact `uv.lock` file bytes.                                   |
| `command`          | An array with the program name first, then one entry per argument. Leave out secrets. |
| `nondeterministic` | Set to `true` if repeated runs may produce different bytes with the same inputs.      |
| `queue`            | Set `system` to `pueue` and record the `group` and numeric `task_id`.                 |
| `tracking`         | Set `system` to `mlflow` and record the `experiment_id` and `run_id`.                 |
| `wall_seconds`     | The time the step took, in seconds.                                                   |

Before rerunning a `uv` project, check `lock_sha256`, then run `uv sync --frozen`.

For steps that don't call an LLM, use `replay.mode: exact` to compare output hashes. To
compare metrics instead, set `replay.mode: metrics` and
`environment.nondeterministic: true` in both records. Setting the flag still lets you
choose exact replay.

`compare_replay` checks the step definition, input, and tool pin. The commit, lockfile
hash, and command must match too, including which of those fields each record has. Job
IDs, run IDs, and timings can differ. For metric replay, output hashes can differ. The
comparison uses the original record's limits and fails if a metric is missing or null.
It reads metrics from the records, not from MLflow.

## Scheduled routines

Campo seeds agents with `wakeOnAssignment: true` and `intervalSec: 0`, so an empty task
queue leaves an open-ended goal idle. You can declare recurring Paperclip routines in
sandbox YAML under `routines` so Paperclip's built-in scheduler wakes the assigned
identity on a fixed cadence:

```yaml
routines:
  reassess-objective:
    title: Reassess open research objective
    assignee: lead
    cron: "*/30 * * * *"
    timezone: UTC
    priority: high
    description: |
      Review the current best validated result, remaining time and budget,
      and decide whether a stronger alternative experiment fits.
```

Each entry resolves `assignee` by `campoIdentity` (falling back to `campoRole: lead` for
`lead`). Re-applying reconciles routines by their slug marker without creating
duplicates, updates changed schedules in place, and pauses any Campo-managed routine
removed from YAML or set to `enabled: false`. User-created routines without a Campo
marker stay untouched.

## Standing team missions

A team can finish a curated epic while valuable work remains outside it. A standing
mission keeps a durable business outcome open after delivery. It sets an active window
and the discovery sources the lead may use:

```yaml
missions:
  reporting-accuracy:
    title: Reporting accuracy
    outcome: Exports match the source data
    assignee: lead
    sources: [operational_evidence, user_feedback, other_teams]
    starts_at: "2030-01-01T00:00:00Z"
    ends_at: "2030-03-01T00:00:00Z"
    first_check_at: "2030-01-02T00:00:00Z"
    materiality: "A discrepancy that changes a number a customer relies on"
```

Sources come from `issue_tracker`, `product_observation`, `operational_evidence`,
`user_feedback` and `other_teams`. Applying creates one standing-queue issue for the
lead. The issue carries the outcome, window and sources, plus a one-time check wake at
`first_check_at`. The queue starts in `in_progress` when the enabled flag is on and
inside its active window. Outside the window, or when disabled, the queue sits in
`backlog`. A later apply activates it when the window opens. Opening and closing never
happen by themselves. A queue moves when Campo applies the sandbox configuration again.
A window boundary takes effect on the next apply. A queue created or parked in `backlog`
carries no check. When a later apply activates it, Campo re-arms the `first_check_at`
wake if no check remains on the queue and the check time hasn't passed. If the check
time has passed, the queue activates without a wake. A queue assigned to a person
activates without a wake as well. It then waits for a human assignment or for other work
to finish. The lead waits for that wake, a human assignment, or other work finishing. It
doesn't poll sources. Free capacity alone doesn't justify starting work.

When the lead finds something, it reuses an existing open issue if one covers it.
Otherwise it opens a child issue under the queue, adds the evidence, chooses a solution,
and verifies delivery. If a finding is immaterial, it declines it on the queue with the
reason and waits for the next meaningful trigger. It schedules a new one-time check for
a known event, not on a fixed cadence. Re-applying updates the queue in place. Title,
description, assignee and priority follow the config. A `done`, `cancelled`, `blocked`
or `in_review` status from the lead or a person stays. Enable/disable and window
transitions move the queue between `in_progress` and `backlog`. The assignee stays with
a queue in review, assigned to a user, or under active work. A changed config assignee
takes effect when the queue is `backlog` or `todo`. Disabling a mission, or passing
`ends_at`, parks `in_progress`, `in_review`, `blocked` and `todo` queues in `backlog`.
It never parks `done` or `cancelled` queues. Removed missions park in `backlog` the same
way. `first_check_at` applies at creation. Changing it doesn't re-arm a check the lead
may have already handled. The queue stays open until the window ends.

Set `reporting` on each mission to choose how the lead records outcomes. The default,
`per_child`, records each finished child and the decision on the queue. For repeated
questions or data, the lead compares the new evidence, cost and unresolved needs.

In both alternatives, workers keep progress and results on their own task. For a blocker
or a request for judgment, they mark it `blocked` at once and say what they need.
Paperclip wakes the lead with `issue_child_blocked` unless the task is waiting on a
dependency. The lead still links reused issues and declines immaterial findings on the
queue. Both count as decisions. A follow-up needs no summary entry or follow-up of its
own. The lead records the decision it leads to.

`reporting: batched` (excerpt from the queue):

```text
Do not update the queue for each finished child. When you next work on this queue
for another reason, post one summary of outcomes for finished children and linked
issues that no earlier summary on this queue links to. Link each one. Skip empty
batches.
```

`reporting: decisions_only` (excerpt from the queue):

```text
A finished child with no question needs no acknowledgement. Write on this queue only
when you make or change a decision: continue, combine, switch approach, involve
another specialty or stop. Linking a reused issue and declining an immaterial finding
also count as decisions. Say why.
```

If Paperclip requires a comment on assignment or review, one short line suffices.
Neither mode requires a discovery pass when a child finishes without a question. These
settings change instructions, not wakes. Paperclip can still wake the lead on comments
or completion. A long-running child can delay a batch until the next queue turn. If the
window closes first, results stay on the tasks.

Check that your free-text `instructions` agree with the mode. The release check tests
for mission support, not for this key. An older guest ignores `reporting` and keeps the
`per_child` text. Run `mission-diff` to see the actual text before applying it. Remove
`reporting` before returning to an older CLI, which rejects the unknown key.
