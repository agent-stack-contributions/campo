# Native Forgejo delivery

Use Forgejo to control who can submit, review and merge code. You need no extra merge
service for these rules. This opt-in recipe configures private repositories on the
catalog's pinned Forgejo 15.0.12 image. It doesn't replace a live delivery system or
provision a runner. See [production admission](forgejo-production.md) for that boundary.

## Who does what

| Identity             | Access and responsibility                                                                         |
| -------------------- | ------------------------------------------------------------------------------------------------- |
| Author               | Reads the main repository; pushes changes to its own fork and opens PRs.                          |
| Execution verifier   | Reads source and approves the exact commit after isolated tests pass.                             |
| Independent reviewer | Reads source and approves the exact commit after review.                                          |
| Merger               | Requests a native merge or enables native automatic merge; can't supply either required approval. |
| Operator             | Creates accounts and admits policy with an administration token held outside workers.             |

The verifier and reviewer have read access to code and write access to pull requests.
Forgejo lets a team write reviews without write access to code. All listed reviewers
**and** the execution verifier must approve. This is an exact set, not a pool from which
any two accounts may approve. Each identity must be distinct.

Checks alone aren't an identity boundary: a repository writer can publish a status. The
merger still needs both reviews, even if it posts a fake passing check. Missing or
failed checks still block delivery. The pinned server needs source write access for the
merger: a merger with source read access reaches the merge API but the native push hook
rejects the update. Keep this credential outside workers and candidate jobs.

## Apply the policy

Create the private organization, repository and separate accounts in native Forgejo
first. Review their existing grants. The recipe refuses unexpected team membership,
broader direct grants and server-administrator accounts among the delivery roles. It
doesn't remove those grants behind your back.

Add these variables to your private inventory. Keep the token file on the Ansible
control machine; it's not a worker or runner secret.

```yaml
stack_forgejo_policy_admitted: true
stack_forgejo_origin: https://git.example.org
stack_forgejo_operator_token_file: /private/forgejo-operator-token
stack_forgejo_repositories:
  - owner: example-org
    name: example-project
    branch: main
    authors: [change-author]
    execution_verifier: test-verifier
    reviewers: [code-reviewer]
    mergers: [delivery]
    status_checks: [qualification/tests]
```

Run the standard Ansible command:

```sh
ansible-playbook -i inventory/private/hosts.yml components/git-host/forgejo/deploy/forgejo-policy.yml
```

The playbook creates three repository-scoped teams, disables direct pushes, limits
merges to the named merger accounts and allows fast-forward merges. A new push
invalidates old approvals. If main changes, update the PR before it can merge. The
playbook reads back the settings and refuses ignored fields. A second run makes no
changes. Audits use the server's reported page limit, capped at 100. The recipe reads
all pages for paginated lists and checks their native total and unique IDs. Repository
teams and branch rules use the pinned API's complete unpaged responses. Missing counts,
duplicate IDs or more than 10,000 records stop admission. Pause concurrent grant edits
during the audit; a changed page can make it fail. The recipe refuses extra branch rules
unless `guard_canonical_refs: true` explicitly admits the qualified `**` catch-all. That
option restricts other branches and all tags to trusted operators. The more specific
main rule still denies direct pushes and permits protected merges. Without this option,
keep every writer credential outside workers: a writer can otherwise create another ref
whose workflow reads repository secrets. Unexpected branch or tag rule combinations
still stop admission. For a new policy, it first blocks pushes and merges while setting
up the teams. If setup fails, the pending admission check keeps the repository closed.

Approval uses Forgejo's native review API with `commit_id`. Request a native merge with
`head_commit_id`, or use `merge_when_checks_succeed` to queue automatic merge. Read back
the resulting main commit and its tree. A queued merge follows the current PR: a new
push must earn fresh reviews and checks before it can merge.

## Keep credentials outside candidate execution

Forgejo doesn't prove that a reviewer ran tests. Protect the verifier credential in a
trusted job or host. Export the exact candidate revision into a separate execution
environment. Give that environment no service tokens, owner files, Docker socket or
signing keys. The trusted parent publishes the test result and native approval.

