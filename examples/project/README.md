# Check your own project in a Campo sandbox

A project repository is a repository that isn't Campo itself. Campo still runs the check
gate on it, but the gate has to learn three project facts: the command to run, the
dependency lock, and which files stay with you.

Copy the files in this directory into your project's `main` before you import the
repository into the sandbox:

- `.forgejo/workflows/check.yml`—the check itself, plus `workflow_dispatch`.
- `.forgejo/CODEOWNERS`—the files that wait for you. Keep it in step with
  `delivery.owner_gated` in your sandbox file.

## The command and the lock

The workflow names both, in its `env:` block, on your default branch:

- `CHECK_COMMAND` is the command to run once the dependencies are in place.
- `LOCK` is the hash-locked dependency file. A file called `package-lock.json` is
  installed with npm, and any other lock with pip.

| Project    | `CHECK_COMMAND`                                    | `LOCK`              |
| ---------- | -------------------------------------------------- | ------------------- |
| Python     | `python -m compileall -q . && python -m pytest -q` | `requirements.lock` |
| TypeScript | `tsc --noEmit && vitest run`                       | `package-lock.json` |

`campo-check project` reads them from this file and from nowhere else. It never looks at
the commit under test to decide what to run, so a pull request can't change its own
check.

### Python lock

Make the lock with hashes and commit it:

```sh
pip-compile --generate-hashes --no-emit-index-url --no-emit-trusted-host
# or: uv pip compile --generate-hashes
```

A lock `pip-compile` or `uv` generates by default is what the check expects: one
`name==version` per dependency, with its hashes on backslash-continued lines. The check
joins those lines and accepts the pin. It refuses anything else—a direct reference,
remote address, VCS or local path, and any pip option line. `pip-compile` emits an
`--index-url` line when your pip config names an index, hence the two `--no-emit-*`
flags above.

Commit `requirements.in` and `requirements.lock` to `main` before you import the
repository.

### JavaScript or TypeScript lock

Commit the `package.json` and `package-lock.json` that npm 7 or later writes. The check
accepts packages from the npm registry with a SHA-512 hash, and workspaces: folders of
the same repository. It refuses Git, URL and file dependencies, and packages without a
hash. It doesn't read pnpm, Yarn or Bun locks; run `npm install --package-lock-only` to
make an npm lock from your `package.json`.

- **Name the tools in `CHECK_COMMAND`.** Write `tsc --noEmit && vitest run`, not
  `npm test`. Installed tools are on the command path. The pull request can change what
  `npm test` runs, because that script is in `package.json`.
- **Install scripts don't run.** Most packages work without them. If one doesn't, add
  `npm rebuild <package>` to the front of the command. The script then runs without a
  network, so it can't download anything.
- **A lock in a subfolder works.** Set `LOCK` to its path, such as
  `web/package-lock.json`. The command still starts in the top folder.
- **The check uses the Node.js version in Campo's `mise.toml`.** You can't choose
  another one for a project.

A project has one lock. The check can't install Python and npm packages in the same run.

## Tests that need a database

The check starts no database server. The lane that runs your command has no network and
can't start containers, so a test can't reach a PostgreSQL server or container.

For PostgreSQL, use [PGlite](https://pglite.dev/) in the tests. It's PostgreSQL built to
run inside the Node.js process, and it installs from your lock like any other package.
PGlite serves one connection at a time, so it can't test locking between connections or
a connection pool. Run tests that need a full server outside this check, and don't count
on `campo/check` for them.

## When the check can't run

A missing lock, an empty download cache, or an empty command stops the check with exit
3, so `autonomous_merge` never merges on an unproven check. If the first job refuses the
lock, the run stops there and posts no `campo/check` status, which also holds the merge.
The job's log names the package it refused.

## Install the dependencies offline

The check runs on a lane with no network. The `source` job on the network lane downloads
every locked package into the run's cache. The `execute` job then installs them with
`pip install --no-index --require-hashes` or `npm ci --offline --ignore-scripts`. The
lane that runs your command has no token.

The network lane reaches only Forgejo and the package proxy, so the sandbox needs a
`packages` block (see `docs/sandbox.md`). For npm, the Runner's base image must come
from a Campo release that includes npm.

## Order of operations

1. Copy `.forgejo/` and your lock into the project and push them to `main`.
2. On the host, import the repository (`campo sandbox repo add`).
3. Start the Runner (`campo sandbox runner create`). Once both lanes are online the
   Runner dispatches the check once on the head of `main`, so a freshly imported `main`
   gets a `campo/check` status with no push behind it.
4. Apply the sandbox file that lists the repository in `actions.repositories`.

## Limits

- The check command comes from the workflow on the default branch, and from nowhere
  else. Nothing from the candidate chooses what runs.
- The offline lane stays without network or tokens. Dependencies arrive as hash-checked
  packages that the network lane downloaded.
- The repository, its installed packages and the test files must fit in 1 GB together.
  The lane keeps them in memory.
- `.forgejo/**` is always owner-gated. `delivery.owner_gated` can add to that list but
  never remove it.
- A mixed-model sandbox doesn't make a review independent. Independence is a different
  agent with a different Forgejo login, whatever model it uses.
