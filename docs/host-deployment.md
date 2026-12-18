# Deploying Campo on a connected Linux host

Connected host mode runs Paperclip and Hermes directly on an existing Linux VM. You
don't need a nested sandbox VM or self-hosted Forgejo. Use this mode when your VM sits
on a cloud network, holds signed-in CLI tools, and uses an external Git host like
GitHub.

## Connected host mode vs. sandbox mode

Pick the mode that fits your trust boundary:

| Aspect         | Sandbox mode (`./campo sandbox`)                                    | Connected host mode (`./campo host`)                                  |
| -------------- | ------------------------------------------------------------------- | --------------------------------------------------------------------- |
| Isolation      | Local Lima VM, private Docker networks, and outbound firewall rules | Host OS, cloud network rules, and Git host branch protection          |
| Git host       | Self-hosted Forgejo inside the sandbox                              | External Git host (`github`, `forgejo`, or a custom provider)         |
| Hermes runtime | Docker slots inside the sandbox                                     | User systemd units (`runtime: host`) or Docker (`runtime: container`) |
| Host tools     | Mounted input/output paths and allowlisted gateways                 | Inherited from your Linux user in `runtime: host` mode                |
| Best fit       | Untrusted runs, offline tests, and clean-room checks                | Developer or cloud VMs with live CLI tools, APIs, and GitHub PRs      |

> [!IMPORTANT] In `runtime: host` mode, Hermes runs under your Linux user account and
> shares that account's tools, network routes, and logins. Rely on host network rules,
> scoped tokens, and independent Git host reviews rather than container isolation.

## Prerequisites

Install these tools on the Linux host before running `./campo host apply`:

1. Docker Engine with the Docker Compose plugin.
2. Python 3.12+ with the Campo virtual environment installed.
3. The `hermes` CLI on `PATH` (or a full path in `hermes.executable`) and signed-in
   model subscriptions when using `hermes.runtime: host`.

## Quick start

1. Copy the starter file outside the repository:

   ```bash
   cp examples/host/connected-vm.yml ~/campo-host.yml
   ```

2. Edit `~/campo-host.yml` to set your `name`, `models` catalog (`default_model` and
   `hermes.profiles`), and `git_provider` repository. Each profile can pick a key from
   `models`, omit `model` to inherit `default_model`, or declare an inline
   `{provider, name}` mapping. Keep tokens in environment variables or `0600` files
   outside the YAML.

3. Preview the plan without writing files:

   ```bash
   ./campo host plan ~/campo-host.yml
   ```

4. Write Compose files, `0700` `HERMES_HOME` folders, `0600` secret files, and systemd
   user units, then start the stack:

   ```bash
   ./campo host apply ~/campo-host.yml
   ```

   Pass `--render-only` to write and inspect all files before starting Docker or
   `systemd --user`.

5. Check binaries, Paperclip health, Hermes ports, and Git host token status:

   ```bash
   ./campo host doctor ~/campo-host.yml
   ```

## Choosing a Hermes runtime

Set `hermes.runtime` in your host YAML to pick how Hermes runs:

- **`runtime: host` (default):** Writes one Linux user systemd unit per identity
  (`campo-hermes-<name>-<profile>.service`) with a private `0700` `HERMES_HOME` folder
  (`config.yaml`, `SOUL.md`, and `0600` `gateway.env`). Each identity keeps its own
  model and state while sharing host CLIs and MCP servers.
- **`runtime: container`:** Writes `hermes/compose.yaml` using the pinned
  `ghcr.io/henss/campo/hermes-managed` image and mounts each profile at `/opt/data`.
  Pick this for container filesystem bounds and uniform image upgrades.

## Reaching native host Hermes from Docker Paperclip

Paperclip runs in Docker Compose with `extra_hosts: [host.docker.internal:host-gateway]`
and binds its UI to `127.0.0.1:<port>`.

By default, `hermes.listen_host` stays on `127.0.0.1`, so Campo opens no extra network
interface. On Linux, containers on a Docker bridge reach the host via the bridge gateway
IP, not host loopback. To let Docker Paperclip call native host Hermes:

- Set `hermes.listen_host` to your Linux Docker bridge gateway IP (such as `172.17.0.1`)
  to let bridge containers reach the port.
