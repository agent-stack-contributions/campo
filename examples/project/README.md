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

- `CHECK_COMMAND` is the command to run once the dependencies are in place, for example
  `python -m compileall -q . && python -m pytest -q`.
- `LOCK` is the hash-locked dependency file, for example `requirements.lock`.

`campo-check project` reads them from this file and from nowhere else. It never looks at
the commit under test to decide what to run, so a pull request can't change its own
check. Make the lock with hashes and commit it:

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
repository. A missing lock, an empty wheel cache, or an empty command stops the check
with exit 3, so `autonomous_merge` never merges on an unproven check.

## Install the dependencies offline

The check runs on a lane with no network. The `source` job on the network lane downloads
every locked wheel into the run's cache, and `execute` installs them with
`pip install --no-index --require-hashes`. Nothing else reaches the internet, and the
lane that runs your command has no token.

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
  wheels that the network lane downloaded.
- `.forgejo/**` is always owner-gated. `delivery.owner_gated` can add to that list but
  never remove it.
- A mixed-model sandbox doesn't make a review independent. Independence is a different
  agent with a different Forgejo login, whatever model it uses.