The independent reviewer uses a different credential. Record its real agent identity,
reviewed commit, tree and executed evidence in the review. Static review doesn't replace
executed verification. These custody and execution rules need their own tests when
admitting a production runner; repository settings can't establish them.

## Repeat the qualification

Use a disposable Ubuntu 24.04 or Debian 12 Docker host with the locked tools. Set
`FORGEJO_RUNNER_BINARY` to the published Runner with the version and checksum in
`config/catalog/forgejo-runner.yml`. CI downloads and checks that binary before running:

```sh
mkdir -p artifacts
RUN_NATIVE_STACK_INTEGRATION=1 \
  RUN_NATIVE_RUNNER_INTEGRATION=1 \
  FORGEJO_RUNNER_BINARY="${FORGEJO_RUNNER_BINARY:?Set the verified Runner path}" \
  FORGEJO_QUALIFICATION_REPORT="$PWD/artifacts/forgejo-policy.json" \
  python -m pytest tests/forgejo -v --junitxml=artifacts/forgejo-policy.xml
```

The test uses synthetic accounts and repositories. It applies the real recipe, runs
exported code without credentials, exercises real Git refusals and native automatic
merge, and restarts its disposable Forgejo container. The JSON report contains native
responses and reviewed and delivered revisions. Bootstrap accounts use synthetic tokens.
Before delivery, the fixture replaces the four role tokens with native
repository-limited `write:repository` tokens and revokes the bootstrap tokens. Account
access to another private repository returns 200. The limited token still reads its
metadata with all permission flags false. It gets 403 for source reads and branch
writes, and Git refuses its ref request. Keep each account's grants narrow as well as
limiting its token. These tests qualify the pinned server's token behavior, not
production custody or a live agent connection.

The test's bridge network binds Forgejo to loopback. Candidate execution has no network.
The trusted test driver can administer its fixture and Docker; candidate code has
neither access. The test removes its container and data volume on exit.

## Who lands a pull request

By default, the owner lands changes. When an independent reviewer approves the current
commit and `campo/check` passes, the delivery tracker gets the `campo:ready-to-export`
label. The tracker comment gives the owner a command like this one:

```sh
./campo sandbox repo export work --ref my-app=feature \
  --expect my-app=0123456789abcdef0123456789abcdef01234567 --out ../campo-handoff
```

The command checks that the branch still points to the reviewed commit. A new commit
clears the label and replaces the old instructions once the new commit passes review and
checks. The comment lists any changed paths that need the owner. An open code-owner
review request for those paths doesn't hold up the export. Other open review requests
and requests for changes still count.

With `autonomous_merge: true`, the tracker tells you that the merge timer takes over.
Changes to paths that need the owner still get the export label and command once ready.
Neither mode creates a `Land PR` task. The first delivery pass after the upgrade closes
old tasks of that kind and points to the tracker.

## Autonomous merge (`delivery.autonomous_merge`)

To let the timer land changes, set `autonomous_merge: true` in the `delivery:` block and
name a `lead`:

```yaml
delivery:
  lead: <agent id>
  autonomous_merge: true
  main_check_timeout: 30 # minutes without a check on main before merging pauses
```

Applying it creates (or reuses) one non-admin Forgejo account, `campo-merge`, with write
access to the admitted repository. Its token has `write:repository`, `read:issue` (for
review timelines), and `read:user` and nothing else: pause and revert tasks go through
Paperclip, so it needs no `write:issue`. Apply adds the account to the merge allowlist
of `main` and never to an approvals allowlist, so its own reviews can't count. Branch
protection also sets `block_on_official_review_requests`.

A timer runs `control_plane.delivery.merge` every two minutes. It merges at most one
pull request per pass, when every condition holds on the exact current head:

- the base is `main`, the PR isn't a draft, it's mergeable, it comes from the same
  repository, and `campo-merge` didn't author it;
