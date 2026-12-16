# Admit native Forgejo delivery in production

This guide replaces a custom merge service with native Forgejo reviews, required checks
and automatic merge. Keep the tests, isolated execution and independent agent review.
Remove the extra signing and receipt transport after the native path passes for that
repository. This recipe doesn't switch a live repository for you.

## Run Forgejo with PostgreSQL

Set `postgres: true` on a Forgejo component to render the PostgreSQL Compose layout.
Supply the existing project name, private address, loopback port, digest-pinned images
and database password file as private inputs. The Compose file keeps the database on an
internal network and mounts its password as a file. A fresh install can keep the default
layout if it doesn't need PostgreSQL.

Use this option for a fresh PostgreSQL install or to adopt an existing deployment that
already uses the `forge-data`, `forge-config` and `forge-db` volumes. The default SQLite
layout uses `data` and `config`. Converting that layout to PostgreSQL requires a
separate data migration.

For adoption, render the recipe on the control machine. Use the existing host's `.env`
and Compose project name to compare both effective configurations with
`docker compose config`. Check that the images, ports, volumes, networks and service
definitions match before selecting the new file. Keep the original file and a verified
database and volume backup. On a NAS outside the supported Ansible host list, the
operator applies the matching file with that host's native Compose command. Keep the
existing project name and volumes.

## What the executed fixture proves

The fixture uses Forgejo 15.0.12 and the stock Runner 13.2.0. Both have version locks.
It starts a private disposable server and two native Runner processes. A default-branch
`pull_request_target` workflow exports the exact Git revision. Two fresh offline jobs
execute it. The trusted execution job approves after both jobs pass.

The test first runs a broken artifact and checks its actual regression error. It then
runs the corrected artifact. Native automatic merge waits for the independent approval
on the new head. A separate trusted delivery job requests that native merge; no operator
queues it in this test. The final main commit matches that head. Independent review in
this fixture is synthetic. It doesn't qualify a live model's verdict or its connection.

The candidate runs as user 65534 with no network, tokens, Docker socket or capabilities.
The trusted parent can change user and group; the child can't. Execution probes confirm
that the child can't read the parent's secret or Runner control directory. No job mounts
host files. The Runner daemon can control its fixture's Docker host and stays trusted.
Don't run this fixture on a worker-owned Docker host.

Separate tests exercise token scope, direct Git push refusals, stale approvals, missing
checks, protected file paths, restart persistence and recovery from failed admission.
Native pagination reads complete team lists even with a 20-record server page limit.
These results don't close unrelated whole-organization release tests.

## Capture the current policy first

Use an operator account outside workers. The policy recipe reads its native `/user`
identity, so its token also needs `read:user`. This operator credential is never a
delivery-role credential. Role credentials should fail this operation; don't promote
them to administrators to get the snapshot. Supply the inventory from
[the policy recipe](forgejo-delivery.md), then capture into a new private directory:

```sh
ansible-playbook -i inventory/private/hosts.yml \
  components/git-host/forgejo/deploy/forgejo-snapshot.yml \
  -e stack_forgejo_snapshot_directory=/private/migration/before
```

The playbook sends GET requests. It records branch rules, repository settings,
collaborators, granting teams, complete team membership and effective permissions for
every granting account. It records the current branch revision too. It writes private
files on the control machine. These records contain account details; keep them out of
public Git. A failed read is a gap, not an empty permission list. Keep the old service
policy, credential identities and an export of current PRs with this snapshot.

## Prepare one repository

1. Map each old check to a native job that runs the same assertion. Preserve extra
   security, architecture, release and device checks. A job name alone isn't evidence.
2. Keep the default-branch workflow trusted. Protect `.forgejo/**` and other trust files
   with `protected_paths`. Native protected paths hold merges by every service identity.
   An owner must handle these rare changes through their own administrative authority.
3. Admit separate author, execution-verifier, reviewer and merger accounts. A reader
   account isn't an execution verifier. Don't expand an existing reader token's rights.
4. Grant source read and pull-request write to the execution verifier and reviewers. The
   merger needs source write on this server. Required reviews prevent it replacing
   either verdict with a fabricated status. Remove broader old grants before admission.
   The policy audits every direct and team grant, including effective permissions for
   accounts outside the declared roles. It refuses undeclared writers and
   administrators. `trusted_operators` explicitly names any separate administrators; it
   defaults to the authenticated operator. An existing administrator can change
   protection itself: refusal isn't a claim that quarantine contains an already
   privileged administrator. Remove that grant through the operator before retrying
   admission.
