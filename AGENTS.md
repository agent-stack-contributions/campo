# Working on Campo

Campo is a self-hosted platform for running autonomous AI agent organizations. Read
[the Campo vision](docs/vision.md),
[the reference architecture](docs/architecture.md#reference-deployment), and
[the contributor guide](CONTRIBUTING.md) before changing how Campo installs or runs.

## Core design rules

- **Choose the best out-of-the-box behavior.** Use dynamic defaults that fit the
  environment rather than hiding finished features behind opt-ins. Respect explicit
  settings and keep safety checks in place.
- **Separate identity, role, and model.** Paperclip is the staffing source of truth for
  roles, pools, and reporting lines; Hermes executes the profile and keeps identity
  state; model bindings stay explicit and traceable.
- **Encapsulate every stack provider.** Keep each provider's deployment files, image
  overlays, patches, and helpers under `components/<domain>/<provider>/` (for example,
  `components/memory/hindsight/`, `components/agent-runtime/hermes/`) with minimal
  interfaces to other domains so you can swap or compare providers as siblings.
- **Keep the control plane modular.** Group Python code by capability under
  `control_plane/`. Keep helpers beside the features that use them. Shared capabilities
  (`routing`, `delivery`, `git_access`, `clients`) must stay independent of
  `control_plane/sandbox/`.
- **Separate user config from code.** Keep `examples/` for copyable end-user starter
  configs (`examples/sandbox/` and `examples/host/`). Put declarative pins and schemas
  under `config/` and test fixtures under `tests/fixtures/`.
- **Prefer native platform features and proven libraries.** Use supported upstream
  settings, plugins, and permissively licensed open-source packages (via the vetted
  package proxy in offline sandboxes) before writing custom wrappers, parsers, scorers,
  or linters. If a needed package isn't in the offline cache, request it instead of
  reimplementing it. Don't reimplement capabilities that the platform or a proven
  open-source library already provides without recording why the existing option doesn't
  fit. When enabling a feature needs companion components, install them in the same
  apply path.
- **Keep secrets and trust boundaries intact.** Put site choices in YAML and credentials
  in private files or secret stores. Never weaken access boundaries when changing
  defaults.

## Engineering discipline

- **Document non-obvious choices.** When changing a limit, default, or workaround whose
  reason the code can't show, record the constraint and trade-off right next to it. See
  [Document the reason](CONTRIBUTING.md#document-the-reason).
- **Write in plain English.** Describe what a component or change does in everyday words
  instead of dense internal shorthand (for example, write "the timer that syncs pull
  requests with Paperclip" instead of bare "delivery reconciler"). Don't coin new
  shorthand nouns; if a project term is unavoidable, define it in
  [the glossary](docs/glossary.md) and explain it on first use in docs, module
  docstrings, and PR titles. See
  [Write in plain English](CONTRIBUTING.md#write-in-plain-english).
- **Simplify instead of patching twice.** When the same custom workaround needs a second
  fix, stop and open a task to simplify it or move the behavior to the platform. In a
  design, list the platform features and libraries you checked and why any custom code
  remains.
- **Verify the real path.** Qualify setup, upgrade, and integration changes in
  disposable environments and update the docs people follow. State any step an operator
  still has to do by hand. See [the quality guide](docs/quality.md).
- **Clean up after the work.** Remove temporary files, images, VMs, and caches when a
  task ends or fails. State what stays and why. See
  [Clean up after the work](CONTRIBUTING.md#clean-up-after-the-work).