- Avoid `hermes.listen_host: 0.0.0.0` on a VM with a public or shared network interface.

## Connecting an external Git host

Connected hosts don't install Forgejo. Set `git_provider` to `kind: github` (or
`forgejo` for an existing server) and supply a scoped token via `GITHUB_TOKEN` or a
`0600` `token_file`.

Live scorecards and pull-request review sync use the same Git host adapter:

```bash
./campo advisory collect \
  --paperclip-url http://127.0.0.1:3100 \
  --git-provider github \
  --company-id <company-uuid> \
  --repository your-org/your-repo
```

## Built-in Campo rules, skills, and review sync

By default (`hermes.include_campo_rules: true`), `./campo host apply` brings the Campo
operating discipline onto the VM alongside Paperclip and Hermes:

- **Profile rules (`SOUL.md`):** Combines each profile's custom instructions with the
  Campo reuse-first rule, plain-English writing rule, and role brief (including the
  four-lens checklist for `role: reviewer`).
- **Native Hermes skills (`skills.external_dirs`):** Writes `campo-paperclip` (native
  Paperclip REST API reporting with `X-Paperclip-Run-Id`) and `campo-quality` (reuse and
  pull-request checklist) into `<state_dir>/skills` and mounts them as `:ro` in
  `runtime: container`.
- **Pull-request review sync timer (`delivery:`):** Enable `delivery:` with your
  Paperclip `company_id`, `project_id`, `reviewer_pool`, and a `0600` `env_file` to
  install `campo-delivery-<name>.timer` (every two minutes by default). It runs
  pull-request review sync and role-pool routing against your configured `git_provider`.
- **Target repositories:** Copy `examples/repository/` (`AGENTS.md`, `GLOSSARY.md`,
  `.vale.ini`, `.github/pull_request_template.md`, and `.github/workflows/`) into the
  project repositories your VM team works on.

## Optional MCP servers

Add `mcp_servers` to any entry under `hermes.profiles` to register Streamable HTTP MCP
endpoints inside that identity's generated `config.yaml`. Campo accepts remote
`https://` endpoints or loopback `http://` endpoints without embedded credentials, and
supports Hermes's native `tools.include` / `tools.exclude` allowlists and `resources` /
`prompts` toggles.

For example, to let a Lead or Architecture profile query your role benchmark mixes in
`config/catalog/role-mixtures.yml` during hiring or model reviews without write access:

```yaml
hermes:
  profiles:
    - id: lead
      name: Lead Engineer
      role: lead
      port: 8642
      model: codex
      mcp_servers:
        priors:
          url: https://mypriors.com/mcp
          tools:
            include:
              - data_status
              - list_benchmarks
              - get_benchmark
              - list_models
              - get_model
              - rank_models
              - pareto_frontier
              - compare_models
              - get_mix
              - index_link
            resources: false
            prompts: false
```

Running `./campo host apply` writes `mcp_servers` into each profile's `config.yaml` and
keeps it across upgrades.

## Connecting Zulip channels

Enable `zulip:` in your host YAML to connect Hermes identities to an existing Zulip
workspace for human-to-agent direct messages and mixed human-and-agent channels:

```yaml
zulip:
  enabled: true
  url: https://zulip.example.internal
  streams: [engineering, architecture]
  allowed_users: [owner@example.com]
  chatmode: oncall
  dm_policy: allowlist
  allow_agent_mentions: true
```

Add `zulip: { email: <bot-email> }` under each participating entry in `hermes.profiles`,
and store that bot's `ZULIP_API_KEY=...` inside the profile's `0600` `env_file` instead
of putting secrets in YAML. `./campo host apply` configures quiet Zulip display
defaults, isolates Hermes session state per Zulip topic, sets
`ZULIP_REQUIRE_MENTION=true` for `oncall` mode so bots wait for `@mention` in shared
channels, and adds sibling Zulip-enabled bot emails to `ZULIP_GROUP_ALLOW_FROM` when
`allow_agent_mentions` stays true while limiting direct messages to `allowed_users`.