5. Issue native repository-limited tokens in the trusted account context. The fixture
   qualifies `write:repository` plus an explicit repository list for all four roles.
   Account permissions still restrict the token. A limited token can't read `/user`.
   Check client compatibility before rotating a live author credential. Give the author
   its target and proposal fork; give each other role its target. Rotate old broader
   tokens. The pinned server still returns unrelated repository metadata if the account
   has a separate grant. It denies source access and mutations. Keep account grants
   narrow too; don't rely on the token list to hide metadata.
6. Register stock Runners at repository scope. Native multi-connection settings let a
   trusted Runner serve repositories with separate labels. Use distinct offline and
   network lanes. Admit their exact images, networks and credentials before use.
7. Keep the existing private model-review route. Pass the exact commit, Git tree, diff
   and executed output to the actual reviewer. Publish its unedited verdict and native
   session reference in its own native review. State what ran and what the model read.
8. Keep review and approval credentials outside candidate execution. Native Actions
   supplies job tokens even in offline jobs; a clean environment alone isn't isolation.
   The fixture also changes identity and blocks access to Runner control files.

Never grant an author write access or permanent Actions trust to resolve a test failure
without evidence that the job needs it. The fixture's native workflow runs without that
extra grant. A transient `blocked` run isn't an approval hold unless `need_approval` is
true. Keep scheduling and authentication failures as failures.

## Switch and qualify

Use a maintenance window with no active delivery work. Record main, open PRs, service
processes, policy and credential hashes. Back up the native database and repository
storage through the existing backup method. Don't expose those backups to workers.

Hold delivery for this repository while applying the reviewed native policy and removing
obsolete direct grants. Run the policy again and require no changes. Read back all
requirements. Stop the old merge service after this point, before the native pilot, to
ensure it can't race the new path. Keep its files for recovery; don't delete them.

Run these tests using the actual repository's jobs and credentials:

- A broken exported artifact fails its required check; main stays unchanged.
- Missing checks, a missing review and a stale review each prevent native merge.
- A wrong `head_commit_id` fails. A divergent branch can't fast-forward.
- Direct Git pushes fail, including `--no-verify` pushes by the merger.
- Service identities can't force a protected trust-file merge or change protection.
- An actual independent reviewer assesses the exact commit and tree with executed
  evidence. A failed or unavailable review leaves delivery blocked.
- A corrected pilot earns all checks and reviews. Native automatic merge delivers the
  same commit and tree; both host fetches and deployment readback confirm that revision.
- Worker probes deny service credentials, signing keys and storage access. Probe the
  actual worker context on each host; inventory counts don't establish denial.

Run a second native delivery before declaring the old path unused. Leave unclassified
repositories without write or merge authority. Deployment remains a separate operation;
a merge doesn't grant permission to restart an application or apply home configuration.

## Retire the old authority

Revoke the old merger, status-publisher, signing and receipt-transport credentials at
the issuer. Prove the revoked tokens fail; deleting a file alone doesn't revoke a token.
Check every consumer before deleting an identity shared with another repository.

Disable this repository's old coordinator and receipt collection jobs. Remove its
secrets and registration from obsolete transports. Keep the tests, native Runner,
private model connection, deployment path and recovery storage with write access
blocked. Remove a shared signer or receiver when no remaining repository depends on it.
Other Git services can have separate App identities; these aren't part of this
retirement.

Keep an encrypted recovery copy and the audit trail. After revocation, rollback needs
new credentials: never restore a revoked secret from backup. On any failed pilot, hold
merges and restore the prior policy through the operator. Don't bypass checks or rewind
a delivered main. Record the failure and repair the cause before trying another run.

## Limits

The server and host administrators remain trusted. Branch rules don't prevent root from
writing repository storage. Keep host and operator credentials outside workers. Native
reviews bind commits; they don't check a separate receipt or prove review prose is true.
The trusted execution and private review lanes supply that evidence.

Forgejo 15.0.12 can return HTTP 500 for a divergent fast-forward. The fixture retains
the native Git error and unchanged ref. Don't classify an unexplained HTTP 500 as a
passed denial. A merger with source read access also fails at the push hook, despite a
merge allowlist. Neither result is a reason to grant workers more rights.
