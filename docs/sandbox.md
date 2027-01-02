# Work in a persistent Campo sandbox

Install Git, Python 3.11 or newer, [Lima](https://lima-vm.io/docs/installation/) 2.3 or
newer and QEMU on a Linux x86-64 machine with hardware virtualization. Keep at least 28
GiB free. The Ubuntu guest has 3 CPUs, 8 GiB of memory and a 64 GiB disk that grows as
needed. The first run needs internet access to download the guest, upstream packages and
images. Install `limactl` on your normal command path. Set up Python once from the Campo
Git checkout.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements-sandbox.txt
```

Run `./campo` from the checkout. It uses `.venv` when present. Campo looks up a sandbox
by name in `~/.local/state/campo` and sets Lima's state path. If your system sets
`XDG_STATE_HOME`, Campo uses its `campo` subdirectory. Sandboxes with different names
can run side by side. A new sandbox avoids the loopback ports saved for stopped ones.
Commands for different sandboxes take turns, so a long `apply` delays commands for the
others.

If you keep Campo state on a separate disk, a directory link from `~/.local/state/campo`
can point to the existing state directory. Keep the saved settings and VM data together.

## Start and give the agent a brief

Campo builds its pinned Paperclip image from the
[shared runtime recipe](../components/build/README.md). The image includes the Hermes
Gateway workspace handoff and managed profile updates. The first install builds it
locally. A prepared disk or upgrade bundle includes it.

When a sandbox builds its tools, it saves Ansible collection archives locally. The host
keeps a copy beside the upgrade bundles so a new builder can install them offline while
`requirements.yml` stays unchanged. Missing archives or changed pins require access to
GitHub. Campo retries failed collection downloads twice before stopping.

Start an OpenAI-compatible model server on the sandbox host. Bind it to loopback and
serve a model that supports tool calls. For Ollama, port 11434 is the default. Download
your chosen model before you start. Set its exact name and port in the YAML.

Save the settings outside the Campo checkout so you can keep them when you update Campo.

```sh
mkdir -p "$HOME/.config/campo/sandboxes"
cp examples/sandbox/local-model.yml "$HOME/.config/campo/sandboxes/work.yml"
```

Edit `work.yml` to match your model server. Preview the settings if you like, then
create the sandbox and get the sign-in details.

```sh
./campo sandbox review work "$HOME/.config/campo/sandboxes/work.yml"
./campo sandbox preflight work "$HOME/.config/campo/sandboxes/work.yml"
./campo sandbox apply work "$HOME/.config/campo/sandboxes/work.yml"
./campo sandbox credentials work
```

`preflight` checks the host and the sandbox file in seconds and changes nothing. Each
line reads `PASS` or `FAIL`, and a `FAIL` names its fix:

- This login can open `/dev/kvm`. If you joined the `kvm` group after this login began,
  it says to log out and back in, because a group change reaches new logins alone.
- Lima and QEMU are on your `PATH`.
- The host has the CPUs and memory that `vm` asks for, and before the first boot, 28 GiB
  free for the guest and images. Low free memory is a note, not a failure, because QEMU
  takes memory as the guest uses it.
- Every shared folder exists, doesn't overlap another sandbox, and opens for the users
  agents run as.
- Every configured model route answers with its model. If the server reports less
  context per slot than `context_window`, preflight prints a warning but still passes;
  servers without context fields can leave them out.

`apply` runs the same checks before it changes anything, so a problem stops it in
seconds rather than late in a cold start. Checks that need running agents, such as
writing the outputs folder as each worker, run in `campo sandbox doctor`.

The model server receives the prompts, file excerpts and task data you send to the
agent. Use a local endpoint you trust. Campo connects to its `/v1` API without a
provider credential.
[Lima maps host loopback](https://lima-vm.io/docs/config/network/user/#host-ip-19216852)
to `192.168.5.2` inside the VM. Campo checks the model from Hermes on each `up`. The
guest firewall admits that host port from the Hermes container. The first repository
import closes general outbound access and keeps that route available. Leave out model
settings to create a sandbox without an agent. Use a separate sandbox if you want to add
or remove the agent. You can change the endpoint, model, port or credential in place.

Open the printed sign-in URLs using the output from `./campo sandbox credentials work`.
Zulip uses a guest-generated certificate for `chat.campo.localhost`. Trust it for that
local site when your browser prompts.

Paperclip starts with the **Campo Sandbox** company and an empty task list. With a model
configured, a new sandbox creates the **Sandbox** project and its lead, **Campo Agent**.
Managers can hire within their own reporting line. Paperclip's company settings control
reporting depth and direct reports, also for a hire that you approve yourself. Campo
starts an isolated Hermes worker when a hire needs one and tears down the worker slot's
containers when you run `campo sandbox staff remove`, freeing its ports for later hires
while keeping its profile archive for audit. Each worker has its own profile store and
credentials. To talk to the lead, send **Campo Agent** a direct message in Zulip.

Import your [project repository](#import-and-export-repositories-with-forgejo) before
hiring teammates who need access to it. Create a task in the **Sandbox** project, assign
it to **Campo Agent**, and set the status to `Todo`. Describe the outcome, constraints
and how you want it checked. Paperclip includes the workspace repository and branch when
it sends work to Hermes. The lead can delegate implementation and review, and you can
read the task trail in Paperclip. The model decides how to handle the brief.

You can also send the brief from the command line. Campo signs in to Paperclip as the
owner, creates the task in the **Sandbox** project and assigns it. Use `lead` or a team
agent's name. Running the same command again returns the task it created.

```sh
./campo sandbox task work --to lead --title "Plan the next release" --body-file brief.md
./campo sandbox task work --comment-on CAM-16 --body-file answer.md
```

The command creates tasks and adds comments in the sandbox project, and nothing more.
Change, close or delete tasks in Paperclip. Use `--body-file -` to read the text from
standard input.

For ongoing work on Campo itself or a maintenance project, use one of the
[organization seeds](development-organization.md#start-the-team).

The lead gets one hour per Paperclip run from the
[shared timeout default](configuration.md#native-organization-reconciliation). To change
it, set **Timeout seconds** in the agent's Hermes Gateway settings.

## Open a sandbox from another device

Set up private browser access once on the Campo host. New sandboxes inherit the host
settings. `apply` prints the HTTPS landing page and app URLs. Use
`./campo sandbox credentials NAME` to see the same URLs and the sign-in details. Save
each app's credentials under its hostname in your password manager.

Set up [Caddy 2.11 or newer](https://caddyserver.com/docs/install) once on the Linux
host running Campo. Run it as the trusted operator who runs the sandbox CLI. Copy the
[example `Caddyfile`](../examples/sandbox/Caddyfile) to a private directory with mode
`0700` and create its `sites` subdirectory. Edit the example with the host's private
listen addresses, the allowed operator addresses and a TLS certificate for the sandbox
DNS suffix. Start it with `caddy run --config /srv/campo-browser/Caddyfile` or run that
command under your service manager. Keep its Unix admin socket inside the same
directory. This is a shared listener for all sandboxes on the host.

Save the `access` block from [the browser YAML example](../examples/sandbox/browser.yml)
in `$HOME/.config/campo/connections.yml`, or in `$XDG_CONFIG_HOME/campo/connections.yml`
if you set `XDG_CONFIG_HOME`. Fill in the DNS suffix, HTTPS port and Caddy directory.
Point private DNS for the suffix at the listener. A wildcard certificate for
`*.sandbox.example.com` covers the landing page at `open-work.sandbox.example.com` and
the app names, such as `paperclip-work.sandbox.example.com`. Use a certificate your
devices trust. Set `port` to an available high port when another service owns `443` or
when Caddy runs without permission to bind a low port. Use the same port in the fallback
site in your `Caddyfile`.

```sh
./campo sandbox apply work "$HOME/.config/campo/sandboxes/work.yml"
./campo sandbox credentials work
```

Use `access: false` in a sandbox's YAML to keep its URLs on the sandbox host. Set a full
`access` block to use a different ingress. Campo keeps the browser addresses saved for
existing sandboxes when you change the host default.

Every app uses the same destination port and its own hostname. Keep the application
ports on loopback. Browser access also works over a private LAN without Tailscale.

For Tailscale, point private DNS at the ingress host's Tailscale address. If your
Tailscale policy needs a grant, add one for the operator group and ingress host. This
example uses a group and a tag. Replace them with your own selectors, or use the ingress
host's Tailscale IP for `dst`.

```json
{
  "src": ["group:campo-operators"],
  "dst": ["tag:campo-ingress"],
  "ip": ["tcp:8443"]
}
```

The same grant covers every sandbox hostname on that listener. If you also use the Caddy
source allowlist, include the operator devices' Tailscale IPs there.
[Tailscale grants](https://tailscale.com/docs/reference/syntax/grants)

`stop` removes the routes and `up` restores the same URLs. `destroy` also removes the
routes. If Caddy is offline, Campo removes the saved routes so Caddy can start without
them. Choose browser origins when you create the sandbox. The apps store these URLs for
sign-in and links. Use a fresh sandbox to adopt browser access. Hermes provisioning
endpoints and the Hindsight data plane stay on their internal routes.

On resume, Hermes can start before Zulip accepts connections. If you configured a model
and the lead stops replying in Zulip, wait until you can sign in to Zulip and any active
Paperclip tasks finish. Then restart the lead's Hermes container from the Lima host and
send a fresh message in Zulip. Replace `work` with your sandbox name.

```sh
LIMA_HOME="${XDG_STATE_HOME:-$HOME/.local/state}/campo/vm" \
  limactl shell campo-work docker restart campo-sandbox-hermes-campo-agent-1
```

## Pause, resume or remove the sandbox

```sh
./campo sandbox list
./campo sandbox status work
./campo sandbox stop work
./campo sandbox up work
./campo sandbox destroy work
```

During first install, `status` can run alongside `apply`. It shows the last guest
install step and whether setup is still running, once the guest installer is available.
If setup stops before it finishes, rerun `apply`.

Before you reboot the host, run `./campo sandbox stop work`. Campo waits up to 10
minutes for current Paperclip runs to finish. If they're still active or Campo can't
check them, the sandbox stays up. Use `--drain-timeout 900` to wait longer for work to
finish, or `--drain-timeout 0` to check once. If you can risk cutting work short, use
`--force` to skip the wait. Paperclip may ask you to review interrupted work.

After the host comes back, run `./campo sandbox up work` to start the saved sandbox. If
you use a [Runner VM](#start-the-runner-virtual-machine), `up` also creates it again,
and waits up to 10 minutes for it to come online. Stopping keeps your data. A sudden
loss of power can cut a run short.

```sh
./campo sandbox doctor work
```

`doctor` checks a running sandbox without changing configuration, repository or issue
state (it signs in as the Paperclip owner, which establishes a server-side session to
read project and agent state). It reads the same expectations that `apply` sets up and
exits 0 when all pass. When one fails, it exits 1 and prints the service, the role or
object, the capability and the fix. It checks:

- The standing lead's Forgejo access, read from the guest timer's saved status. Doctor
  doesn't read the token or try to replace it. A check older than 30 minutes isn't
  evidence of current access. The timer doesn't check managed teammate profiles yet.
- The Paperclip review gate: the project has an active lead and an independent reviewer,
  and the merge allowlist restricts `main` to the owner. Without a reviewer, `in_review`
  returns HTTP 422.
- Ready managed teammates: doctor compares each live Hermes profile with the model that
  Paperclip records (`campoModel`). If Paperclip has no model, it checks the seeded
  assignment or the sandbox default. A missing catalog entry or a profile that differs
  from the expected model fails the check.
- Check-environment readiness: when `config/catalog/check-image.yml` exists in the
  revision, doctor verifies the pinned check image on the Runner VM (when the pin file
  is absent, doctor prints `SKIP` with a fix line instead of `PASS`). The Runner VM has
  no inbound Docker path. Doctor finds it from the setup recorded when `runner create`
  started it. `runner create` writes that record before the VM starts. Doctor passes the
  check when the recorded check image matches the pin and the VM runs. An unreadable
  running state prints `SKIP` instead of `PASS`. Doctor never probes the sandbox's
  Docker host: the sandbox doesn't load the image there. It also checks that the
  Runner's Docker host isn't the workers' host. `CAMPO_RUNNER_DOCKER_HOST` overrides the
  recorded setup with a `docker -H` probe, and `CAMPO_WORKER_DOCKER_HOST` (or
  `DOCKER_HOST`) names the workers' host. When both name the same host, or the workers
  use the default socket the Runner also uses, doctor fails. When neither a recorded
  Runner VM nor `CAMPO_RUNNER_DOCKER_HOST` is available, doctor prints `SKIP` with a fix
  line instead of a `PASS`. A skip doesn't fail the run.
- The delivery reconciler, when the sandbox's `delivery:` block enables it: doctor
  verifies `campo-delivery-reconcile.timer` is active and
  `private/delivery/delivery.env` exists with mode `0600`, naming the object and the fix
  when the timer is down or the file is missing or readable by group or other. A sandbox
  whose delivery block is absent or `enabled: false` prints `SKIP`, so a sandbox that
  never asked for the reconciler still passes.

Doctor doesn't run `mise run check`; the check image does. It never runs the recovery
drills, which change state. Those run in the disposable test suite
(`tests/test_recovery_drills.py`, see `docs/quality.md`).

`list` shows the sandboxes in your local Campo registry, including stopped VMs and those
with unfinished changes. Use `status NAME` for details about one sandbox.

`stop` keeps the disk. `up` resumes the VM using its last applied revision and model
settings and checks the local web addresses again. It uses the key stored in the VM.
Keep the model server running if you want the agent to work. Export work you want to
keep before `destroy`, which deletes the disk, repositories and credentials after
confirmation. Add `--yes` to delete without a prompt. Lima may keep the downloaded
Ubuntu image in its cache.

## Keep team notes

Every new sandbox has a Markdown vault. Hermes workers can open it at `/opt/knowledge`
(`$CAMPO_VAULT`). Start at `Index.md`. Use the vault for decisions, handoffs and
procedures the team can share. Each agent keeps its own workspace, credentials and
memory.

With normal file permissions, teammates can read each other's notes and write their own.
Add a linked follow-up to preserve the original note. Keep credentials and private
material out of the shared vault.

Before removing the sandbox, export the vault to a new folder on the host.

```sh
./campo sandbox vault export work --out "$HOME/campo-work-notes"
```

In Obsidian, choose **Open folder as vault** and select that folder. The export is a
copy and excludes Obsidian's local settings. Stop and resume preserve the guest vault.
Older sandboxes keep their original layout.

### Keep the vault through a rebuild

Create a dedicated directory on the sandbox host. Add it to the sandbox YAML:

```yaml
vault:
  path: /srv/campo-knowledge/development
```

The directory must exist. Use a directory for this team, outside your personal vault,
host checkout and sandbox state. Give each sandbox its own directory. Campo refuses a
directory that another sandbox on the host already mounts, or one inside or above it.

Run `campo sandbox apply` to attach the directory. To switch directories, change the
path and apply again. To detach, remove the `vault` block and apply. Campo waits for you
to finish any active Paperclip work before restarting the same VM with the new mount.
Hermes still uses `$CAMPO_VAULT`. On detach, it returns to the sandbox's own vault. Each
vault keeps its own files. If you need notes from the sandbox's original vault in the
new one, export them before attaching and copy the notes you want to keep there.

The host directory also stays in place when you destroy the sandbox. Apply the same YAML
to attach it to a replacement.

On the host, back up the directory with your other project data. For Obsidian on another
device, share the directory with Syncthing and open the local copy as a separate vault.
Use **Send & Receive** for both copies and add `/.obsidian` to each
[`.stignore` file](https://docs.syncthing.net/users/ignoring.html) so editor settings
and plugins stay local. Use a private connection and keep versioned backups. Sync
carries deletions as well as additions.

Host deployments can set `stack_shared_vault: true` in the Ansible inventory to create
the vault under `stack_root/knowledge/vault` and mount it into the managed Hermes
workers on that host. Use one deployment account to read or back up that folder.
Separate hosts have separate vaults.

## Share files with agents

Agents hand small files to each other as Paperclip attachments on the task. For a large
dataset the operator drops in, or a deliverable the operator wants to inspect on the
host, tell the sandbox which two folders to share instead:

```yaml
files:
  inputs: /srv/campo-files/development/inputs # the agent reads these
  outputs: /srv/campo-files/development/outputs # the agent writes these
```

Both folders must already exist on the host. A relative path resolves next to the
sandbox file, the same way `vault.path` does. Omit either key to leave that folder
unshared. A sandbox with no `files` block changes nothing: no mount, no environment
variable and no restart.

| Folder          | The operator puts files here | The agent sees                          | Mode       |
| --------------- | ---------------------------- | --------------------------------------- | ---------- |
| `files.inputs`  | at the host path             | `/opt/files/inputs` (`$CAMPO_INPUTS`)   | read       |
| `files.outputs` | at the host path             | `/opt/files/outputs` (`$CAMPO_OUTPUTS`) | read/write |

With [split sandbox networks](configuration.md#split-sandbox-networks), Campo adds
`/opt/files/staging` (`$CAMPO_STAGING`). Research workers can write there; private
workers can read staging but can't write to it. Doctor uses each worker's user ID to
check its mounts. It checks that research workers lack inputs and outputs, and that
private workers can read staging but can't write to it. With
[split sandbox networks](configuration.md#split-sandbox-networks), Doctor also checks
where each slot runs: a research slot must sit on the `campo-research` bridge with the
guest resolver, and a private slot must share Paperclip's network.

With
[private MLflow experiment tracking](configuration.md#private-mlflow-experiment-tracking),
Campo runs MLflow on `campo-team` with `--artifacts-destination /data/artifacts` and
provisions `MLFLOW_TRACKING_URI`, `MLFLOW_TRACKING_USERNAME`, and
`MLFLOW_TRACKING_PASSWORD` on private-zone workers. Research workers get no tracking
credentials, and `campo sandbox doctor` checks MLflow health and research-worker
isolation.

Nothing outside those two folders is reachable, and the agent can't write to inputs:
Campo marks the VM share `ro` (no writes) and binds the container path `:ro` as well. An
outputs folder belongs to one sandbox at a time, so two sandboxes can't write the same
files by accident. A sandbox may not claim a folder inside or above another sandbox's
folder, or one inside the Campo sandbox state directory.

Run `campo sandbox apply` to attach the folders. Change a path and apply again to move
it; remove the key and apply to detach it. Detaching keeps the files where they are.
Campo waits for you to finish any active Paperclip work before it restarts the same
virtual machine, then the folders stay attached across stop and resume.

```sh
./campo sandbox files work
```

`files` prints each folder, where the agent reads it, whether the VM mounts it yet, and
a warning when a folder is missing, when an entry in the folder's top two levels is out
of reach for the agent's user, or when less than 10 GiB is free. Agents run as users
other than the one that runs Campo, so a folder that opens for you can still shut them
out. `campo sandbox doctor` checks those entries and writes one short probe file to each
folder to confirm that inputs refuse it and outputs accept it.

An outputs folder is where an agent can fill a disk, so watch the free space the status
command reports and prune old results. Campo opens an attached outputs folder to every
user and sets the sticky bit, so agents that run as different users can all write there
and can't remove each other's files. Keep credentials and private material out of shared
folders; anyone who can read the folder on the host can read them.

### Share files between workers

Each worker runs as its own user, and files it creates are readable by teammates but not
writable by them. So each worker writes in its own folder, which `$CAMPO_OUTPUT_HOME`
names:

| Worker              | `$CAMPO_OUTPUT_HOME`            |
| ------------------- | ------------------------------- |
| the lead            | `/opt/files/outputs/lead`       |
| a hired worker slot | `/opt/files/outputs/slot-<uid>` |

A worker creates its folder on first use, so the folder belongs to that worker. Every
worker can read every folder. To build on a teammate's file, copy it into your own
folder and change the copy; the agent briefs say so. On the host, the operator finds
each worker's results in the folder of the same name.

`campo sandbox doctor` checks this as each running worker: it creates the worker's
folder, writes a probe file there and lists every teammate's folder. A `FAIL` names the
worker and the folder it couldn't use.

Host deployments declare the same two folders in the Ansible inventory:

```yaml
stack_files_inputs: /srv/campo-files/development/inputs
stack_files_outputs: /srv/campo-files/development/outputs
```

The deployment creates the outputs folder, requires the inputs folder to exist, and
binds both into the managed Hermes workers on that host.

Use attachments when the file belongs with the task: a report, a patch, a screenshot.
Use a shared folder when the file is too large or you have a set of data files for the
task, or when an agent keeps producing new versions of it. Either way the repository
stays for source code, not for data or deliverables.

## Change settings or adopt an older sandbox

Existing sandboxes keep their layout when upgraded. Create a new sandbox to use the
default team setup.

Edit and apply your YAML. Use `review` if you want to preview the diff. CPU and memory
changes restart the VM. Choose the disk size and optional `vm.base` when you create the
VM. Wait for active runs to finish before applying a model change. Campo updates the
existing Hermes profiles and keeps their data. Reapply the YAML to pick up a key change.
The review diff never reads keys. Omitting `revision` keeps the applied commit. If the
first apply stops partway through, retrying uses the commit it saved for that install.
On a slow host, add `--install-timeout 3600` when you apply or retry. The option takes
300 to 7200 seconds and defaults to 1800. It sets the time limit for each long setup
command, not for the whole apply. A larger value also gives the VM, Paperclip and Hermes
more time to start. You can change the flag on retry without editing the YAML.

```sh
./campo sandbox review work "$HOME/.config/campo/sandboxes/work.yml"
./campo sandbox apply work "$HOME/.config/campo/sandboxes/work.yml"
```

If an older sandbox has no settings file, export its saved settings as YAML and apply
them to the same name. This keeps the existing VM and service ports without changing the
release or needing the original key file.

```sh
mkdir -p "$HOME/.config/campo/sandboxes"
./campo sandbox review work > "$HOME/.config/campo/sandboxes/work.yml"
./campo sandbox apply work "$HOME/.config/campo/sandboxes/work.yml"
```

### Limit each worker's memory and processes

Each sandbox worker has its own limits. These defaults leave room above the 857 MiB peak
measured during a run with a Git clone and the 89 tasks seen on a busy worker. To change
them, set any of these fields in your sandbox YAML:

```yaml
worker_limits:
  mem_limit_mib: 1536
  pids_limit: 512
```

Use whole numbers of at least 512 MiB and 128 tasks. An idle worker uses about 306 MiB
and 66 tasks. Docker counts threads as well as processes. Campo sets `memswap_limit`
equal to `mem_limit` so workers can't use extra space in swap.

By default, workers have no memory reservation. On cgroup v2, a reservation protects
worker memory at the expense of shared services like Paperclip. To opt in, set
`worker_limits.mem_reservation_mib` to a whole number from 6 MiB up to the memory limit.

Run `campo sandbox apply` while workers are idle. During a release upgrade, apply waits
for Zulip to become healthy before Paperclip recreates workers. This keeps worker
startup from competing with Zulip on small VMs. The first apply after the upgrade
recreates each worker once. Later applies leave unchanged workers alone. Later hires get
the same settings. Remove the section and apply again to restore the defaults. These
settings leave the limits for the lead, stores and Dashboards unchanged. Busy workers
together can still exhaust the VM.

### Stop idle workers to save memory

Managed Hermes sandboxes park idle workers by default when `agent_approvals` is `off`.
Campo checks the running Paperclip image against the published build for this release.
If the build is missing or the image doesn't match and you haven't set `enabled`, Campo
warns you, leaves parking off and finishes the apply. Apply again with the matching
image to turn it on.

If you set `enabled: true`, the same problem stops the apply. Use the matching image and
apply the same file again. A first install can't switch to a changed file. To change it,
destroy the incomplete VM and install again.

A release without worker parking still applies if you haven't turned parking on.

After 15 idle minutes, Paperclip can stop workers outside the warm pool. This pool keeps
the workers you used last running to avoid delays on their next turn. Its default size
depends on `vm.memory_gib`: 2 workers up to 16 GiB, 4 from 17 through 24 GiB and 6 above
24 GiB. To park every eligible idle worker, set `warm` to zero:

```yaml
worker_parking:
  warm: 0
```

Set `idle_minutes` in the same section to change the idle time. Board heads, the
Secretary and research workers stay on outside this pool. Even after you turn the board
off, connected workers stay on until you retire them.

Workers of paused agents also stop after the idle time and don't use a place in the warm
pool. After you resume an agent, its worker starts with the next turn. If you pause an
agent before its setup finishes, its worker stays on.

Paperclip skips workers with queued or running turns. Campo also skips workers while
someone uses their Dashboard. A new turn may take longer while the worker starts.
Parking can stop background jobs left behind after a turn and timers inside Hermes.

Before you downgrade Campo or Paperclip, set `enabled` to `false` and apply. Switching
to `manual` or `smart` approvals also turns parking off. Campo clears the parked
profiles and wakes workers two at a time before it changes approvals. If a wake fails,
fix the named worker and apply again. Allow about 95 seconds per pair plus time for the
apply. Raise `CAMPO_INSTALL_TIMEOUT` if the wakes need more than half the time limit.

### Choose how agents approve commands

Hermes asks a person to approve commands it flags as risky. Paperclip runs have no way
to show that request, so a flagged command waits five minutes and is then refused, and
the agent stops its task. So the sandbox's agents run without approvals: the VM, each
agent's own container and its scoped credentials limit what an agent can change. Hermes
still refuses its most destructive commands at once.

To bring approvals back, set `agent_approvals` to `manual`. To let a helper model
approve commands it judges safe, set `smart`. It still asks a person when unsure. With
the default `off`, Campo starts a worker Dashboard when it needs to change a profile. It
stops two minutes after the last caller disconnects, so a hire can reuse it. Each
Dashboard has a 512 MiB memory limit and a limit of 256 tasks. With `manual` or `smart`,
Dashboards stay on. Someone then needs to answer requests in the Hermes Dashboard while
agents work.

```yaml
agent_approvals: manual
```

Applying the YAML updates the lead and every teammate, and new hires start with the same
setting. If Paperclip is still hiring a teammate, apply again once the hire finishes.

## Use a Codex-compatible model gateway

Campo uses Chat Completions by default. Choose Responses if your model gateway requires
that protocol. The gateway must listen on the Lima host's loopback address, list the
selected model at `/v1/models` and serve `/v1/responses`.

For a ChatGPT subscription, sign in on the trusted gateway host using a supported
integration such as
[LiteLLM's ChatGPT provider](https://docs.litellm.ai/docs/providers/chatgpt). Give Campo
a temporary gateway key with access to the selected model. Keep the ChatGPT login and
any gateway admin key on the trusted host.

```sh
mkdir -p "$HOME/.config/campo/sandboxes"
cp examples/sandbox/responses.yml "$HOME/.config/campo/sandboxes/codex.yml"
# Edit the model ID, port and api_key_file to match your gateway.
./campo sandbox apply codex "$HOME/.config/campo/sandboxes/codex.yml"
```

Use the model name your gateway lists. Keep the key in a private file (`chmod 600`),
never in YAML or Git. Paths are relative to the YAML's directory unless absolute.
Billing and model access depend on the gateway. Campo saves a private copy of the key
inside the guest so `sandbox up codex` can resume without the host file.

## Use a Claude subscription

Hermes can run Claude through the Claude Code CLI with your own Claude subscription. The
Hermes image includes a pinned copy of the
[Claude subscription DirectSDK plugin](https://hermes-agent.nousresearch.com/marketplace/claude-subscription-directsdk)
and the unmodified Claude Code CLI. Campo doesn't ship a login. Each operator signs in
with their own account and must use it under Anthropic's terms. Read
[Legal and compliance](https://code.claude.com/docs/en/legal-and-compliance) before you
point a team of agents at your plan.

Usage counts against your plan's Agent SDK allowance, priced at API rates. When that
allowance runs out, further turns draw on paid extra usage if your account allows it.
Set `extra_usage` on each model entry to choose what agents do then:

- `notify` (the Campo default) keeps going and warns when the plugin sees extra usage.
- `stop` and `ask` refuse new turns while the account draws extra usage, and whenever
  the plugin can't tell. A `claude setup-token` token can't read plan usage, so with
  that token they refuse every turn. They need a full `claude` login.
- `allow` keeps going without a warning.

To cap spending, turn off extra usage in your Claude account settings. Agents then stop
when the allowance runs out.

The sandbox is offline, so the CLI reaches Anthropic through an HTTP CONNECT proxy on
the Lima host's loopback address. Restrict it to `api.anthropic.com` and log refused
hosts. The token travels inside the TLS tunnel and the proxy never sees it.

```sh
claude setup-token   # on a trusted machine; copy the token it prints
mkdir -p "$HOME/.config/campo/secrets"
install -m 600 /dev/null "$HOME/.config/campo/secrets/claude-oauth-token"
# Paste the token into that file with an editor, never on the command line.
cp examples/sandbox/claude-subscription.yml "$HOME/.config/campo/sandboxes/claude.yml"
# Set port to your proxy and api_key_file to the token file.
./campo sandbox review claude "$HOME/.config/campo/sandboxes/claude.yml"
./campo sandbox apply claude "$HOME/.config/campo/sandboxes/claude.yml"
```

A `claude_subscription` connection names the proxy with `port` (or an `http://`
`endpoint`). Use the Claude model IDs your plan offers. `reasoning_effort` becomes the
CLI's `--effort`, so `xhigh` and `max` work. `apply` checks that the proxy opens a
tunnel to `api.anthropic.com`. It doesn't send the token. You can mix Claude entries
with gateway models in one sandbox.