If Hermes runs directly on the host (`hermes.runtime: host`), install the Zulip platform
adapter (`niyazmft/zulip-hermes-integration`) into `~/.hermes/plugins/platforms/zulip`
(or each profile's `plugins/platforms/zulip` folder). Container mode
(`hermes.runtime: container`) bundles this adapter inside `hermes-managed`. Run
`./campo host doctor ~/campo-host.yml` to check Zulip reachability, plugin files, and
profile environment files.

### Acting on Paperclip from Zulip

To let Hermes identities inspect or update Paperclip issues directly during Zulip
conversations, configure shared workspace identifiers under `paperclip:` and enable
role-scoped Paperclip MCP access on each participating profile:

```yaml
paperclip:
  company_id: "00000000-0000-4000-8000-000000000001"
  project_id: "00000000-0000-4000-8000-000000000002"

hermes:
  profiles:
    - id: lead
      role: lead
      port: 8642
      model: codex
      env_file: ~/.config/campo/lead.env
      paperclip:
        agent_id: "00000000-0000-4000-8000-000000000011"
        mcp_enabled: true
      zulip:
        email: lead-bot@zulip.example.internal
```

Each profile uses its own persistent `PAPERCLIP_API_KEY=...` stored inside its `0600`
`env_file`, never inline in YAML. `./campo host apply` wires the native stdio
`@paperclipai/mcp-server` (`paperclip-mcp-server`) into each enabled profile's
`config.yaml` with a role-scoped `tools.include` allowlist (`lead`, `engineer`,
`reviewer`, `secretary`, or `readonly` for unrecognized roles). Every preset omits raw
`/api` pass-through requests (`paperclipApiRequest`) and approval decisions
(`paperclipApprovalDecision`) so chat turns keep Paperclip governance and role
boundaries intact.

When `hermes.include_campo_rules` stays enabled, Campo also writes collaboration
guardrails into each profile's `SOUL.md` and `campo-paperclip` skill:

- Separate brainstorming from action: treat open questions in Zulip as discussion until
  someone confirms a task plan or asks the agent to act.
- Record and deduplicate `Origin:` links: include
  `Origin: Zulip #<stream> > <topic> (msg <id>, <url>)` on issues created from chat,
  check open issues for that marker before creating another task, and report status back
  to the same Zulip topic.
- Guard boundaries: include `X-Paperclip-Run-Id` on Paperclip heartbeat writes while
  omitting it on Zulip-triggered turns that authenticate with a persistent agent API
  key, keep bot-to-bot follow-ups bounded, and request operator approval before changing
  budgets, permissions, or security rules.

Operators still complete three manual setup steps once per agent: create a persistent
agent API key in Paperclip, place `PAPERCLIP_API_KEY=...` inside that profile's `0600`
`env_file`, and install `@paperclipai/mcp-server` (for example with
`npm install -g @paperclipai/mcp-server`) on the host when running
`hermes.runtime: host`, or bundle it in `hermes.image` when using
`hermes.runtime: container` without a pre-installed `paperclip-mcp-server` binary.

## Upgrades and secret preservation

To upgrade Paperclip or apply YAML edits:

1. Pull the latest Campo release.
2. Re-run `./campo host apply ~/campo-host.yml`.

Re-applying updates Compose files, `config.yaml`, `SOUL.md`, and systemd units. It keeps
existing `0600` secret files (`paperclip/.env` and each profile's `gateway.env`) and
Docker volumes intact.

When `state_dir` isn't set in your YAML file, Campo places runtime state under
`$XDG_STATE_HOME/campo/hosts/<name>` (typically `~/.local/state/campo/hosts/<name>`). If
an earlier install stored its files under `~/.local/share/campo/hosts/<name>`, move that
folder to `~/.local/state/campo/hosts/<name>` or set `state_dir` explicitly before
running `./campo host apply` so the upgrade keeps existing secrets and services instead
of initializing an empty directory.

## Keeping private overlays outside core Campo

Open-source Campo ships host deployment, runtime modes, and standard Git host adapters
(`forgejo` and `github`). Keep cloud templates (Terraform, Bicep, or Ansible), company
login wiring, and private Git host adapters in a separate private repo. Custom adapters
plug in via `control_plane.git_provider.register_provider()` without forking Campo.
