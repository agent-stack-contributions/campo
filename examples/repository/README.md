# Plain-English starter for a project repository

Copy these files to the root of a repository the team works on. They give agents and
people the same writing rules, a rule to use existing tools before writing custom code,
and a check that finds unexplained jargon.

| File                                 | Purpose                                                                   |
| ------------------------------------ | ------------------------------------------------------------------------- |
| `AGENTS.md`                          | Writing, reuse, and pull request rules for agents.                        |
| `GLOSSARY.md`                        | The project's terms in plain words.                                       |
| `.vale.ini`                          | The [Vale](https://vale.sh) settings.                                     |
| `.vale/styles/plain-english`         | Jargon to replace and acronyms to spell out.                              |
| `.vale/styles/config/...`            | The words the spelling check accepts or rejects.                          |
| `.forgejo/pull_request_template.md`  | Pull request checklist for Forgejo repositories.                          |
| `.forgejo/workflows/docs.yml`        | Runs Vale on each pull request in a Campo sandbox.                        |
| `.github/pull_request_template.md`   | Pull request checklist for GitHub repositories.                           |
| `.github/workflows/pr-checklist.yml` | Enforces the pull request checklist on GitHub (including API-opened PRs). |
| `.github/workflows/docs.yml`         | Runs Vale on each GitHub pull request.                                    |

Merge these sections into an existing `AGENTS.md` instead of replacing the file.

## What the check finds

- Words that aren't in the dictionary or the project's accepted terms (`Vale.Spelling`).
  New coined words show up here first.
- Terms from `reject.txt` (`Vale.Avoid`).
- Jargon listed in `Glossary.yml`, with the plain word to use instead.
- Acronyms without their full words earlier in the same file (`Acronyms.yml`).

Run it from the repository root:

```sh
vale --config .vale.ini --no-global .
```

The rules use Vale's own rule types and need no extra packages. The check works without
a network.

## Run it in a Campo sandbox

Copy `.forgejo/workflows/docs.yml` into a repository that the sandbox admits to Forgejo
Actions. The Campo check image runs the check on each pull request's exact commit and
posts the `campo/docs` commit status. The status is advisory unless the delivery policy
requires it. The workflow works even without the Vale files: the image then uses these
settings. The sandbox YAML's `actions.docs_check: false` turns it off for every
repository.

## Configure or turn it off

- Change a rule's level in `.vale.ini`, for example `plain-english.Acronyms = error`.
  Vale fails on errors and not on warnings, so `warning` gives advice and `error`
  blocks.
- Turn one rule off with `plain-english.Glossary = NO`.
- Remove `.vale.ini` and the `.vale` folder to drop the check. Keep `AGENTS.md` if you
  still want the writing rules. In a Campo sandbox, also remove
  `.forgejo/workflows/docs.yml`, or the image's default settings still run.