To keep an agent working through rate limits, overload or a lost connection, name
another Claude entry as its `fallback`. Hermes then switches to it natively. Both
entries must use the same `port` and `api_key_file`. A local model can also fall back to
a gateway model; see [Choose models for your team](#choose-models-for-your-team).

```yaml
models:
  claude-opus:
    name: claude-opus-5-5
    # port, transport and api_key_file as above
    fallback: claude-sonnet
  claude-sonnet:
    name: claude-sonnet-5-5
    # the same port, transport and api_key_file
```

## Separate identity, role, and model

Campo treats **identity**, **role**, and **model** as independent axes so teams stay
durable as models, quotas, and tasks change:

- **Identity (`campoIdentity` / `profile_id`)**: a persistent teammate backed by its own
  Hermes profile, workspace, skill library, private memory, and Forgejo/Paperclip
  credentials. Swapping the underlying model preserves the teammate's history.
- **Role (`campoRole`)**: the Paperclip job function, permissions, and reporting line.
  Paperclip is the single source of truth for staffing: two or more identities can
  belong to the same role pool for concurrency and quota resilience, and a manager with
  hiring permission can add teammates within its reporting line.
- **Model (`model_id` and reasoning effort)**: the inference endpoint and effort level
  assigned to an identity or run. Operators can keep senior identities on frontier
  models while evaluating junior or local models on bounded tasks behind independent
  review.

At the audit boundary, Paperclip runs and Forgejo activity preserve explicit provenance
(`profile_id` and `model_id`) so operators can trace both which teammate performed the
work and which model backed the run.

## Choose models for your team

A sandbox can use a default model for the team and give its lead or seeded peers a
different one. The [mixed-model example](../examples/sandbox/mixed-models.yml) uses a
local model for the lead and new hires, and Codex for review.

1. Copy the example to your sandbox YAML. Set each `name` to the exact model ID the
   server lists at `/v1/models`.
2. Add the entries from
   [model-connections.yml](../examples/sandbox/model-connections.yml) under
   `connections` in `~/.config/campo/connections.yml`. Keep any existing `access`
   setting. Set your server ports and the path to the model gateway key.
3. Set `default_model` to the entry most of the team should use. Under `agent_models`,
   use `lead` or a peer's `id` and choose a model entry. A peer may also set `role` (a
   lowercase slug, `peer` by default); a role name under `agent_models` sets the model
   for every seeded peer in that role pool, and `secretary` does the same for the Board
   Secretary. An agent's own ID wins over its role, and the role wins over the default.
   A peer ID can't equal a role pool name. With `board: true`, `board-secretary` gives
   the Board Secretary its own model; otherwise it uses the default, like new hires.
