# Quality checks

This policy applies before the first public release. Existing code must pass. The sole
exemption is the bounded known-failure list in
`qualification/quality/known-failures.yml`; every entry names an open follow-up, an
owner and a removal condition. A green source check doesn't prove a deployment, a model
run or a full-stack restore.

## Install and run

Install [mise](https://mise.jdx.dev/) and inspect the project tasks before you trust
them. Use these native commands:

```sh
mise trust
mise install --locked
mise run setup
mise run check
mise exec -- python -m pytest -q
```

`setup` installs hash-locked Python tools, locked Node tools and native Git hooks. Hooks
apply safe Python fixes and format authored files. Inspect and stage those edits before
committing again. Hooks don't stage changes for you. CI repeats the checks even if a
caller skips a local hook.

## One pinned check environment

`config/catalog/check-image.yml` pins the one image that defines green. It builds `FROM`
the pinned Hermes base so the OS matches the workers, and it adds one layer,
`/opt/campo-check`. All consumers call `/opt/campo-check/bin/campo-check`:

- Authors run the staged tool tree as a non-writable mount in their worker:
  `/opt/campo-check/bin/campo-check run`.
- Reviewers run the image in a credential-free place, never in their own worker:
  `docker run --rm --network=none --user 65534:65534 --cap-drop=ALL --read-only IMAGE_ID`.
- `./campo` builds and stages the image. It doesn't run checks.
- `campo-check compare A.json B.json` exits 0 when two runs of one commit match, and
  exits non-zero otherwise.
- `campo-check docs REV --source REPO --output FILE` runs Vale on any repository's
  tracked Markdown. It uses the repository's `.vale.ini`, or the plain-English starter's
  settings when it has none. It exits 0 with no error-level finding, 1 with some, and 3
  when the environment is unusable.

Exit 0 means failures equal the known-failure list, 1 means red (an unlisted failure or
a stale entry) and 3 means the environment is unusable. Exit 3 never produces results.
`quality:audit` (pip-audit, npm audit) needs a network and isn't part of `check`.
`.github/workflows/quality.yml` is a second environment and isn't the reference.

## How the tools stay up to date

The version of one tool appears in more than one place: the requirements, a lock file,
the check image pin and sometimes a test. An update must change them in one pull
request. `.github/renovate.json5` holds the rules that let
[Renovate](https://docs.renovatebot.com/) choose the versions together.

The maintainer runs the weekly Renovate job on their own machines, outside this
repository.

After Renovate has changed the versions, the job does the steps that need more than
that:

1. Copy new action commits to the other files that name them.
2. Rebuild the check image, format the repository with the new tools and refresh
   `config/catalog/check-image.yml`.
3. Run `campo-check run` in that image.

A green update becomes a pull request, which needs the usual reviews. When a new version
finds problems in the Campo code, the job leaves that tool out and gives the agent team
a task with the errors. The version follows once their fix is on `main`.

To hold a version back, add a rule with the reason to `.github/renovate.json5`.
Dependabot still opens pull requests for security problems, but not for routine updates.

## What must pass

| Area         | Checks                                                                              |
| ------------ | ----------------------------------------------------------------------------------- |
| Python       | Ruff, strict mypy for production, test-body checks and focused Pylint design checks |
| Structure    | Import Linter for package dependencies and ls-lint for names                        |
| Recipes      | Ansible Lint's production profile, syntax checks and rendered definitions           |
| Workflows    | actionlint with ShellCheck, plus offline zizmor                                     |
| Writing      | Prettier, markdownlint, Vale and local links                                        |
| Supply chain | Full-history and staged Gitleaks, Python and Node audits, SPDX license coverage     |

Production modules have a 500-line limit. Functions have limits of 10 for complexity, 12
branches, 50 statements and five arguments. Review cohesive responsibilities when a
limit fails; don't split code into arbitrary fragments. Architecture contracts protect
dependency direction. No custom files-per-folder counter runs.

Ruff flags unnamed comparison values in the test VM launcher. Independent review checks
the [reason for consequential choices](../CONTRIBUTING.md#document-the-reason),
including values inside configuration and command-line strings.

Mypy checks all first-party Python. Tests may use untyped fixtures, but their bodies
still get checks. Native mock-method replacement has a named exception in the two
existing mock-heavy test modules. There is no missing-import or whole-module error
suppression. Dynamic JSON mappings describe native wire formats; strict mode isn't a
substitute for runtime field validation.

Vale uses pinned Microsoft and write-good rules. The pinned warning rules all have
explicit error levels, so the native CLI and hook both refuse them. The reading-level
rule uses the published Flesch-Kincaid formula with a grade-10 limit. Its small local
copy keeps the alert text consistent with that limit. Upstream rule bytes stay intact.
The vocabulary admits product names and genuine technical terms. Review still has to
check context, accuracy and the meaning of a rewrite.

## Evidence and exceptions

Generated output, raw evidence, license text and vendored code keep their exact bytes.
They don't go through formatters or prose checks. Authored qualification notes do.
Secret and license checks still cover the retained material.

An exception must name the rule and location and explain why it doesn't apply. The
existing source exceptions preserve published API signatures or mark a validated native
process or HTTP boundary. Tests use synthetic credentials and isolated resources. They
never receive production signing or delivery keys. A suppression isn't a substitute for
a regression test or an unresolved finding.

The Node lock has one scoped override: the Markdown math parser uses patched KaTeX
0.18.2. The default dependency had advisory hits. The suggested CLI downgrade introduced
high alerts in its trial. Remove the override when the upstream dependency range admits
a patched version and the checks pass.

Tool versions, native download hashes and style sources live in the lockfiles and
`.vale/packages.json`. Advisory feeds change over time. Keep their dates and results; an
unavailable feed isn't a clean scan. Offline workflow checks have a narrower scope than
online audits. Runtime-image alerts remain distinct from source checks and need their
own disposition.

The `quality` workflow needs code, architecture, docs and security jobs to succeed.
Branch rules must require its result before release admission. Failure, cancellation or
a skipped job can't count as success. Existing native execution, independent review and
owner requirements stay in place. Quality-policy changes need owner review. Publication
and production adoption still need their own approvals.

Use the [checklist before review](../CONTRIBUTING.md#before-review) to check real
service tests, reasons for limits and provider choices, and nested JSON responses. If
you skip a live probe, follow
[What blocks an offline Forgejo pull request](#what-blocks-an-offline-forgejo-pull-request).

## What blocks an offline Forgejo pull request

The offline sandbox can't produce some evidence. The sandbox has no Docker daemon, no VM
tools such as `limactl`, no real host and no internet. Examples are the live
disposable-guest drain probe in pull request #203 and the live Paperclip and gateway
checks in pull request #206.

A live host or VM probe belongs in host qualification: the `native-installation` job,
**Release qualification** (see [Run the checks](qualification.md#run-the-checks)), or a
VM an operator starts with `campo sandbox test start`. It doesn't block an offline
Forgejo pull request when all three of these hold:

1. The pull request states which live probe it didn't run, and why.
2. Offline tests cover the changed logic with simulated services, and they ran on the
   exact commit.
3. The pull request names the host-qualification run that will cover the probe. That run
   happens before anyone releases the change or applies it to a live host.

This doesn't change who reviews. Every pull request still needs an independent review
and an executed review of the exact commit. A reviewer still blocks a pull request for a
real correctness, security or data-loss problem, even when a live probe is the one way
to prove it. In that case the reviewer requests changes, or asks for the host run before
merge. Changes to trust, quality or test policy still need owner review.

Before you ask for a verification review, run the evidence check in verify mode. Give it
the reviewer, the review task and the evidence list:

```bash
./campo delivery evidence-check --reviewer <agent-id> --task <task-id> --mode verify \
  --git-url <forgejo-url> --evidence evidence.json
```

[Check evidence before you ask for a review](delivery.md#check-evidence-before-you-ask-for-a-review)
explains the evidence list and the exit codes. Don't send the request while evidence is
unreadable, missing or needs a live host to produce. Ask the owner for a small packet
that holds that evidence and nothing else, or move that item to host qualification. An
`unknown` result doesn't hold the request, but the verdict stays preliminary until it's
settled.

## Reuse in another repository

Use this repository as a reviewed example. Copy the tool configuration and locks; merge
Python settings into the new project's `pyproject.toml` without replacing its package
metadata. Keep rules that match its languages. An Ansible recipe needs the production
Ansible profile and rendered schema checks. A Python package needs an Import Linter
contract based on its real dependency layers.

Run `mise run setup` in that checkout to install its native hooks. This doesn't install
hooks across other repositories. Prove each relevant check with a bad input and a
repaired input, then require the combined CI result on its protected branch. Preserve
separate execution and review gates. A copy of a configuration file isn't proof that a
merge rule enforces it.

Protect quality-policy edits with owner review. Use native dependency-update PRs and
review pin changes; don't update tools through a floating installer script. Keep
ordinary source fixes separate from changes that relax a check.

The recipes test partial Compose overlays with the native Compose tag parser before
schema validation. This doesn't prove a merge with upstream configuration or a running
service. Hadolint's root build-user exception applies to one image recipe; its mandatory
Compose user setting has a separate non-root check. Scheduled link checks use the
network; a failed request isn't a clean result.

## Required tests and branch rules

The `quality` check covers code, architecture, writing and supply chain checks. Unit
tests run in the separate **required `qualification` check**. Require both; never
replace the test check with `quality`. Keep all existing native integration, independent
executed-review and owner-review requirements. A green linter job isn't evidence that
tests passed. Check each native result before merging.

The staged secret scan belongs to the commit hook. CI scans complete Git history; it
doesn't claim coverage from an empty index.

Mise creates and selects the project's Python environment through its native
virtual-environment setting. CI invokes Python through `mise exec`; shims alone don't
activate that environment. The tool manager doesn't replace a required test with a
successful dependency install.

Setup checks the hash lock against the declared Python inputs with pip's native
resolver. `pip check` then checks the installed package requirements. Pull-request
checks run once per update; main has its own post-merge run.

The Ansible commit hook uses the native YAML formatter. Other authored text formats use
Prettier where it has a parser; unknown formats stay untouched.

Required commands name their reviewed configuration files. A new nested tool
configuration mustn't weaken a check. Maintainer review covers alternate control files
and mise task directories too. New repositories must set CODEOWNERS to their own
admitted maintainers. Broad `noqa` and type-ignore comments fail Ruff; name a specific
rule and explain a necessary exception.

## Test the gates themselves

Run `mise run quality:regressions`. The required `quality` result also needs this job to
pass. It has no optional environment flag and no skipped tests. Each case copies this
checkout's source and policy into a temporary directory. It runs the native command from
this repository's mise task, checks its refusal, then checks the corrected input. It
doesn't replace a checker with a new lint implementation.

The cases cover names, types, complexity, file size, architecture, plain English,
Markdown, links, workflow injection and license text. They also test the real secret and
format hooks, blanket suppressions, nested Ruff configuration and Git ignore rules. The
package repositories test their import contracts. This recipe repository tests the
Ansible production profile where no production Python import layer exists. Tests use the
installed toolchain; these source copies aren't a security sandbox. The separate
independent verifier remains credential-isolated.

CI retains the JUnit record, including each native refusal and correction, for 14 days.
A red result, timeout or missing tool fails the job. It can't count as a passing
required `quality` check. Test-policy edits need owner review. Tests never commit a test
key. The secret-hook case generates and deletes its useless key inside temporary Git. It
retains redacted scanner output.

Ruff lint and format commands name the reviewed root config and use
`--no-respect-gitignore`. A nested config or Git ignore rule mustn't hide a Python
violation. Deliberate vendor and build exclusions remain in the reviewed tool policy;
this isn't a claim to lint all raw evidence or dependencies.

The source inventory comes from `git ls-files`. Add new source to Git before running
these checks. Ignored or untracked local files never enter a test copy. A dedicated
regression checks that boundary. Tool environments still inherit the caller context; the
temporary copies aren't a security sandbox.

## Recovery drills

`tests/test_recovery_drills.py` runs Quality's three recovery drills on disposable
fixtures. They change state, so they aren't part of the non-mutating
`./campo sandbox doctor`, and they don't run at the end of `apply` or `upgrade`. Each
drill names its failure:

- `duplicate-review-after-timeout`: a review task request loses its reply, and the retry
  creates no second task.
- `apply-while-primary-model-down`: apply converges with a warning when the primary
  model is down and its fallback answers. It stops, naming the model, when the fallback
  is down.
- `one-step-sync-after-rejected-proposal`: one `repo sync` of the corrected revision
  retires the rejected proposal and leaves the base unchanged.

Each of the first two also runs against a broken double, to show that the drill can
fail.

## Approve once

Automated checks and independent executed review complete before owner review. GitHub's
required code-owner review holds changes to trust and quality controls. The owner
approves in GitHub. GitHub then merges automatically when every required check and
review passes. A later source change needs fresh verification and approval. The
publisher never submits the owner's approval. It reports independent evidence.

The `owner-approval` workflow reruns on native review events. It uses a GitHub token
with read permission to check that the owner approved the current commit, including
after a push that leaves the diff unchanged. It also checks both paths of a renamed
file. No App key or model access enters CI. Missing or incomplete evidence holds the
merge. The separate code-owner rule still applies.

The check runs its script and rules from the base commit, so a pull request can't change
its own check, and fails closed if the checked-out commit differs from the pull
request's `base.sha`. Git supplies the changed files and their modes, and the head is
never checked out. Every path needs the owner unless `merge_paths` in
`.github/owner-review-policy.json` lists it. The list admits five raster image formats
(`png`, `jpg`, `jpeg`, `gif`, `webp`). It leaves out SVG because SVG files can carry
scripts or active content. Python's `fnmatch` lets `*` match `/`, so `docs/*.md` also
covers nested directories under `docs/`. `merge_paths` relaxes this exact-head check
alone; the catch-all `* @henss` code-owner rule still requires owner approval to merge.
Protected files, links, executable files and submodules need the owner even there. Pull
requests from forks don't merge automatically because external branches require manual
merge review before untrusted changes can land.

A pull request can still edit the workflow file that runs the check. Keep the required
code-owner review on. A base branch other than `main` supplies its own copy of the
check, so don't rely on a result from such a pull request.

## Review-event handoff

GitHub can keep an earlier failing run even after a later run with the same job name
passes. The native `Owner review handoff` workflow re-executes those earlier held runs
after a successful review-event check. It selects the same workflow, head commit and
branch. It leaves other workflows and revisions alone.

The handoff runs from the trusted default branch with `Actions: write`. That short-lived
token can manage this repository's Actions runs and artifacts. It has no `Contents`,
pull-request review or repository-administration permission and receives no App keys.
The job never checks out candidate code or downloads artifacts. It requests native
reruns; the original checks read the current review again and determine their own
result.

The owner check keeps its read permission, and native code-owner review stays in place.
The handoff skips rerun-generated events to prevent a loop. It must first land on the
default branch; the bootstrap PR can still need an operator to rerun its earlier held
checks after the owner's approval. A failed handoff remains visible in Actions and holds
delivery until the required checks pass.

`zizmor` flags `workflow_run` as a privileged trigger. The exception in
`.github/zizmor.yml` covers this trigger's exact line. It doesn't disable checks for
unsafe checkout, caches, token exposure or template injection. The job has no candidate
checkout, artifact download, cache or repository secret.

The pinned security linter doesn't catch every unsafe checkout pattern. A small JSON
Schema guard checks this metadata job's structure with the existing `check-jsonschema`
tool. It admits the pinned API action and Actions permission; it rejects extra steps,
checkout and wider permissions. Committed negative and positive tests exercise those
denials and show that a privileged trigger in a different workflow still fails the
native security linter. API script changes still need independent source review and the
owner's approval.

## README reader standard

Follow the
[Good Docs Project README guidance](https://www.thegooddocsproject.dev/template/readme).
Start with the problem, audience and purpose before introducing implementation terms.
Use the same reader journey across the component and recipe repositories: why use it,
how it works, requirements, installation, usage, limitations and further documentation.
The examples and explanations must fit this project, not repeat another project's text.
Keep user installation separate from contributor setup.

The required docs check uses the native MD043 rule in markdownlint with a
README-specific heading list. A small invocation file calls the published markdownlint
API with the reviewed config and README text. It adds no rules or parser. This avoids
the CLI's discovery of alternate configs and ignore files. Inline Markdown comments
can't disable that structure check. Vale keeps its established language rules and
rejects internal ticket references in authored public Markdown. Preserve meaningful
limits with descriptive explanations. Keep private review history in the operator's
private records. These checks don't establish that a reader understands the project or
that the text contains no private details.

Run `mise run quality:regressions` to exercise this checkout's rules. The committed
cases remove and reorder sections, attempt inline suppression, shadow root configuration
and insert an internal reference. Each must fail before its corrected form passes. CI
retains the actual checker output in the existing JUnit artifact. The local README hook
checks structure; CI repeats the check regardless of local hook use.

### Independent reader review

Before merging a README change, use the existing private independent-review route. First
give a separate reader the proposed README alone, with no organization memory, source
files or earlier chat. Ask it to explain:

1. What problem does this solve, and who needs it?
2. What does this component do, and what must the user provide outside this package?
3. How can a user install and try it, and what result should they expect?
4. What limits matter, and what do any verification claims establish?

Each answer must cite a passage. Missing or ambiguous answers require a revision, not an
invented explanation. Then check the claims against the implementation and execution
results. Keep both assessments with the exact commit and tree in private review records.
A style score or a set of present headings isn't a substitute for this review. No
prompts or model results enter hosted CI.

Support documented examples with execution evidence. Label a syntax check, synthetic
policy check or test suite as such; none proves an end-to-end production deployment.
Keep infrastructure-dependent tests and their skipped results visible. Updating a README
doesn't complete a pending qualification row.
