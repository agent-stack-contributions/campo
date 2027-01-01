# Contributing

Campo is a self-hosted platform for autonomous AI agent organizations. Keep changes
focused, prefer native platform settings over custom wrappers, add regression tests for
bug fixes, and use synthetic data in tests and examples.

## Design principles

- **Build toward the vision.** Follow [the Campo vision](docs/vision.md): favor designs
  that preserve lasting agent identities, separate identity/role/model, and leave clear
  audit trails across sessions.
- **Keep coupling low.** Encapsulate each stack provider inside its own folder with a
  small, explicit interface so teams can swap or compare providers without rewiring the
  rest of Campo.
- **Reuse proven libraries before building.** Check the existing stack and the vetted
  package proxy (`campo-pypi` / `campo-npm` in offline sandboxes) before writing custom
  parsers, linters, readability calculators, or evaluation harnesses. Prefer well-known
  open-source packages with compatible licenses; if a package is missing from an offline
  sandbox cache, open a short library request instead of reimplementing it. Don't
  reimplement capabilities that the platform or a proven open-source library already
  provides without recording why the existing option doesn't fit. When the same
  workaround needs a second fix, open a task to simplify it instead of patching it
  again.
- **Describe what ships today.** Keep guides and examples honest about current behavior.
  Label future behavior as a goal until it works.

## Repository layout

Keep user-facing configuration separate from implementation:

- `docs/` and `examples/`: end-user guides and copyable starter configs
  (`examples/sandbox/` and `examples/host/`). Keep runtime scripts and test fixtures out
  of `examples/`.
- `config/`: declarative stack catalog, component pins (`config/catalog/`), and schemas
  (`config/schemas/`).
- `components/<domain>/<provider>/`: encapsulated stack integrations
  (`agent-runtime/hermes/`, `orchestration/paperclip/`, `memory/hindsight/`,
  `git-host/forgejo/`, `chat/zulip/`, `knowledge/vault/`, `governance/board/`,
  `packages/repository/`, plus shared image build tooling in `components/build/`).
- `deploy/`: thin cross-stack Ansible playbooks and shared roles that wire enabled
  components together.
- `control_plane/`: Python control plane grouped by capability (`routing/`, `delivery/`,
  `git_access/`, `advisory/`, `clients/`, and `sandbox/`).
- `tests/` and `qualification/`: automated tests, fixtures, and qualification harnesses.

Every top-level directory (except `LICENSES`) and every
`components/<domain>/<provider>/` directory must carry a non-empty `README.md`
explaining its role.

## Keep the default path working

Use [the reference deployment](docs/architecture.md#reference-deployment) when deciding
how a feature installs and runs. Both sandboxes and host deployments share the same
components and pins. Put site choices in YAML and credentials in private references.

If a change affects setup, upgrades, or recovery, test the documented path in a
disposable environment and record what you verified in the PR. Always answer one
question in the PR description: _What does the operator still have to do by hand, and
why?_ Verify that applying the same config twice preserves identities and existing work.

## Clean up after the work

Remove temporary files, images, VMs, and caches as soon as the work that needed them
ends, including after failures. If something stays on purpose (such as a recovery
snapshot or retry bundle), explain why next to the code and in the PR.

## Choose good defaults

Turn finished features on by default and fit values such as pool sizes to the machine.
Explicit settings win, and safety checks stay in place.

## Document the reason

When you change a limit, default, or workaround whose reason isn't obvious from the
code, record the constraint, trade-off, and what to re-test right beside the choice.
Skip comments that restate the code.

## Write in plain English

Avoid dense internal jargon in code, comments, docs, and PR titles. Dense compound nouns
spread across models and make files hard to review cold. Describe what a mechanism does
in plain words (for example, "the background timer that syncs Forgejo pull requests with
Paperclip tasks" instead of bare "delivery reconciler"). If a project term is
unavoidable, define it in [the glossary](docs/glossary.md) and explain it on first use.

## Before review

1. **Real stack.** If the change talks to Forgejo, Paperclip or the managed Hermes
   image, record a test or probe against the real service or image, or explain why it
   couldn't run. See [Run the checks](#run-the-checks).
2. **Reasons.** Add a short comment explaining each new or changed limit, timeout, retry
   or provider-specific branch. See [Document the reason](#document-the-reason).
3. **Nested data.** For external responses in JavaScript Object Notation (JSON), check
   each expected object before reading its fields. Handle missing values, nulls and
   values that aren't objects. Test malformed and empty responses.

## Run the checks

Run `mise run setup`, `mise run check`, and `mise exec -- pytest -q` before opening a
PR. In the PR description, answer one more question: _What existing platform feature or
open-source library did you check before writing new code?_ The
[pull request template](.github/pull_request_template.md) asks both questions. Git hooks
apply safe fixes locally, and CI enforces the full suite. See
[the quality guide](docs/quality.md) for rule sets and limits.

Keep independent review and delivery checks intact. Changes to permissions, CI, or
review policy require owner approval. Note breaking changes in the pull request
description so release notes capture them.