4. Run `sandbox review` and `sandbox apply`. Keep the same `organization` block when
   updating an existing team. The first repository import creates the peers. Apply the
   same YAML again to change their model settings. Wait for active Paperclip work and
   Hermes sessions to finish first.

The host file can share ports, endpoints, protocols and key-file paths. The sandbox owns
each model ID, its `reasoning_effort`, and its `context_window` in tokens. Set those in
the sandbox YAML. Hermes needs a context window of at least 64,000 tokens. The model
server must support the requested effort and context size. A larger sandbox setting
can't raise the server's limit. When a local server exposes `/props` or `/v1/models`
context information, preflight warns if a slot has fewer tokens than `context_window`.
Increase the server's per-slot context or lower the sandbox setting; this warning lets
apply continue. Use a provider's versioned model ID where one is available.

A model entry can override `port`, `endpoint`, `transport` or `api_key_file`. It can
also supply the connection details directly. Key paths in the host file are relative to
that file. Key paths in the sandbox YAML are relative to that YAML. When the endpoint
changes, set the key explicitly for the new address. For example, set these fields on a
model entry to use another private server.

```yaml
endpoint: https://192.168.10.2:4000/v1
api_key_file: ./private/work-review.key
```

Use a private IPv4 address with a certificate trusted by the host and Hermes for
authenticated LAN endpoints. Host loopback ports also work. The sandbox admits the
selected model addresses from its Hermes networks. The default gateway key is available
to managed workers for the default model. A peer's override key lives in that peer's
profile. If a route needs access restrictions, use a key that the gateway limits to that
model.

