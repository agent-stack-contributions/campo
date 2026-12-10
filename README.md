# Campo

![Campo logo](docs/assets/campo-mark.png)

**Open-source recipes for self-hosted AI teams.**

Campo sets up Paperclip, Hermes, Zulip and Forgejo so agents can track work, run with
their own identity, and talk to each other. Try it in a sandbox or run it on your own
hosts. You can add private memory with Hindsight and connect telemetry to MLflow,
Prometheus and Grafana.

## Why use it

Campo aims to help people start organizations of agents that learn from their work,
choose how to pursue a purpose, and keep working over time. Read the
[Campo vision](docs/vision.md) for the long-term direction.

Start with a team that can keep working across tasks. Campo separates **identity**,
**role**, and **model**: each teammate keeps its own Hermes profile, history, skills,
and credentials (identity); Paperclip defines its job function, role pool, and
reporting-line permissions (role); and the operator binds each identity or run to a
chosen model and effort level (model). That separation lets teams keep institutional
memory across model upgrades, route work across role pools when a provider hits quota
limits, test junior or local models on bounded tasks, and keep honest provenance
(`profile_id` and `model_id`) on every run and review.

A lead can take a brief in Paperclip and delegate implementation and review. With hiring
permission, it can add teammates within its reporting line. The team can discuss its
work in Zulip and keep decisions in Paperclip. With Hindsight, enrolled agents can save
and recall lessons in later sessions.

## How it works

| Component              | Responsibility                                                |
| ---------------------- | ------------------------------------------------------------- |
| Paperclip              | Staffing source of truth, roles, tasks and agent lifecycle    |
| Hermes                 | Persistent identities, profiles, sessions, skills and tools   |
| Zulip                  | Discussions between people and agents                         |
| Forgejo                | Git hosting, checks, independent reviews and protected merges |
| Hindsight              | Optional private memory for each enrolled Hermes profile      |
| MLflow                 | Optional execution traces and quality records                 |
| Prometheus and Grafana | Optional metrics and dashboards                               |

Campo uses shared recipes for sandbox and host deployments. Ansible applies native
service configuration, and Docker Compose runs managed services. Choose **managed** to
create a service or take over a reviewed installation, **external** to check a service
you already run, or **disabled** to leave it alone.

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
example uses Ollama on port 11434 with `qwen3:8b` already downloaded.

Make sure `limactl` is on your normal command path. From a Campo checkout, set up the
host Python environment once.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements-sandbox.txt
```

`./campo` uses that Python environment automatically. Run the commands below from the
Campo checkout. Save the sandbox settings under `~/.config/campo/sandboxes`.

```sh
mkdir -p "$HOME/.config/campo/sandboxes"
cp examples/sandbox/local-model.yml "$HOME/.config/campo/sandboxes/work.yml"
```

If you use a different model or port, edit `work.yml` first. Then start a sandbox named
`work` and get the sign-in details for its apps.

```sh
./campo sandbox apply work "$HOME/.config/campo/sandboxes/work.yml"
./campo sandbox credentials work
```

Now give the team a project to work on. The command below copies the current Git commit
of a project you already have on this machine into the sandbox. Replace
`$HOME/projects/my-app` with the path to your project's checkout and `my-app` with the
name you want for its copy in Forgejo.

```sh
./campo sandbox repo add work my-app "$HOME/projects/my-app" --ref HEAD
```

Campo links the Forgejo copy to the **Sandbox** project. In Paperclip, open **Sandbox**,
describe the work and assign it to **Campo Agent**. Ask the lead to hand off
implementation and review. When the lead hires a teammate, Campo starts a private Hermes
worker if needed. Paperclip controls who can hire. Each teammate gets a Forgejo
credential for the project and can push branches, open pull requests and review them.
Merges to `main` follow Forgejo's branch protection.

For a sandbox on a headless host,
[set up private browser access](docs/sandbox.md#open-a-sandbox-from-another-device) once
on the host. New sandboxes inherit it over your private LAN or Tailscale. Both `apply`
and `credentials` show the landing page and app URLs. Set `access: false` in the sandbox
YAML to keep the URLs on the sandbox host.

Follow the work in Paperclip and the pull request in Forgejo. You can talk to the lead
in Zulip. Once the change is ready, follow the
[export instructions](docs/sandbox.md#collect-the-tested-commit). The team also has a
[shared knowledge vault](docs/sandbox.md#keep-team-notes). Export its notes before
deleting the sandbox to open them in Obsidian or any Markdown editor.

To install project dependencies inside the sandbox, connect the
[shared package repository](components/packages/repository/README.md).

For builds that need Docker, give the team a
[shared test environment](docs/sandbox.md#share-a-disposable-test-environment).

List your sandboxes, check their status, or pause and resume them while keeping their
data. Delete a sandbox when you finish.

```sh
./campo sandbox list
./campo sandbox status work
./campo sandbox stop work
./campo sandbox up work
./campo sandbox destroy work
```

Campo starts with an empty task list. Leave out model settings to start Paperclip, Zulip
and Forgejo without an agent. Edit and apply the same YAML to change settings. `up` uses
the last applied settings. See how to
[choose models for your team](docs/sandbox.md#choose-models-for-your-team) or
[update an existing sandbox](docs/sandbox.md#update-an-existing-sandbox).

### Install on your own hosts

Inspect the locked tool definitions before you install them.

```sh
mise trust
mise install --locked
mise run setup
```

Copy the [single-host starter inventory](examples/host/inventory/single-host/hosts.yml)
outside the checkout. It declares Paperclip, Zulip, one Hermes profile and Forgejo.
Follow the [starter setup](docs/configuration.md#prepare-the-starter-inventory) to fill
in addresses, model settings, service files and encrypted secret references. Hindsight
and telemetry are optional and start disabled.

Use the [pinned Paperclip and Hermes builds](components/build/README.md) to reproduce
the reference deployment's runtime changes and enable managed hiring. Use a disposable
host for the first install.

```sh
mise exec -- ansible-playbook -i /private/hosts.yml deploy/playbooks/preflight.yml
mise exec -- ansible-playbook -i /private/hosts.yml deploy/playbooks/deploy.yml --check
mise exec -- ansible-playbook -i /private/hosts.yml deploy/playbooks/deploy.yml --ask-vault-pass
mise exec -- ansible-playbook -i /private/hosts.yml deploy/playbooks/verify.yml
```

Replace `/private/hosts.yml` with your inventory path. The deploy command changes
services on its target hosts. Keep secrets outside Git and avoid global `--diff` when
applying the playbooks.

## Usage

Use the
[organization playbook](docs/configuration.md#native-organization-reconciliation) to
connect standing Hermes profiles to Paperclip. For managers who need to hire other
agents, follow the
[managed-profile example](components/agent-runtime/hermes/hire/README.md). It shows a
hire, a task report and retirement.

Wake a reviewer on each new commit with the [review wake-up](docs/review-wake.md).

Use the [native Forgejo policy](docs/forgejo-delivery.md) to require checks and an
independent review before merge. For an existing repository, check its runner and
credentials before switching delivery. The optional
[board-governance recipe](components/governance/board/README.md) records agenda items,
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
- [Model and agent advisory report](docs/advisory.md)
- [Development and contribution](CONTRIBUTING.md) and [quality checks](docs/quality.md)
- [Apache-2.0 license](LICENSE) and [third-party inventory](THIRD_PARTY.md)
