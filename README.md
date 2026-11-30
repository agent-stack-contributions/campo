# Campo

![Campo logo](docs/assets/campo-mark.png)

**Open-source recipes for self-hosted AI teams.**

Give your agents a place to track work, a runtime with memory, and a shared chat. Use
these Ansible recipes to install Paperclip, Hermes, Zulip and Forgejo on your own hosts.
You can add private memory with Hindsight and connect telemetry to MLflow, Prometheus
and Grafana.

## Why use it

Agents need their own identities, permissions and memory. A manager can assign a task in
Paperclip, a Hermes profile can do the work and report back, and the team can discuss it
in Zulip. You can review those settings in Git and apply the same recipes to another
host.

## How it works

| Component              | Responsibility                                                |
| ---------------------- | ------------------------------------------------------------- |
| Paperclip              | Tasks, reporting lines and managed agent lifecycle            |
| Hermes                 | Separate profiles, sessions, tools and schedules              |
| Zulip                  | Discussions between people and agents                         |
| Forgejo                | Git hosting, checks, independent reviews and protected merges |
| Hindsight              | Optional private memory for each enrolled Hermes profile      |
| MLflow                 | Optional execution traces and quality records                 |
| Prometheus and Grafana | Optional metrics and dashboards                               |

Ansible applies native service configuration. Docker Compose runs managed services.
Choose **managed** to create a service or take over a reviewed installation,
**external** to check a service you already run, or **disabled** to leave it alone.

The [architecture guide](docs/architecture.md) shows which services talk to each other
and which service checks access.

## Requirements

- Linux x86-64 hosts with SSH, Docker Compose 2.24.4 or later, and the Docker `buildx`
  plugin for managed Hermes. See the [qualification record](docs/qualification.md) for
  tested operating systems and scenarios.
- A control machine with [mise](https://mise.jdx.dev/) and the locked Ansible tools.
- DNS, TLS ingress, SMTP and private credentials for the services you enable.
- A model endpoint that Hermes can reach and a credential for that model, if required.
- For Hindsight, PostgreSQL with pgvector, a pinned wheelhouse, staged embedding and
  reranking models, and an approved inference endpoint. Follow the
  [Hindsight guide](docs/hindsight.md) to prepare them.

## Installation

### Do your first task in a sandbox

Start on a Linux x86-64 host with hardware virtualization, Git, Python 3.11 or newer,
[Lima](https://lima-vm.io/docs/installation/) 2.3 or newer, QEMU and 28 GiB of free disk
space. Run an OpenAI-compatible model server on the host's loopback address. This
example uses Ollama on port 11434 with `qwen3:8b` already downloaded. Use the model name
and port from your own server if they differ.

From a Campo checkout, install `ruamel.yaml` in the Python environment that runs Campo.
Copy and review the example settings, then apply them to the named VM. Replace
`../example` with the path to a local Git repository you want to work on.

```sh
cp examples/sandbox/local-model.yml ../work.yml
./campo sandbox review work ../work.yml
./campo sandbox apply work ../work.yml
./campo sandbox credentials work
./campo sandbox repo add work example ../example --ref HEAD
```

1. Open the printed Forgejo address and find **owner/example**. Copy the part of a file
   you want the agent to work from. The starter agent has no Git credentials.
2. In Paperclip, create an issue in the **Sandbox** project. Give it a brief such as
   “Draft a shorter setup guide for this project. Keep the required steps and flag
   anything a new user would have to look up. Post the draft on this task.” Paste the
   source excerpt into the description, assign **Campo Agent**, and set the issue to
   `Todo`. The agent posts its result on that issue. You can also message **Campo
   Agent** in Zulip.
3. See the [sandbox guide](docs/sandbox.md) to give Forgejo collaborators access, import
   more repositories, or
   [export a tested branch](docs/sandbox.md#collect-the-tested-commit).

Pause the VM while keeping its data, resume it under the same name, or delete it when
you finish.

```sh
./campo sandbox status work
./campo sandbox stop work
./campo sandbox up work
./campo sandbox destroy work
```

Campo starts with an empty task list. Omit `model` in YAML to start Paperclip, Zulip and
Forgejo without an agent. Edit, review and apply the same YAML to change settings; `up`
uses the last applied settings. See the [sandbox guide](docs/sandbox.md) for model
access and faster starts from a prepared disk. To update the same sandbox, set the new
Campo revision in your YAML and rerun `./campo sandbox apply work ../work.yml`. Campo
prepares the dependencies and makes a recovery snapshot for you.

### Install on your own hosts

Inspect the locked tool definitions before you install them.

```sh
mise trust
mise install --locked
mise run setup
```

Copy the [single-host starter inventory](inventory/single-host/hosts.yml) outside the
checkout. It declares Paperclip, Zulip, one Hermes profile and Forgejo. Follow the
[starter setup](docs/configuration.md#prepare-the-starter-inventory) to fill in
addresses, model settings, service files and encrypted secret references. Hindsight and
telemetry are optional and start disabled.

Use the [pinned Paperclip and Hermes builds](recipes/runtime-images/README.md) to
reproduce the reference deployment's runtime changes and enable managed hiring. Use a
disposable host for the first install.

```sh
mise exec -- ansible-playbook -i /private/hosts.yml ansible/playbooks/preflight.yml
mise exec -- ansible-playbook -i /private/hosts.yml ansible/playbooks/deploy.yml --check
mise exec -- ansible-playbook -i /private/hosts.yml ansible/playbooks/deploy.yml --ask-vault-pass
mise exec -- ansible-playbook -i /private/hosts.yml ansible/playbooks/verify.yml
```

Replace `/private/hosts.yml` with your inventory path. The deploy command changes
services on its target hosts. Keep secrets outside Git and avoid global `--diff` when
applying the playbooks.

## Usage

Use the
[organization playbook](docs/configuration.md#native-organization-reconciliation) to
connect standing Hermes profiles to Paperclip. For managers who need to hire other
agents, follow the [managed-profile example](examples/native-hermes-hire/README.md). It
shows a hire, a task report and retirement.

Use the [native Forgejo policy](docs/forgejo-delivery.md) to require checks and an
independent review before merge. For an existing repository, check its runner and
credentials before switching delivery. The optional
[board-governance recipe](recipes/board-governance/README.md) records agenda items,
minutes and approved follow-ups.

The verify playbook checks reachability. A service without a configured probe prints
`COVERAGE WARNING`. Check that each profile can sign in, use its model and report on its
own task. For updates and backups, see the [operations guide](docs/operations.md).

## Limitations

The [installation and recovery checks](docs/qualification.md) describe the tested setups
and the limits of that coverage. Rehearse upgrades and restores on a copy of your own
deployment. The runtime images have no hardening claim.

Network routes, model servers, dashboards and access policy remain site settings. A
fresh install needs values for those settings. The recipes come with examples.

## Further documentation

- [Configuration](docs/configuration.md) and
  [maintained components](docs/repositories.md)
- [Hindsight memory and Desktop viewer](docs/hindsight.md)
- [Development and contribution](CONTRIBUTING.md) and [quality checks](docs/quality.md)
- [Apache-2.0 license](LICENSE) and [third-party inventory](THIRD_PARTY.md)
