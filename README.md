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

### Try Campo in a disposable sandbox

On a Linux x86-64 host with hardware virtualization, install Git, Python 3.11 or newer,
[Lima](https://lima-vm.io/docs/installation/) 2.3 or newer and QEMU. With at least 28
GiB of free disk space, run this from a Campo checkout.

```sh
./campo sandbox up demo
```

Campo boots Ubuntu, installs Paperclip, Hermes, Zulip and Forgejo, and prints local URLs
after a sample task and chat exchange pass. The demo model responds to the sample task
and greeting without a model account. See the [sandbox guide](docs/sandbox.md) for
sign-in and teardown.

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
