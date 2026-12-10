# Contributing

Use supported platform settings first. Reuse maintained tools before adding code. Keep
changes focused and add a regression test for each bug fix. Use synthetic data in tests
and examples. Explain changes to permissions, storage and public APIs.

## Design toward the vision

The [Campo vision](docs/vision.md) sets the direction for the project. Favor designs
that help a team carry work and lessons across sessions, make decisions within its
grants, and leave a record others can learn from. When adding an approval, explain what
decision it protects and who has the authority to make it.

Describe what the current release does in guides and examples. Call future behavior a
goal until people can use it.

## Repository layout

Keep user-facing configuration separate from implementation, and encapsulate each stack
provider inside its own directory so you can swap or compare providers with minimal
changes elsewhere:

- `docs/` and `examples/`: end-user guides and copyable starter configs
  (`examples/sandbox/` and `examples/host/`). Keep runtime scripts and test fixtures out
  of `examples/`.
- `config/`: declarative stack catalog, component pins (`config/catalog/`), and schemas
  (`config/schemas/`).
- `components/<domain>/<provider>/`: encapsulated stack integrations (such as
  `components/agent-runtime/hermes/`, `components/orchestration/paperclip/`,
  `components/memory/hindsight/`, `components/forge/forgejo/`,
  `components/governance/board/`, `components/packages/repository/`, and shared image
  build tooling in `components/build/`).
- `deploy/`: thin Ansible playbooks and roles that wire enabled components together.
- `control_plane/`: Python control plane grouped by capability (`routing/`,
  `review_wake/`, `forgejo_access/`, `advisory/`, `clients/`, and `sandbox/`).
- `tests/` and `qualification/`: automated tests, fixtures, and qualification harnesses.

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

## Clean up after the work

When a feature creates temporary files, images, VMs or caches, it removes them once it
no longer needs them, including after a failure when nothing will reuse them. If
something stays on purpose, such as a recovery snapshot or a bundle kept for a retry,
say why next to the code and in the guide. After qualifying a change, delete the
disposable environments and test images you made, and list anything you kept in the pull
request.

## Document the reason

When you change a limit, default, workaround or unusual behavior, explain the choice if
the reason isn't clear from the code. Name the constraint, failure or trade-off that
shaped it. Where it helps, say what could break or what to test before changing it
again. Skip comments that repeat the code.

Keep the reason next to the choice. If it spans files, link to a short design note. For
files that can't carry comments, use the schema description or link to a guide from the
nearest authored file. Put supporting evidence in the pull request and keep the reason
in the repository so it survives the merge.

## Run the checks

Run `mise run setup`, `mise run check` and `mise exec -- pytest -q` before opening a
pull request. Git hooks apply safe fixes and formatting. CI runs the checks again; a
local hook isn't a merge control. Read [the quality guide](docs/quality.md) for rule
sets, limits and exceptions.

Keep the independent review and delivery checks in place. Changes to permissions or
review rules need owner approval. Record breaking changes in `CHANGELOG.md`.

The repository owner approves publication of the exact source tree in a separate step.
CI and pull request approval cover changes to the repository.
