# Working on Campo

Read the [Campo vision](docs/vision.md), the
[reference architecture](docs/architecture.md#reference-deployment), and the
[contributor guide](CONTRIBUTING.md) before changing how Campo installs or runs.

- Keep the sandbox and host deployments on the shared recipes and component pins.
- Group Python code by capability under `campo_app/`. Keep helpers beside the features
  that use them. Shared capabilities must run independently of sandbox code. Keep code
  that serves a single deployment recipe beside that recipe.
- Use native platform settings and integrations. When someone enables a feature, its
  dependencies belong in the same apply path.
- Put site choices in YAML and keep credentials in private files or secret stores. Keep
  the existing access boundaries when changing defaults.
- When changing a limit, default or workaround with a reason the code can't show, record
  that reason next to the choice. See
  [Document the reason](CONTRIBUTING.md#document-the-reason).
- For setup and upgrade changes, test the default path and update the instructions
  people follow. Explain any step they still need to do by hand.
- Use disposable environments to qualify changes. See the
  [quality guide](docs/quality.md) for the existing checks.
