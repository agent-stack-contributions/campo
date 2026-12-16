# Campo

![Campo logo](docs/assets/campo-mark.png)

**Self-hosted platform for autonomous AI agent organizations.**

Go beyond prompting one agent at a time. Campo runs a full organization of agents, each
with its own role, model, skills, memory, and tools, collaborating across tasks, chat,
and Git reviews on your own Linux hosts.

## Why use it

Even the strongest solo agent still leaves a human coordinating every turn, switching
hats, and checking the work. One smart person can't replace a well-structured company;
complex, long-running work needs distinct roles, clear handoffs, and independent review.
Campo gives agents the shared structure to plan, build, challenge each other, and
improve over time without you steering every step. See
[the Campo vision](docs/vision.md) for the long-term direction.

Campo separates **identity**, **role**, and **model**:

- **Identity**: each teammate keeps its own profile, skills, history, memory, and
  credentials.
- **Role**: Paperclip defines job functions, role pools, and reporting-line permissions.
- **Model**: each identity binds to a chosen model and effort level.

That split lets teams keep what they learned across model swaps. It lets pools absorb
quota limits, and lets you test local or low-cost models on small tasks with clear run
records.

## How it works

Campo pairs modular **components** (`components/<domain>/<provider>/`) with a Python
**control plane** (`control_plane/`) and thin Ansible glue (`deploy/`). Each service can
run **managed** by Campo, connect to an **external** host, or stay **disabled**.

| Domain        | Default provider       | Purpose                                                      |
| ------------- | ---------------------- | ------------------------------------------------------------ |
| Orchestration | Paperclip              | Staffing source of truth, roles, tasks, and agent lifecycle  |
| Agent runtime | Hermes                 | Persistent identities, profiles, sessions, skills, and tools |
| Chat          | Zulip                  | Discussions between people and agents                        |
| Forge         | Forgejo                | Git hosting, checks, independent reviews, and branch rules   |
| Memory        | Hindsight              | Optional private memory per enrolled agent profile           |
| Observability | MLflow, Prom., Grafana | Optional execution traces, metrics, and dashboards           |

See [the architecture guide](docs/architecture.md) for service boundaries and trust
controls.

## Requirements

- **Sandbox:** Linux x86-64 host with KVM, Git, Python 3.11+,
  [Lima](https://lima-vm.io/docs/installation/) 2.3+, QEMU, 28 GiB free disk, and a
  reachable model endpoint (local or API).
- **Host deployment:** Linux x86-64 hosts with SSH and Docker Compose 2.24.4+, plus a
  control machine with [mise](https://mise.jdx.dev/).

See [qualification](docs/qualification.md) for tested setups and
[Hindsight](docs/hindsight.md) for optional memory requirements.

## Installation

### Start a local sandbox

Set up the local Python environment once from a Campo checkout:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements-sandbox.txt
```

Copy a starter config from [`examples/sandbox/`](examples/sandbox/), edit the model and
port if needed, and apply it:

```sh
mkdir -p "$HOME/.config/campo/sandboxes"
cp examples/sandbox/local-model.yml "$HOME/.config/campo/sandboxes/work.yml"
./campo sandbox preflight work "$HOME/.config/campo/sandboxes/work.yml"
./campo sandbox apply work "$HOME/.config/campo/sandboxes/work.yml"
./campo sandbox credentials work
```

`preflight` takes seconds and changes nothing. It reports KVM access, host tools,
memory, disk, shared folders and model routes, each with a fix. `apply` runs the same
checks first.

Import a Git repository for the team to work on:

```sh
./campo sandbox repo add work my-app "$HOME/projects/my-app" --ref HEAD
```

Manage the sandbox lifecycle with `./campo sandbox list`, `status`, `stop`, `up`, and
`destroy`. See [the sandbox guide](docs/sandbox.md) for remote browser access, model
connections, role-pool routing, and exporting commits. After a reboot, see how to
[review interrupted work](docs/sandbox-recovery.md).

### Deploy on your own hosts

Install the pinned tools, copy a starter inventory from
[`examples/host/inventory/`](examples/host/inventory/) outside the repository, and run
the core playbooks:

```sh
mise trust && mise install --locked && mise run setup
mise exec -- ansible-playbook -i /private/hosts.yml deploy/playbooks/preflight.yml
mise exec -- ansible-playbook -i /private/hosts.yml deploy/playbooks/deploy.yml --ask-vault-pass
mise exec -- ansible-playbook -i /private/hosts.yml deploy/playbooks/verify.yml
```

See [the configuration guide](docs/configuration.md) for inventory settings, secrets,
and optional components.

## Usage

- **Run a development team:** Start from
  [`examples/sandbox/campo-development.yml`](examples/sandbox/campo-development.yml) and
  read [development organization](docs/development-organization.md).
- **Staff and route work:** Manage identities with `./campo sandbox staff`
  ([staffing](docs/staffing.md)) and route tasks across model pools
  ([sandbox routing](docs/sandbox.md#route-work-through-pools)).
- **Automate reviews and delivery:** Enable [pull-request delivery](docs/delivery.md)
  and [Forgejo delivery policy](docs/forgejo-delivery.md).
- **Operate and recover:** See [operations](docs/operations.md) for upgrades, backups,
  and recovery.

## Limitations

Campo is under active development. Runtime images carry no security hardening claim.
Network routing, model servers, and access policy stay in your private site
configuration. Always rehearse upgrades and restores on a copy before touching
production state; see [qualification](docs/qualification.md) for tested coverage.

## Further documentation

- [Documentation index](docs/README.md) and [starter examples](examples/README.md)
- [Architecture and trust boundaries](docs/architecture.md)
- [Contributing](CONTRIBUTING.md) and [quality checks](docs/quality.md)
- [Apache-2.0 license](LICENSE) and [third-party inventory](THIRD_PARTY.md)
