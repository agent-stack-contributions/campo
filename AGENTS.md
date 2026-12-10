# Working on Campo

Read the [Campo vision](docs/vision.md), the
[reference architecture](docs/architecture.md#reference-deployment), and the
[contributor guide](CONTRIBUTING.md) before changing how Campo installs or runs.

- Keep the sandbox and host deployments on the shared components (`components/`) and
  pins (`config/catalog/`).
- Encapsulate each stack provider under `components/<domain>/<provider>/` (for example,
  `components/memory/hindsight/`, `components/agent-runtime/hermes/`) with minimal
  interfaces to other domains so you can swap or compare providers as siblings.
- Group Python control-plane code by capability under `control_plane/`. Keep helpers
  beside the features that use them. Shared capabilities must run independently of
  `control_plane/sandbox/`. Keep code that serves a single component beside that
  component under `components/`.
- Keep `examples/` limited to copyable end-user starter configurations
  (`examples/sandbox/` and `examples/host/`). Put test fixtures under `tests/fixtures/`.
- Use native platform settings and integrations. When someone enables a feature, its
  dependencies belong in the same apply path.
- Put site choices in YAML and keep credentials in private files or secret stores. Keep
  the existing access boundaries when changing defaults.
- When changing a limit, default or workaround with a reason the code can't show, record
  that reason next to the choice. See
  [Document the reason](CONTRIBUTING.md#document-the-reason).
- For setup and upgrade changes, test the default path and update the instructions
  people follow. Explain any step they still need to do by hand.
- When the work that needed them ends, remove temporary files, images, VMs and caches.
  This applies to Campo code and to the environments you use to qualify a change. Say
  what you keep and why. See
  [Clean up after the work](CONTRIBUTING.md#clean-up-after-the-work).
- Use disposable environments to qualify changes. See the
  [quality guide](docs/quality.md) for the existing checks.
