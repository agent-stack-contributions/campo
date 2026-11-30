# Contributing

Use supported platform settings first. Reuse maintained tools before adding code. Keep
changes focused and add a regression test for each bug fix. Use synthetic data in tests
and examples. Explain changes to permissions, storage and public APIs.

## Keep the default path working

Use the [reference deployment](docs/architecture.md#reference-deployment) when choosing
how a feature should install and run. Put shared behavior in the recipes. Use YAML for
site choices and private references for credentials.

If a change affects setup or upgrades, run the documented path in a disposable
environment and record what you verified in the pull request. Answer one question in the
PR description. What does the operator still have to do by hand, and why? Check that
applying the same configuration twice keeps identities and existing work. Update the
README when the path it shows changes. Keep builder and recovery steps in their own
guides.

## Run the checks

Run `mise run setup`, `mise run check` and `mise exec -- pytest -q` before opening a
pull request. Git hooks apply safe fixes and formatting. CI runs the checks again; a
local hook isn't a merge control. Read [the quality guide](docs/quality.md) for rule
sets, limits and exceptions.

Keep the independent review and delivery checks in place. Changes to permissions or
review rules need owner approval. Record breaking changes in `CHANGELOG.md`.

The repository owner approves publication of the exact source tree in a separate step.
CI and pull request approval cover changes to the repository.
