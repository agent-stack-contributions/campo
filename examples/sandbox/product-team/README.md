# Product team

A starter team for building a product with a screen, such as a web app. It's for owners
who want something people enjoy using, not only something that passes its tests.

## The team

| Agent              | Responsible for                                   | Doesn't                 |
| ------------------ | ------------------------------------------------- | ----------------------- |
| Product Lead       | Tasks, order of work, questions to the owner      | Write product code      |
| Architect          | Stack, layout, data model, trust boundaries, ADRs | Routine PRs or features |
| Designer           | Screens and every word in them                    | Approve its own design  |
| Engineer           | App, tests and technical notes                    | Merge its own work      |
| Reviewer           | Whether it works: rules, permissions, tests       | Fix what it reviews     |
| Usability Reviewer | Whether a person can use it, judged by trying to  | Redesign the screens    |

You approve the scope, each screen's design, purchases, real data and going live. Expect
to look at every screen yourself in the beginning. Compare what you find with the
Usability Reviewer's report. Once it finds what you find, check milestones instead.

## Start the team in a sandbox

1. Copy this folder next to your other sandbox settings:

   ```sh
   mkdir -p "$HOME/.config/campo/sandboxes"
   cp -R examples/sandbox/product-team "$HOME/.config/campo/sandboxes/product-team"
   ```

2. [Choose the models](#choose-the-models) and set them in `sandbox.yml`. The file
   expects two [host connections](../../../docs/sandbox.md#choose-models-for-your-team),
   `codex` and `claude`. With one provider, use its connection for both entries.
3. Edit the instructions in `team/agents/` if you want to change the team. Do it before
   the first apply: Campo hires the team once and refuses a changed team afterward.
4. Apply the settings and import your repository. The import hires the team.

   ```sh
   ./campo sandbox apply product "$HOME/.config/campo/sandboxes/product-team/sandbox.yml"
   ./campo sandbox repo add product my-project /path/to/my-project --ref HEAD
   ```

5. Fill in [`brief.md`](brief.md) and give it to the lead as the first task.

## Choose the models

Campo can rank models for each role from public benchmarks. Run this in your Campo
checkout on a computer with internet access:

```sh
./campo advisory priors fetch --out priors-snapshot.json
./campo advisory priors show priors-snapshot.json --role designer
```

Use these names for `--role`:

| Agent              | `--role`             |
| ------------------ | -------------------- |
| Product Lead       | `lead`               |
| Architect          | `architecture`       |
| Designer           | `designer`           |
| Engineer           | `engineering`        |
| Reviewer           | `reviewer`           |
| Usability Reviewer | `usability-reviewer` |

1. Choose the Architect, Designer and Engineer first. Reserve higher reasoning effort
   for the Architect, who runs rarely on foundational choices (stack, layout, schema,
   trust boundaries). Everyday building and routine PR review run well on `medium`
   effort without burning subscription quota.
2. Then choose each reviewer from a different provider than the agent whose work it
   checks: the Reviewer from another provider than the Engineer, and the Usability
   Reviewer from another provider than the Designer. Models from one provider tend to
   miss the same problems. A slightly lower rank is a fair price for that.
3. Take only models that your connections offer. Add an entry under `models` for each
   one and assign it under `agent_models`. Agents you don't list use `default_model`.

Add `--frontier-only` to see only models that no cheaper model beats. The ranking is a
starting point. No public benchmark tests usability reviews, and most design benchmarks
tried only the highest effort. Your own first tasks tell you more. See
[External benchmark mixes](../../../docs/advisory.md#external-benchmark-mixes).

## Choose the size of the team

- **One or two agents** are enough for a small change, a script or a prototype you'll
  throw away. Keep the Engineer and the Reviewer.
- **All six** pay off when other people will use the result and the codebase will grow
  beyond a quick prototype.
- **More than six** rarely helps at the start. Add a specialist when the same kind of
  problem comes up twice, for example security or data migration.

Remove an agent by deleting its folder and its entry in `team/.paperclip.yaml`. Then
remove it from the lead's instructions and from `agent_models` in `sandbox.yml`.

## Use the team in Paperclip without Campo

The `team` folder is an
[Agent Companies package](https://github.com/paperclipai/paperclip/blob/master/docs/companies/companies-spec.md),
the format Paperclip imports. For a Paperclip server you run yourself:

```sh
npx paperclipai company import ./team --target new
```

Paperclip runs imported agents on Claude unless you add an `adapter` to
`team/.paperclip.yaml`. Paperclip Cloud refuses imports, so create the agents there by
hand and copy the text below the header of each `AGENTS.md`.

Don't run this import against a Campo sandbox. Some of the agents would lose their
instructions. Use `organization.package` as in `sandbox.yml`.

## Current limits

- **Seeing the app.** Campo's sandbox agents don't have browser or image tools yet. They
  can run Chromium from the terminal, but they can't look at the picture. The Usability
  Reviewer stops and says so. Until that changes, try each screen yourself.
- **Automatic checks.** Campo's starter [project check](../../project/README.md)
  supports Python (`requirements.lock`) and JavaScript/TypeScript (`package-lock.json`)
  projects.
- **Package contents.** Campo reads the agents. It refuses a package with projects,
  tasks, skills or nested teams instead of skipping them.