- it isn't a `campo-sync/` PR: `campo sandbox repo sync` lands those itself with a
  fast-forward;
- an APPROVED review of that head exists from an account that's neither the author,
  `campo-merge`, nor the author's own Paperclip agent (`pc-<uuid>` logins map to agents;
  two logins of one agent count once);
- `campo/check` is `success` on that head, no live review asks for changes, and no
  official review request is open;
- no changed file matches an owner-gated path. The merger reads the files API in full
  and checks both the old and new paths of a rename.

The merge call carries `head_commit_id`, so Forgejo refuses it when the head moved after
the check.

Owner-gated paths are `.forgejo/**`, `config/catalog/**`, `qualification/quality/**`,
`mise.toml`, `pyproject.toml` and `deploy/**`. `.forgejo/CODEOWNERS` lists them, and
covers itself. The tests fail if the file and `merge.OWNER_GATED` disagree.

On a project repository (a repository that isn't Campo), the list is
`delivery.owner_gated` instead, and `.forgejo/**` is always in it. The starter
`examples/project/.forgejo/CODEOWNERS` matches that list, and the check workflow lives
there too, so a project repository uses `campo-check project` rather than
`campo-check run`. See [Work on your own project](sandbox.md#work-on-your-own-project).

The check workflow also runs on every push to `main`, so every merge triggers a
`campo/check` on the new head. If that check fails, errors, or is still missing after
`main_check_timeout`, the next pass opens a Paperclip issue with idempotency key
`main-red@<sha>`, titled `` `main is red at <sha>: fix or revert` `` and assigned to the
lead. The timer closes the issue when `main` turns green again.

While the issue is open, the timer blocks all merges except a fix or revert for the
failed check. Update the branch to include the failing `main` commit. An active,
independent reviewer must confirm the fix and approve the exact pull request head. Use
`campo:fix-main@<sha>` as the entire approval message. Replace `<sha>` with the full
failing `main` commit ID from the issue, not the pull request commit ID. A title, label,
author comment or ordinary approval can't lift the pause.

All normal checks still apply. The timer checks that Forgejo lists the failing commit as
the common ancestor. It reads `main` again before it asks Forgejo to merge. Forgejo pins
the pull request head but not `main`, so `main` can still change after that last read. A
missing check or a pending rerun during the pause blocks even a marked fix.

If `campo/check` is missing, check the Actions run for that commit. If the offline job
failed before the publish job ran, ask an operator with Actions access to inspect the
logs and rerun the Campo check workflow on `main`. A green pull request alone doesn't
lift the pause.

Kill switch: set `autonomous_merge: false` (or remove the key) and apply. The next apply
removes `campo-merge` from the merge allowlist, revokes its token, deletes its token
file, stops and removes the timer, and disables the account. The account stays,
login-prohibited, so the audit trail keeps its name. Creating the account is the one
step that's never undone.

Public GitHub stays human-gated; none of this touches it.

## Limits and remaining admission work

The native path relies on Forgejo and the trusted verifier. It doesn't provide a
portable signed receipt or offline verification. A commit identifies its Git tree;
Forgejo doesn't check a separate receipt's tree field or review prose.

Forgejo 15.0.12 returns HTTP 500 for a divergent fast-forward in the stale-base test.
The native Git error says `Not possible to fast-forward`; main stays unchanged. This is
a known failure in error reporting. The test records the server error and compares refs;
it doesn't treat an unexplained server error as a policy refusal.

An instance administrator and the host's root account remain trusted. Branch policy
doesn't stop them changing policy or writing storage directly. Production admission must
prove workers can't reach those credentials or storage. Protect changes to CI, role
grants and policy through a separate owner-controlled path. This fixture doesn't qualify
conditional owner review through CODEOWNERS.

The recipe uses Ansible's built-in HTTP module and Forgejo's native API. It adds no
server or merge coordinator. A runner, its credential custody and the existing private
agent review connection still need repository-specific admission before a live cutover.
Keep the existing delivery gate until that admission is complete.