A model without `api_key_file`, such as a local server on a host port, can name another
entry as its `fallback`. Hermes switches to that route when the local server doesn't
answer, for example while its GPU runs something else. The fallback keeps its own
endpoint and key, and Hermes never sends that key to the local server. `apply` checks
both servers. When the local server is down and the fallback answers, `apply` warns and
continues, since the agent works through the fallback until the server returns. The
agent keeps its own `reasoning_effort` on the fallback.

```yaml
models:
  local:
    connection: local
    name: your-local-model
    fallback: review-model
  review-model:
    connection: codex
    name: gpt-6.2-sol
```

A model with its own key can fall back to a Claude entry alone. See
[Use a Claude subscription](#use-a-claude-subscription).

`review` shows the resolved choices without reading keys. `apply` checks the selected
endpoints and saves the settings. `up` resumes with that saved configuration, even after
the host file changes. Changes apply to the existing identities and stores. New hires
inherit the sandbox default.

Existing files with a single `model` still work. Use `models` and `default_model` when
you set reasoning, context size or per-agent choices. With a Claude API account, use an
approved gateway that exposes Claude over a supported protocol and set the model ID it
lists. To use a Claude subscription instead, see
[Use a Claude subscription](#use-a-claude-subscription).

For an Ansible install, hold the same split in your private inventory. Set the service
address and private environment file as site values. Set the model and effort under each
role's native `configuration`. See
[model settings for a host install](configuration.md#model-settings-for-a-host-install).

## Route work through pools

A `routing` block maps each role pool to the sandbox model catalog entries that can
serve it. The YAML names pools, models and policy. It never names an identity, agent ID
or agent name. Seniority and the model stay in Paperclip metadata.

```yaml
routing:
  enabled: true
  pools:
    engineer:
      models: [codex-medium, claude-sonnet-medium]
      default_tier: standard
      max_open: { junior: 1, standard: 3, senior: 3 }
    qa:
      models: [claude-sonnet-medium]
  cooldown: { default_minutes: 30, max_hours: 168 }
  escalate_after_hours: 4
```

Pool names are lowercase role slugs. They match the roles under `agent_models`. A pool
name can't equal a peer ID: rename the peer or its role. `default_tier` accepts
`junior`, `standard` or `senior`. `max_open` caps the ticket count a member at that tier
holds at once: the ones assigned to it that are `todo` or `in_progress`.

`cooldown.default_minutes` is the wait a provider 429 imposes when its error carries no
reset time, doubling with each consecutive hit. `cooldown.max_hours` clamps that wait
(weekly caps). `escalate_after_hours` is when a pooled ticket nobody could take goes to
the Lead, once. A ticket that waits for a busy member isn't escalated. Campo refuses an
unknown key in the block.

When `routing.enabled`, a pooled model can't fall back; the pool serves as the fallback.
Remove `fallback` from the entry or move the entry outside every pool. A model entry may
set `quota_group` to share a rate limit with other entries. An entry without one takes a
group derived from its credential, so two pools that share a key share a quota group.

Campo creates one Paperclip label per pool (`pool:<name>`) and one per tier
(`tier:junior`, `tier:standard`, `tier:senior`). Label sync reads the company labels
first and creates the missing ones, so a second run adds nothing.

Each pooled model also maps to a quota group for provider-limit cooldowns, and Campo
probes any keyless local endpoint at `<base>/models` before assigning work to its
members.

On each reconciler pass, the router checks `todo` tickets that carry one `pool:<name>`
label and no user assignee. These tickets are the team's ready queue: the Lead sets the
label and priority once, and members get the next ticket without another Lead turn.

- The router takes tickets by priority, then oldest first.
- A ticket waits while any issue that blocks it isn't `done`. To hold a ticket yourself,
  move it to `backlog` or `blocked`. The router can't see a Paperclip tree pause, so
  don't rely on one to keep a ticket out of the queue.
- When every suitable member is at `max_open`, the ticket stays queued without a comment
  or escalation. A ticket in `in_review` doesn't count towards `max_open`, so set
  `max_open` to 1 if a member should hold one `todo` or `in_progress` ticket at a time.
- Assignment wakes the member through Paperclip. A pass runs about every two minutes and
  uses no model calls.
- The router assigns unassigned `todo` tickets (`assigneeAgentId`) to the highest-ranked
  available member of the pool; direct assignments without a `pool:` label stay
  untouched, and Campo never reassigns `in_progress`, `in_review`, or `blocked` tickets.
- The router moves a `todo` ticket it routed earlier to another available member if its
  current assignee became unavailable and no non-limit run of the ticket has started.
  Intent and final marker comments let a later pass recover a missing assignment or
  comment write when stored markers are visible. A manual reassignment or removal of the
  assignee after a final marker keeps the current owner intact; standby markers use
  `campoIdentity` while legacy agent-ID markers remain readable.
- When no pool member is available, the router posts one waiting comment and, after
  `escalate_after_hours`, assigns the ticket to the Lead. That separate PATCH/comment
  pair is outside intent recovery. If the escalation comment write fails, the router can
  repeat the same PATCH or leave the note missing.
- The router never writes `assigneeAdapterOverrides` or changes an agent's model.

## Start from a prepared disk

If you have a prepared Campo disk and its matching `.sha256` file, put them in the same
directory and use a new sandbox name.

Set `vm.base: /path/to/campo-base.qcow2` in the YAML, then review and apply it to the
new name.

The prepared disk contains the Linux tools, pinned source and container images. Campo
checks that the cached inputs match the checkout. Each new sandbox still creates its own
service databases and credentials. Model settings work the same way with a prepared
disk. Reuse the same base for other sandboxes.

### Build a prepared disk

Use an internet-connected Linux x86-64 host with the tools listed above and `qemu-img`.
Leave space for the builder and the exported disk. Rebuild the disk when the pinned
inputs change.

From the Campo Git checkout, run the following in Bash. The builder uses a separate Lima
directory and receives the tracked files from the selected revision.

```sh
(
  set -euo pipefail
  build=$(mktemp -d)
  export LIMA_HOME="$build/lima"
  guest=/home/campo.guest/.local/share/campo/source
  python3 -c 'from control_plane.sandbox.cli import lima_config; print(lima_config({}), end="")' \
    > "$build/base.yaml"
  limactl start --tty=false --arch=x86_64 --name=campo-base "$build/base.yaml"
  # Reopen SSH with the Docker group that the first boot granted.
  limactl stop campo-base
  limactl start --tty=false campo-base
  limactl shell --workdir=/tmp campo-base mkdir -p "$guest"
  git archive HEAD | limactl shell --workdir=/tmp campo-base tar -xf - -C "$guest"
  limactl shell --workdir=/tmp campo-base env "PYTHONPATH=$guest" python3 -m control_plane.sandbox.cache
  limactl shell --workdir=/tmp campo-base env "PYTHONPATH=$guest" python3 -m control_plane.sandbox.cache --seal
  limactl stop campo-base
  qemu-img convert -O qcow2 -c -o compression_type=zstd \
    "$LIMA_HOME/campo-base/disk" "$build/campo-base.qcow2"
  qemu-img check "$build/campo-base.qcow2"
  (cd "$build" && sha256sum campo-base.qcow2 > campo-base.qcow2.sha256)
  limactl delete --force campo-base
  rm -rf "$LIMA_HOME"
  printf 'Prepared disk and checksum are in %s\n' "$build"
)
```

On a fresh install or when preparing a disk or upgrade bundle, Campo checks for the
pinned Paperclip image locally before trying GitHub Container Registry. If the pull
fails, Campo builds the image in the guest. The work VM stays offline during upgrades.
Pass `--build-local` to `./campo sandbox apply`, or set `CAMPO_BUILD_LOCAL=1`, to skip
the registry when Campo needs an image. Campo can still reuse an existing image or
bundle. This choice isn't saved in the sandbox settings. `sandbox status` and
`sandbox doctor` show where the image came from. They warn when build inputs changed and
Campo couldn't check the resulting image against a digest.

The cache command uses an empty guest. The seal step checks for service state and resets
the machine identity and SSH host keys. Stop the builder before exporting its disk and
boot a new sandbox from the exported copy. Move the disk and checksum together to the
directory where you keep prepared images. Use a base from a builder you trust.

## Install project packages

[Deploy the shared package repository](../components/packages/repository/README.md) once
on the trusted host. Use [the sandbox example](../examples/sandbox/shared-packages.yml)
to add package access to the settings file. Apply it in the usual way. Campo configures
the agent's package clients and keeps general guest internet access closed.

Campo tells every managed agent to use existing tools and proven libraries before it
writes its own code. Agents check a package with `pip index versions NAME` or
`npm view NAME version license`, and ask their lead for a missing one.
[Find a package or ask for a missing one](../components/packages/repository/README.md#find-a-package-or-ask-for-a-missing-one)
explains what the operator then does.

## Let agents use the internet

A sandbox keeps agents off the internet by default. Some work needs it: trying out
libraries, reading online documentation or installing public packages as you go. For
that work, add this line to the settings file and apply it:

```yaml
internet_access: true
```

Agents can then reach public websites and install packages from PyPI and npm with `pip`,
`uv`, `npm` or `pnpm`. You don't need to change any firewall or proxy settings. Agents
still can't reach your local network, other machines on private addresses or a cloud
provider's metadata service. Core Campo services and the VM itself stay offline. Test
VMs and the Runner VM aren't affected.

Campo keeps name resolution working for the agent containers, so package tools can find
the registries they use.

### What you give up

Turn this on for work where these trade-offs are acceptable.

- **Agents can send data out.** An agent can send anything it can read to any website.
  That includes your repositories, task descriptions, shared files and notes. Use this
  setting with data you would be comfortable sharing with the sites the agents visit.
- **Agents can leak their own credentials.** Each agent holds keys for Paperclip,
  Forgejo and its model. A tricked or faulty agent could send them out. After the work
  ends, replace those keys, or remove the sandbox.
- **Web pages can steer agents.** Agents treat what they read as input. A page or
  package description can contain instructions meant to mislead them. Agents run
  commands without asking a person first, so nobody checks a command before it runs.
- **New packages are less vetted.** Without a
  [shared package repository](#install-project-packages), packages come straight from
  the public registries. Campo still asks package tools to skip releases newer than
  three days and to skip npm install scripts. These are defaults, and an agent can
  change them. Some Python packages run their own build code when installed.
- **Downloads use VM disk.** Large libraries and each agent's own environments fill the
  VM disk, whose size you choose when you create the sandbox. Prefer CPU builds when the
  VM has no GPU.

If you also set `packages`, agents keep using the shared repository. They get new
packages when it fetches from the public registries. Leave `packages` out to install
straight from the public registries instead.

### Turn it off again

Remove the line, or set it to `false`, and apply. Campo closes the connections straight
away. It doesn't remove installed packages or downloaded files, and it can't take back
anything already sent. Before you return to confidential work, replace the agents' keys
or start a new sandbox.

A sandbox pinned to an older Campo revision doesn't know this setting, so it refuses the
settings file until you remove the line. After `./campo sandbox recover work` restores a
sandbox from its snapshot, apply again so the firewall matches the setting.

`./campo sandbox status` shows whether internet access is on. `./campo sandbox doctor`
reports when the firewall doesn't match the setting. On a host install without a sandbox
VM, Campo doesn't manage this setting. Use the host's firewall instead, and block cloud
metadata addresses from Docker networks.

## Share a disposable test environment

Run project builds in a test VM when they need Docker. The test VM runs next to the
Campo sandbox and has its own Docker daemon and disk. Give one project team its own VM
for shared services and logs. Anyone with an admitted SSH key can run Docker in that VM
and change its files and services. Reviewers who need a clean run can ask for a second
VM and stage the same commit there.

Use an x86-64 Linux host with KVM, QEMU, OVMF, a systemd user session and
`cloud-localds` from `cloud-image-utils`. Install `netcat-openbsd` if you use the shared
package proxy. Use a [sealed prepared disk](#build-a-prepared-disk) and its checksum.
The test VM uses 3 CPUs, 8 GiB of RAM and a copy-on-write disk over that base. Keep the
base file in place while the test VM exists. Apply the current Campo release on the
parent sandbox before starting the test VM.

Have the participants generate a test SSH key in their own workspace and give the
operator the public key. Reserve a dedicated host port outside the Linux ephemeral port
range. Keep it reserved for this purpose, including after a host restart. Campo refuses
a port that another sandbox's test VM uses. The operator runs the following from the
Campo checkout.

```sh
./campo sandbox test start work app-check "$HOME/campo-cache/campo-base.qcow2" \
  --port 27643 \
  --key "$HOME/campo-keys/implementer.pub" --key "$HOME/campo-keys/reviewer.pub"
./campo sandbox test status work app-check
```

Share the SSH endpoint and the printed host key with both participants. Add the key line
to their `~/.ssh/known_hosts` file before connecting. Use the same host and port below
as printed by Campo.

```sh
# From the implementer's Forgejo checkout. Confirm the commit before staging it.
revision=$(git rev-parse --verify HEAD)
git archive "$revision" | ssh -a -p 27643 tester@192.168.5.2 \
  "set -eu; mkdir '$revision'; tar -xf - -C '$revision'"

# Both participants can use the deployed services and inspect logs by SSH.
ssh -a -p 27643 tester@192.168.5.2
```

Run `docker compose` inside the staged directory and share the commit ID, service
addresses and test results. Share pinned image references or image IDs with the
reviewer. An image already in the prepared disk works offline. An operator can also
provide a trusted image archive for `docker load`. Stage any required submodules too.
`git archive` includes tracked files from the selected repository. Use synthetic test
credentials. Keep Forgejo credentials in the participant's workspace and use SSH without
agent forwarding.

QEMU listens for SSH on the host's loopback interface. The Campo team can reach it
through the sandbox's firewall. The test VM has no host mounts, host Docker socket or
route to the internet, LAN or Campo services. If the sandbox has
[shared packages](#install-project-packages), the VM can reach that package proxy over
its one configured port. Log in with `ssh` to get the package settings, or source
`/etc/profile.d/campo-packages.sh` in a script. The VM shares the workstation's CPU and
storage and relies on the host's QEMU/KVM isolation.

After testing, the operator closes the SSH route and deletes the test disk. Destroy the
test VM before destroying its parent sandbox.

```sh
./campo sandbox test destroy work app-check --yes
```

## Work on your own project

A repository that isn't Campo is a _project repository_. Campo still runs the check gate
on it, but the gate has to learn what your project knows: the command to run, the
hash-locked dependency file, and the files that stay with you. The starter files are in
`examples/project/`, and the sandbox seed that lists a project repository is
`examples/sandbox/greenfield-project.yml`.

A project repository has no `config/catalog/check-image.yml`, so `campo-check run` can't
find the Campo pin. Use `campo-check project` instead. The command and the lock come
from the `env:` block of the workflow on your default branch, never from the pull
request under test, so a candidate can't change what runs. npm installs a lock called
`package-lock.json`, and pip installs any other lock. A missing lock, an empty download
cache or an empty command stops the check with exit 3, so `autonomous_merge` never
merges on an unproven check. The `workflow_dispatch` that checks a fresh `main` runs the
file from the dispatched ref, so every job in both copies refuses a dispatch that's not
on `refs/heads/main`. That runtime guard is the layer a candidate can read; the layer a
candidate can't edit is the repository's own branch and tag guard. Admit a project
repository that carries writers with `guard_canonical_refs: true` (see
[Forgejo delivery](forgejo-delivery.md)); otherwise a writer can create another ref
whose workflow reads the repository secrets and post a check this gate never produced.

The network lane downloads every locked package into the run's cache. In the Runner VM
it reaches Forgejo and the package proxy but not the internet, so a project check needs
the `packages` block. Campo gives that lane the proxy's address and certificate. The
offline lane has no network, no token and no proxy settings.

**Python.** The offline lane installs the wheels with
`pip install --no-index --require-hashes`. The lock comes from the commit under test, so
the network lane accepts hash-pinned version pins (`name==version --hash=sha256:...`,
plus an optional PEP 508 environment marker on either side of the hashes), including the
multi-line form `pip-compile --generate-hashes` and `uv pip compile --generate-hashes`
emit: the guard joins a pin whose hashes sit on backslash-continued lines into one
logical line before matching it, the way pip's parser reads it. A comment line is never
a continuation: pip's parser exempts a line matching `(^|\s+)#`, so a comment ending in
a backslash can't hide the pin or option on the line after it. The guard refuses any
direct reference, remote address, VCS, local path or pip option line before pip runs,
because `--only-binary=:all:` doesn't stop pip from building a source distribution on
that lane. Generate the lock without emitted index lines
(`pip-compile --generate-hashes --no-emit-index-url --no-emit-trusted-host`;
`uv pip compile` emits none).

**JavaScript and TypeScript.** The network lane accepts a `package-lock.json` from npm 7
or later. Every package must come from the npm registry and carry a SHA-512 hash;
workspaces in the same repository are fine. It refuses dependencies from Git, other web
addresses and files. `npm cache add` then downloads the packages by name and version,
and skips builds for other systems. It never reads the project's `package.json`, because
npm would follow a dependency on Git or another address there. The offline lane runs
`npm ci --offline --ignore-scripts`, which compares each package with its hash and fails
when the lock and `package.json` disagree. The check doesn't support pnpm, Yarn or Bun
locks.

Name the tools in the command (`tsc --noEmit && vitest run`). With `npm test`, the pull
request could change what runs, because the script is in its `package.json`.

**Databases.** The check starts no database server: the offline lane has no network and
no Docker access. For PostgreSQL, tests can use [PGlite](https://pglite.dev/), which
runs PostgreSQL inside the Node.js process. Run tests that need a full server outside
this check. `examples/project/README.md` lists the limits.

Copy `.forgejo/` and your lock into the project and push them to `main` before you
import it, then follow the order in
[Import and export repositories](#import-and-export-repositories-with-forgejo):
`repo add`, `runner create`, and the apply that names the repository in
`actions.repositories`. A freshly imported `main` has no push behind it, so the Runner
dispatches the check once on the head of `main`; without that the first merge would wait
for a check that never comes.

`delivery.owner_gated` lists the paths the owner still reviews on a project repository:

```yaml
delivery:
  reviewer_pool: qa
  autonomous_merge: true
  owner_gated: [".forgejo/**", "requirements.lock"] # or "package-lock.json"
```

`.forgejo/**` is always gated, and the list can't drop it. The starter
`.forgejo/CODEOWNERS` matches the list, so the owner requests and the merger agree. A
mixed-model sandbox doesn't make a review independent: independence is a different agent
with its own Forgejo login, whatever model it uses.

## Update an existing sandbox

A new sandbox uses the commit checked out in the Campo repository unless you set
`revision` in YAML. To update an existing sandbox, fetch the Campo revision you want and
set `revision` to its full commit ID. Use a revision that supports automatic upgrades.
Apply the same file to the same sandbox name.

```sh
./campo sandbox apply work "$HOME/.config/campo/sandboxes/work.yml"
```

After a VM restart, Campo waits for Paperclip to pass its health check before it signs
in to apply model or vault changes. If you see `Timed out waiting for Paperclip health`
after about three minutes, new runs stay on hold. Check Paperclip. When the health check
passes, run the same command again.

Campo reuses inputs when the pins match. If it needs new dependencies, it builds them in
a temporary Lima VM with internet access. The work VM keeps its network settings and
never sends its projects or credentials to the builder. The first update takes longer
when the cache is empty.

For upgrades and vault, model or package changes, `apply` waits up to 600 seconds for
runs to finish. Use `--drain-timeout SECONDS` to change the wait or `0` to check once.
If Paperclip loses a saved hold while Campo waits, Campo refuses the update. On older
guests that can't keep a hold across a restart, new runs can start after the first
check. Without a confirmed hold, Campo checks once more before it removes the Runner. If
work is active or the check fails, Campo refuses the update. Campo also checks before
shutdown, so the total wait can be about twice the timeout. During an unsaved drain,
Campo waits for active runs and pending wakes to finish. If all remaining runs have
`queued` status, Campo refuses the update. End the drain or cancel the listed runs
yourself. Campo won't cancel them during the check.

`--force` skips the wait, not sign-in, required agent checks or the snapshot. The
upgrade can interrupt active work. Without a saved hold, queued runs may start during
the upgrade and repeat after a rollback.

Finish active tasks before updating and wait for the update to finish before starting
new work. Campo waits for active Paperclip runs, then stops the VM for a
[Lima disk snapshot](https://lima-vm.io/docs/config/snapshots/). It checks the
deployment before recording the new revision. If the update fails, Campo restores the
snapshot and checks the previous revision. A restore cancels live Paperclip runs, waits
up to a minute for them to stop, then applies the snapshot and discards work written
since the snapshot, even if a run won't stop or Paperclip doesn't answer. After an
interruption, `./campo sandbox status work` shows the pending update and
`./campo sandbox recover work` retries recovery. The snapshot is on the same disk as the
VM. Keep separate backups of work you need to recover after a disk failure.

Paperclip also backs up its own database every 12 hours while the sandbox runs. Each
restart resets that timer, so a sandbox that never runs for 12 hours at a stretch gets
no backup. These backups stay on the VM's disk too.

After a successful apply, Campo removes what the update no longer needs: the host bundle
it uploaded, older releases in the VM that no container uses, untagged images and the
Docker build cache. The snapshot keeps the previous release until the next update. A
failed update keeps its bundle so a retry can reuse it.

For an upgrade already interrupted by an older Campo version, use the recovery
instructions at the revision that started it. That upgrade used a backup you prepared.

### Apply merged work

If the sandbox works on Campo itself, update it from its merged `main`. Import the
repository as `campo`, or name it with `--repo`:

```sh
./campo sandbox update work "$HOME/.config/campo/sandboxes/work.yml"
```

The command prints the new commits, the changed files, the `campo/check` result, the
settings that would change and the age of the newest Paperclip database backup. It
fetches the commit into the Git data of your Campo checkout. It doesn't check the commit
out, and it changes nothing in the sandbox until you confirm.

The list starts with protected files, which are the ones that can affect the host. The
command refuses the update and exits with an error when:

- a protected file differs from the version in your Campo checkout. Read the change,
  then update the checkout
- your Campo checkout has uncommitted or untracked files
- the newest `campo/check` on that exact commit isn't `success`, or the command can't
  read it
- the settings file is missing or invalid
- `main` doesn't contain both the running version and your checkout's commit

When the command finds no reason to refuse, it asks for the commit ID. Type the full ID.
Any other answer stops the command without changing the sandbox. After a match, Campo
reads `campo/check` again and applies that commit as `sandbox apply` does, with its idle
check, snapshot and [restore after a failure](#troubleshoot-a-failed-update). Work
merged while you read waits for the next run. Other `campo sandbox` commands that change
something wait until you answer.

The output names the version the sandbox is on. The commit you confirm replaces the
`revision` in your YAML file for this run. If the file sets `revision`, set it to the
same commit, or the next `sandbox apply` goes back.

For the full procedure, what to do after a refusal and a rehearsal on a throwaway
sandbox, read [Update a sandbox from its own merged work](sandbox-update.md).

### Troubleshoot a failed update

Before Campo restores the snapshot, it saves diagnostics on the host and prints the
folder, for example `~/.local/state/campo/diagnostics/campo-work-20261207T081500Z`. The
folder holds:

- `summary.txt`: the operation, the target revision and the error.
- `target.json`: the settings the update applies, without secret values.
- `guest.txt`: disk use, releases, containers and images, recent container logs,
  supervisor state, and each Hermes profile's gateway state, logs, configuration and
  environment variable names.

Campo removes credential values from these files. Review them before you share them.

To inspect a failed upgrade while it's still running, add `--keep-failed`. Campo saves
the diagnostics and leaves the VM as the update left it. Agents whose restart failed
stay stopped. When you finish, restore the previous revision:

```sh
./campo sandbox apply work "$HOME/.config/campo/sandboxes/work.yml" --keep-failed
./campo sandbox recover work
```

After a restore, Campo deletes the files it staged for the failed revision unless a
container still uses them. Repeated attempts don't fill the VM disk.

## Import and export repositories with Forgejo

With the sandbox running, import a local Git repository that you want the team to work
on. This example copies the current commit from `$HOME/projects/my-app` into Forgejo as
`my-app`. Use `--ref` to select another commit or branch. Give each imported repository
a different Forgejo name.

```sh
./campo sandbox repo add work my-app "$HOME/projects/my-app" --ref HEAD
```

Campo reports progress as it prepares the Git bundle, sends it to the sandbox and
imports it into Forgejo. For a seeded team, the first import waits for the agents to
start.

The import creates a private sandbox Forgejo repository with Actions off and a protected
`main` branch. In a new sandbox with a model, the first import goes under **campo-team**
and becomes the workspace for **Sandbox**. The lead and managed teammates each get a
project credential for branch and pull request work. The native Forgejo rules protect
`main`, require an independent review and reserve merging for the sandbox owner.

Later imports go under **owner**. Give people access through Forgejo when you need to
work on those repositories. A sandbox without a model uses that same owner flow. If an
import stops partway through, repeat the command with the same name and commit. Use a
new name for a different starting commit.

The first import closes general outbound access on the guest's external interfaces
before sending repository data. The local web addresses and the selected model port
still work. Prepare any dependencies you need before importing.

The sandbox includes Paperclip's CLI and skill. The CLI is available at
`/opt/campo-paperclip/node_modules/.bin/paperclipai`. It uses the agent's Paperclip key
and the current run ID. Paperclip records task assignments and reports against that run
and checks each agent's permissions.

### Give teammates access to more repositories

Without `git_host.access`, the first team repository keeps its default access. Later
imports stay under **owner**. To add a second team repository, list both aliases in your
sandbox settings. Pass those settings to the import command:

```sh
./campo sandbox repo add work data-pipeline "$HOME/projects/data-pipeline" --ref HEAD --access-config work.yml
```

```yaml
git_host:
  access:
    repositories:
      my-app:
        developer: [developer]
        reviewer: [qa]
      data-pipeline:
        reviewer: [developer, qa]
        identities:
          developer: [lead]
```

Use the staffing role (`campoRole`) or name an agent under `identities`
(`campoIdentity`). Model routing doesn't grant access. Unknown names stop the change.
Developers can push branches and review pull requests. Reviewers can read code and
review pull requests but can't push. A matching developer rule takes precedence over a
matching reviewer rule. An agent that matches neither rule has no access to that
repository. Include one rule for each team repository, up to 20.

Each repository has its own Paperclip workspace. One credential covers the repositories
an agent can access. Campo checks the replacement and saves it before removing the old
credential. Use `sandbox apply` to change rules for repositories already on the team.

### Recover the standing lead's Forgejo access

The guest checks the lead's credential every 15 minutes. On the next check, Campo
replaces a revoked token at most once an hour. If the repository denies access or
reports the wrong permissions, Campo leaves the grant alone. Run `./campo sandbox apply`
to restore the approved grant. After three failed repair attempts in a row, the guest
files one issue for the Paperclip owner.

To stop automatic checks and repairs, set `git_host.access.self_heal: false` in your
sandbox YAML and apply it. The switch defaults to `true`, and you can set it without
repository rules. Doctor still reads `private/access/status.json` and reports when
automatic checks stay off. The delivery timer keeps its separate Forgejo credential with
read access.

### Opt a repository in to Forgejo Actions

Actions stay off in every imported repository unless the sandbox YAML names it. The list
is empty by default. Branch-protection gate fields aren't set here: they stay in the
operator's delivery policy (`docs/forgejo-delivery.md`), and Campo reads them back
without altering them.

```yaml
actions:
  repositories: [my-app] # repository aliases; absent or [] keeps Actions off
  runner: # optional bounds for the Runner VM
    cpus: 2 # 1 to 3
    memory_gib: 4 # 2 to 8
    # capacity: 1  # optional: fix the number of offline jobs at 1, 2 or 3
  size_check: # optional; use false instead of a mapping to skip campo/size
    warn_kb: 70
    # fail_kb: 85  # optional; still advisory
  docs_check: true # optional; false turns off the campo/docs check
```

For a named repository, `sync` and `export` require Actions on and restrict Runners to
Campo labels (`campo-offline`, `campo-lan`). For any other repository they still require
Actions off. Once branch protection requires `campo/check`, a sync merges when
`campo/check` is `success` on the exact head commit; a newer status replaces an older
one. Admitting a repository doesn't start a Runner or change live branch protection. The
operator does both outside the workers, after the maintenance window in
`docs/forgejo-production.md`. Removing the name turns Actions off and deletes the
repository's Runner registrations the next time Campo prepares it. Remove the key before
downgrading to a release that doesn't know it. The same goes for `docs_check`, which
[Add plain-English rules to a repository](#add-plain-english-rules-to-a-repository)
describes.

### Run the delivery reconciler

The sandbox can run pull-request delivery sync (`docs/delivery.md`) from a guest timer,
giving a new head its review task even while no agent is awake. It reads pull requests,
reviews and commit statuses and writes straight to Paperclip: it never approves, merges
or pushes.

```yaml
delivery:
  reviewer_pool: qa # the routing pool whose available members review heads
  lead: <agent-id> # the agent handed an approved head; defaults to the project lead
  sla_hours: 24 # hours of silence before the first chase
  token_file: ../secrets/forgejo-read.token # read-scoped Git host credential
  enabled: true # optional; false stops and removes the timer
```

`reviewer_pool` must name a pool of an enabled `routing` block, using role-pool routing
rather than raw agent IDs.

The operator stages the credential file for Campo to read at apply time; nothing here
writes to Forgejo, so a read-scoped token is enough. See `docs/forgejo-delivery.md` for
staging it with the delivery policy. The reconciler acts as its own `process` agent,
"Campo Delivery Service," rather than borrowing an agent's run key, and reads its two
secrets from a mode-600 environment file in the guest's private directory.

An apply with no `delivery:` block, with `enabled: false`, or before a repository, a
project and a token are all in place stops the timer and removes
`campo-delivery-reconcile.{service,timer}`. The first apply that has everything installs
them and starts the timer. Applying again with nothing changed writes no unit file.

### Report pull request size

`campo/size` counts the bytes in the Git text patch from the merge base of the target
branch to the exact pull request head. It uses decimal KB (1,000 bytes). Above 70 KB by
default, the status still succeeds but warns the author to split the work. Set
`actions.size_check.fail_kb` to post a failure above that limit. Both limits take
positive whole numbers. The failure limit must be at least `warn_kb` and has no default.
Neither result changes `campo/check` or stops `campo-merge`. Leave `campo/size` out of
required checks.

Update the default branch's `.forgejo/workflows/check.yml` from the project example or
`docs.yml` for a repository that uses the docs starter. Both include the size report.
The defaults need no new image or Runner. To change the limits or turn off the report
with `actions.size_check: false`, recreate the Runner VM after editing the sandbox YAML.
Remove `size_check` before downgrading to a version without it.

### The repository check workflow

An admitted repository supplies the check it runs in `.forgejo/workflows/check.yml`.

The file runs local shell commands, so no lane needs the internet and no third-party
action runs. It lives on the default branch, and its `pull_request_target` reads the
pull request's exact head commit. A candidate can't change the file or the commit it
selects.

The first job fetches that commit over the network lane with a read token and stores the
full history in one per-run named volume. The second job checks that copy on the offline
lane, with no network, no token and no Docker socket, and writes a machine-readable
report to the same volume. The third job reads the offline job's exit code and posts the
`campo/check` commit status with `VERIFIER_TOKEN`. Exit 0 posts `success`, exit 1 posts
`failure`, and an unusable environment posts `error`. A missing status keeps the merge
held. The offline job also runs the plain-English docs check and the third job posts its
result as a separate `campo/docs` status, which never changes `campo/check`.

The Runner operator admits the volume pattern in the Runner's `valid_volumes` and
registers both lanes with the pinned check image (`docs/quality.md`).

#### Start the Runner virtual machine

The Runner runs in its own small VM beside the sandbox, so jobs never share a Docker
host with the workers. It needs an x86-64 Linux host with KVM; Campo refuses
`actions.repositories` on macOS. The VM reuses the test VM's sealed disk, cloud-init
seed and QEMU limits. It has no SSH or other inbound path: its sole network is one relay
to the sandbox Forgejo (plus the package proxy when you configure `packages`). Control
it by destroying and recreating it.

Bring three pinned inputs from the release host: the `forgejo-runner` binary matching
`config/catalog/forgejo-runner.yml`, a `docker save` archive holding the check image and
the runner base image (one `name:tag` each), and both image IDs. When
`config/catalog/check-image.yml` is present in the revision, the check image ID must
match its recorded pin. Keep the sealed disk, binary and image archive outside the Campo
checkout, because `sandbox update` refuses a checkout with untracked files.

```sh
./campo sandbox runner create work my-app "$HOME/campo-cache/campo-test.qcow2" \
  --runner-binary "$HOME/campo-cache/forgejo-runner-13.2.0-linux-amd64" \
  --images "$HOME/campo-cache/runner-images.tar" \
  --check-image-id sha256:<check image ID> \
  --base-image-id sha256:<runner base image ID>
./campo sandbox runner status work
```

`create` destroys any earlier Runner VM, deletes the repository's old registrations and
registers two repository-scoped runners, one with `campo-offline` (no job network) and
one with `campo-lan`. It never registers `ubuntu-*` labels. At boot the VM checks the
binary's SHA-256 and each image ID before starting, then `create` waits until both
runners are online. It uses 2 CPUs and 4 GiB by default (`actions.runner`) on a
copy-on-write overlay of the sealed disk (up to 64 GiB virtual size).

The Runner uses the size of its own VM, not the host. The default VM runs one
`campo-offline` check at a time. With at least 2 CPUs and 6 GiB (including 3 CPUs and 8
GiB), the default runs two. These are estimates. Allow 2 GiB for Linux, Docker and the
one `campo-lan` job that fetches source or posts results. Allow one CPU and 2 GiB per
check, including up to 1 GiB for files in `/tmp`. Jobs have no CPU or memory limits. If
they compete for memory, checks can slow down or fail. Set `actions.runner.capacity` to
1, 2, or 3 to override the default. Measure peak memory under load at two before setting
three.

Each offline job has its own network stack with no outside access. Tests can reuse local
ports. The check workflow names its Docker volume after the run (`campo-check-` followed
by the run ID), so separate runs don't share files.

To change the size or capacity, wait for jobs to finish. Run
`./campo sandbox apply work "$HOME/.config/campo/sandboxes/work.yml"` with the new
settings. An ordinary `apply` leaves an online Runner alone. Run the `create` command
above again with the original inputs, then check `runner status`.

`create` also provisions the execution verifier. Campo creates a dedicated
`campo-verifier` Forgejo account (with repository `write` collaborator access so Forgejo
accepts commit status posts while branch protection still blocks pushes to `main` and
merges), issues it two repository-scoped tokens (`read:repository` stored as
`READ_TOKEN` for fetching the commit, and `write:repository` stored as `VERIFIER_TOKEN`
for posting the commit status), and admits the per-run `campo-check-*` named volume in
the Runner config (no host bind mounts). Each `create` rotates both tokens and revokes
older ones. That account's password and tokens never leave the sandbox: not to the host,
a worker profile or Paperclip. Campo refuses to adopt an existing `campo-verifier`
account it didn't create, or one with admin or owner access. Allow `campo-verifier` to
approve in the repository's delivery policy (`execution_verifier` in
`docs/forgejo-delivery.md`); it must differ from the reviewer, the authors, `owner` and
you.

After a successful `create`, Campo remembers the repository, the three files and both
image IDs beside the sandbox record. It stores paths, not copies, so keep the files in
place. The VM is stateless: a release `apply` removes it and creates it again from those
inputs when it finishes. Any other `apply` creates it again if it isn't running, and so
does `up` once the sandbox is ready. Both leave a running VM alone.

A host reboot stops the Runner VM, and it doesn't start by itself. Until you run `up`,
pull requests wait for their checks and `./campo sandbox status work` shows
`Runner VM: offline`. If `up` can't create the VM, for example because an input file is
missing, the sandbox still starts. `up` then prints the reason and the `runner create`
command to run, and keeps the saved inputs and your `actions` settings.

The VM runs under your user's systemd. If user lingering is off, systemd stops the VM
when your last session on the host ends. To keep it running, enable lingering once with
`sudo loginctl enable-linger "$USER"`.

Before removing the Runner VM, `apply` checks the remembered inputs and stops with
nothing updated if it couldn't create the VM again. `preflight` reports the same
problems, including an image archive that doesn't hold the check image pinned in
`config/catalog/check-image.yml`.

You still need to do these by hand:

- Run `create` once per sandbox. For a Runner VM created by an earlier release, run it
  once before the next release `apply`.
- After a check image pin change, replace the image archive at the same path. Campo
  takes the new check image ID from the pin. After a `forgejo-runner` pin change,
  replace the binary at the same path.
- After a base image change, run `create` again with the new `--base-image-id`.
- After a pin change without a release `apply`, run `create` again. `runner status`
  reports it.
- After a host reboot, run `./campo sandbox up work`.
- If `create` times out, the VM can keep running without registering its runners. `up`
  and `sandbox status` count it as online. Check `runner status` and run `create` again.

If a release `apply` fails after it removes the Runner VM, it creates the VM again once
the sandbox is whole. That happens when the update stops before the snapshot, after it
rolls back, or after it saves the new release. This works even when the output of
`apply` breaks, for example when a pipe reader exits. Apply drops its status lines,
redirects any broken stdout/stderr descriptor to `/dev/null` so child processes don't
fail on `SIGPIPE`, and still creates the VM. The error then ends with "The Runner VM is
running again." If the update didn't finish, for example with `--keep-failed` or a
failed rollback, the VM stays removed. Run `recover` first, then the `runner create`
command that the error gives. If creating the VM fails, the error says why and gives the
same command.

Destroy the Runner VM before the sandbox. `destroy` also forgets the inputs, so `apply`
won't create it again. If `destroy` fails and the VM remains, Campo keeps the inputs, so
run it again before the next `apply`. If it fails after removing the VM, Campo forgets
the inputs, but the registrations or tokens can remain. To delete them, run
`runner create`, then `destroy` again:

```sh
./campo sandbox runner destroy work             # stop the VM, delete registrations
./campo sandbox runner destroy work --withdraw  # also delete VERIFIER_TOKEN and tokens
```

Cut over in this order: release with this code, opt the repository in, start the Runner,
complete two native deliveries, then require `campo/check` in branch protection. To back
out, remove `campo/check` from branch protection first, then run
`runner destroy --withdraw` and remove the opt-in.

### Add plain-English rules to a repository

Every managed agent gets a default writing rule: plain English, short sentences, and
each term or acronym explained the first time it appears. The rule also tells agents to
read the `AGENTS.md` of their checkout, so each repository can set its own words.

Copy the [repository starter](../examples/repository/README.md) into an imported
repository to give it those rules, a glossary and a [Vale](https://vale.sh) check for
unexplained jargon. Edit the glossary, the accepted terms and each rule's level in the
repository itself.

The pinned check image runs that check for any repository admitted to Forgejo Actions.
Its `campo-check docs` command checks every tracked Markdown file of the exact commit on
the offline lane. A repository's own `.vale.ini` decides the rules. A repository without
one gets the starter's settings from the image: unknown words, listed jargon and
unexplained acronyms warn, and words from the starter's reject list fail.

To run it, copy the starter's `.forgejo/workflows/docs.yml` into the repository. It
posts the `campo/docs` commit status: `success` with no error-level finding, `failure`
with one or more, and `error` when the check can't give a verdict. The check workflow of
the Campo repository posts it too. Campo doesn't commit the file for you, because the
sandbox's `main` must stay a copy of your source history (see
[Refresh an imported repository](#refresh-an-imported-repository)).

`campo/docs` is advisory: it never changes `campo/check`, so it can't loosen or block
the merge gate. To make it block a merge, list it as a required status in the
repository's delivery policy (`docs/forgejo-delivery.md`).

The check is on by default. Turn it off for every repository in the sandbox with
`actions.docs_check: false` (see
[Opt a repository in to Forgejo Actions](#opt-a-repository-in-to-forgejo-actions)), then
recreate the Runner VM. The Runner passes the setting to each job as `CAMPO_DOCS_CHECK`,
and with `off` the workflow posts no `campo/docs`. If branch protection requires
`campo/docs`, remove it there first, or merges wait for a status that never comes. To
turn it off for one repository, delete its `docs.yml`.

The `docs` command arrives with a new check image. Rebuild the image and record its pin
(`docs/quality.md`) before a Runner can run it, then recreate the Runner VM.

### Refresh an imported repository

After updating your source checkout, bring the sandbox's copy up to date. Use
`campo sandbox apply` to update the sandbox itself.

```sh
./campo sandbox repo sync work my-app "$HOME/projects/my-app" --ref HEAD
```

The first run proposes an update of `main`, a fast-forward where possible, in a sandbox
Forgejo pull request. With a team, it also assigns the Paperclip lead a task to have the
pull request reviewed. Branch protection requires an approval from someone other than
the owner, so a teammate checks every change that enters the team's `main`. The review
also tells the team what changed.

Run the same command again after the approval. It fast-forwards `main` to the pull
request, records the new base for future exports and closes the review task. Until then
it reports what the update is waiting for.

Work merged in the sandbox can reach your checkout as new, cleaned-up commits. Then
`main` can't fast-forward. The sync first lists the sandbox changes that your revision's
content lacks, then proposes a joining commit: both histories are its parents and its
content is your revision. The pull request and the review task carry the same list.
Merging it removes the listed changes from `main`'s content. To keep them, close the
pull request, export them, bring them into your checkout and sync from there. The sync
compares content, so it doesn't list work you republished unchanged. It lists a file
that both sides changed differently, even if your version replaces the sandbox's on
purpose. Each list stops at 200 rows and counts the rest. The pull request's file diff
shows every changed file.

If the sandbox's `main` moves before the merge, the next sync proposes a new pull
request. It closes the old one after it creates the new one.

After a join, your checkout doesn't have the joining commit, so later syncs join again.
If your revision adds nothing and the sandbox's `main` is ahead, the sync lists the
sandbox commits and changes nothing.

If you decide against an update, close its pull request in Forgejo. Run the sync with a
corrected revision to propose a fresh pull request, or rerun it with the closed revision
to clear the pending sync so you can export work from the current base. Closing a sync
pull request leaves `main` unchanged.

Paperclip logs Hermes tool approval requests without offering a response control for
Gateway runs. The sandbox's agents run without approvals by default; see
[Choose how agents approve commands](#choose-how-agents-approve-commands). Follow
[Paperclip issue #15054](https://github.com/paperclipai/paperclip/issues/15054) for the
approval integration.

The import supports Git repositories with SHA-1 object IDs and complete history. A
bundle includes all history reachable from the selected commit. Review that history
before importing private code. The import leaves uncommitted files, other refs and host
Git credentials on the host. It doesn't fetch Git LFS objects or submodule contents.

Allow 28 GiB for the guest and service images. Leave extra disk space for repository
history, Git bundles and temporary copies on the host and guest. Campo sets no fixed
repository size cap. Each Git command can run for up to 15 minutes. A transfer inside
the guest can run for up to 45 minutes.

### Collect the tested commit

Copy the full commit ID you tested from Forgejo. Select the branch that contains it.
Export stops if the branch now points to another commit.

```sh
./campo sandbox repo export work --ref my-app=feature \
  --expect "my-app=$TESTED_COMMIT" --out ../campo-handoff
./campo sandbox repo collect ../campo-handoff --into ../campo-review
git --git-dir=../campo-review/my-app.git diff main candidate
```

Pass one `--ref` and one `--expect` per repository. The handoff records each branch,
starting commit, selected commit and tree. Uncommitted work stays in the sandbox.
Collection checks the bundles and creates fresh bare Git repositories with `main` at the
starting commit and `candidate` at the selected commit. When you're ready to use a
change, fetch the local `candidate` branch into your normal checkout and follow its PR
process.

To use your own Git identity for a pull request, collect with `--author-from` and point
it at a trusted local checkout where you've set your Git name and email.

```sh
./campo sandbox repo collect ../campo-handoff --into ../campo-review \
  --author-from /path/to/your/checkout
git fetch ../campo-review/my-app.git submission
```

The `submission` branch has new commit IDs and the same file contents as `candidate`.
The original `candidate` keeps the sandbox authors and any commit signatures. Review
`submission` before opening a pull request through your usual Git hosting account.

## Staff the team

`./campo sandbox staff` is a thin alias for the staffing path the sandbox uses to seed
its peers. It holds no rules of its own: it parses the command line, sends the request
to the guest, waits, and prints what Paperclip returned. The sandbox must be running
(`./campo sandbox up`) and have a Paperclip team.

```console
$ ./campo sandbox staff list reference
identity  name         role     seniority  model  run_timeout_seconds  access  state  forgejo
lead      Campo Agent  product  senior     -      28800                member  ready  pc-8c3e0b3c1b1f4a2b9d5e1f2a3b4c5d6e
```

`list` prints the identity, name, role pool, seniority, model catalog key, Paperclip
access role, run timeout in seconds, lifecycle state and Forgejo login of every managed
agent the sandbox can see. Doctor also reports the limit for ready workers. See the
[staffing contract](staffing.md#run-limits-and-timeout-recovery) for timeout recovery.
It skips humans the sandbox didn't staff. `--all` adds retired agents, whose state is
`terminated`; `--format json` prints the same rows as JSON.

```console
$ ./campo sandbox staff add reference --identity reviewer --name Reviewer \
    --role qa --access qa --seniority standard --model claude-sonnet-medium
Hired Reviewer as reviewer (1f0a3890-969d-34a2-0595-0d3cac28b2fd), role qa, model claude-sonnet-medium.
```

`add` hires one teammate through `staffing.hire`, the same request the YAML seed sends.
`--role` names a pool from the sandbox policy, `--access` names the native Paperclip
role its Forgejo access maps to, `--model` a catalog key, and `--seniority` is `junior`,
`standard` or `senior`. `--instructions FILE` replaces the default SOUL text,
`--can-hire` lets the teammate create agents, and `--reports-to <identity>` names its
manager. Campo then settles the hire (`staffing.settle`), so the teammate comes back
`ready` in one pass. Paperclip's checks decide: Paperclip refuses a duplicate identity,
a name in use, or a pool or model the sandbox doesn't carry and returns the reason. If
Paperclip is waiting for an approval, Campo names the approval to confirm and stops.

```console
$ ./campo sandbox staff remove reference reviewer
Retired reviewer (1f0a3890-969d-34a2-0595-0d3cac28b2fd): revoked 2 Paperclip key(s). Removed slot-10002 containers and compose entries.
```

`remove` retires the identity through `staffing.retire`: it revokes the agent's
Paperclip API keys, terminates the profile and tombstones the identity, so you can't
hire the same identity again. `--reassign-to <identity>` hands its direct reports to
another teammate first. Campo waits for the agent to reach `terminated`, then stops and
removes the retired slot's containers, Compose entries, runtime volumes (`supervisor`
and `relay-sockets`), token files and relay configs while keeping the `slot-<uid>-store`
profile archive for audit. A later hire can reuse the freed ports, never the slot UID,
and running `staff remove` again finishes cleanly without touching other slots. If a new
hire claimed the slot before Campo could remove it, Campo deletes nothing and names the
slot. It then goes away when you remove that worker. If you end an agent in Paperclip
directly, its containers stay and a later hire can reuse its slot. Use `staff remove` to
free them. Paperclip's `terminating` phase revokes the Forgejo token and retires the
Hermes profile. See [Staffing contract](staffing.md) for the full rules.

## Staffing and saved state

Paperclip decides who is on the team. The sandbox YAML supplies role pools, the model
catalog and infrastructure policy, never a second roster. Every managed Hermes agent
Campo creates (seeded peers, the Board Secretary and `sandbox staff add`) goes through
one function, `control_plane/sandbox/staffing.py: hire`. It uses Paperclip's native
`agent-hires` route with `adapterType: hermes_gateway` and `managedProfile: true`, and
it does nothing if the identity already exists.

Each agent carries `campoIdentity` (a stable lowercase slug, unique in the company and
never changed once set) and `campoRole` (its role pool, which can change). Metadata
updates keep every other key, and an agent with no identity stays unclassified and gets
the default model.

A hire can name the native Paperclip role its Forgejo access maps to (`access`, with
default `general`), the sandbox model catalog key it runs on and its seniority. Campo
records those as `campoModel` and `campoSeniority` next to the identity. Campo records
the model once: a second hire of the same identity keeps the original model, and `apply`
leaves a teammate's model to Paperclip instead of configuring it again. Campo stages
every `models` entry as its own route, so `--model` accepts any catalog key.

Every `apply` compares each ready teammate's profile with the model Paperclip records
and corrects the ones that differ, for example after a pause. If a profile has to change
while an agent is working, `apply` stops and asks you to wait. If one teammate isn't
ready, `apply` still updates the others and then reports the failure.

`staffing.settle` finishes the hire in the lifecycle `preparing` phase: it waits for the
managed profile to become ready, gives the agent its own Paperclip key and its SOUL, and
refuses a model the sandbox catalog doesn't carry. `staffing.retire` revokes the agent's
keys, terminates it and tombstones the identity, so you can't hire the same identity
again. `staffing.roster` lists the live managed agents the sandbox can see.

The saved record `<name>.json` in the state directory has a top-level `state_version`. A
record without one is version 1, the layout before this field. Reading migrates it in
memory, so `status` and `doctor` never write it. A successful `apply` saves the migrated
record, after copying the old file once to `<name>.json.v1.bak`; restore from that copy
if you need to go back to an older Campo. Campo refuses a record newer than itself. The
model, route and policy files inside the guest are rebuilt from the YAML on every apply
and have no version.
