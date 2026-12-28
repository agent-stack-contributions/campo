# Qualify the Data Science and Research Teams

Run this check on a disposable [Campo sandbox host](sandbox.md) with Lima and QEMU. It
creates and deletes a VM named `data-science-s8`, so don't use that name for other work.
Use a clean checkout of the commit under review and install the development
dependencies. The host has to fetch the sandbox images and the pinned npm package. Don't
use production keys, data, or team budgets.

The check needs four public facts that it can't read from the sandbox on its own:

1. A model route the workers can probe, such as a test gradient endpoint on host port
   `18768`. Set `models` and `default_model` in your copy of the fixture to match.
2. A Forgejo repository in the sandbox that the data scientist may push the locked
   project to. The repository has to accept a new branch on first push.
3. A Paperclip issue ID whose comments the research worker can read. The native check
   starts a separate `docker exec` outside the gateway turn. It has no worker run ID, so
   it reads the comments through the relay and checks the response format. It never
   posts a comment. The check can pass even if the relay blocks all comment writes.
   Never pass a host run ID to the worker.
4. A package proxy. Set `packages` in your copy of the fixture and leave
   `internet_access` unset, because `compute.queue` needs private networking.

Give the configuration a private directory outside the checkout. Copy
`tests/fixtures/data_science/sandbox.yml` there as `sandbox.yml`, then set `revision` to
the full commit ID under review and fill in the model, package and repository details.
Keep the other keys and the three peers as they are.

## Run the check

The harness writes its own copy of the configuration into the evidence directory and
applies that copy. It replaces the `files` key, pointing `inputs` at the fixture's
dataset and `outputs` at a fresh folder inside the evidence directory. Run from the
checkout root and replace the paths and the example values with yours. Choose an
evidence directory that doesn't exist yet, and keep it outside the Campo sandbox state
directory because a sandbox may not claim a folder inside that one.

```sh
python3 -m qualification.data_science \
  --config /private/s8/sandbox.yml \
  --route http://192.168.5.2:18768 \
  --remote http://forgejo:3000/campo-team/data-science-qualification.git \
  --issue 00000000-0000-0000-0000-000000000000 \
  --evidence /private/s8/evidence
```

The harness runs preflight, applies the fixture, runs doctor, and checks the roster. It
then works through the acceptance steps in order, with no operator input:

1. The sandbox staffs the researcher, the data scientist and the reviewer, each one
   reaches `idle`, stays in the role pool its hire named, and runs as its own user.
2. The research worker reaches a public HTTPS site, can't see the shared inputs or the
   vault, writes to staging, and reaches both the model route and Paperclip.
3. Each private worker fails to fetch a public site and to resolve a public name, reads
   the inputs and staging, fails to write staging, and reaches the model route and the
   package proxy. A route that answers at all isn't a denial, even when it answers with
   the 403 an intercepting page returns, so a call that produced no response is what
   counts.
4. The data scientist locks a project, commits `uv.lock` to the sandbox Forgejo, and
   submits the training job to the shared `cpu` queue, which runs one job at a time. The
   job records its metrics and one artifact in MLflow. The harness reads the run back
   from the tracking server, requires the server's artifact path to sit on the server
   volume rather than the worker, and fetches that artifact into the worker's own
   folder.
5. A second job waits behind a running one. It stays queued after the queue service
   restarts, and then it finishes.
6. The harness builds the version 2 run record from the server's own values, and the
   repository's own schema check rejects a record it can't read. The record names the
   commit, the lock file, the command, the queue slot, the tracking run and the output
   digest.
7. The reviewer clones the pushed project, verifies the lock file and the commit against
   the record, syncs it, replays through the queue on the same interpreter, and compares
   the two records. The replayed record carries the identity of the job that ran, so a
   clone at another commit fails the comparison, and changing one byte of the lock file
   breaks it too. The replay runs the interpreter version of the original run and the
   evidence records both.
8. Removing `network_zones`, `experiments` and `compute` renders the same firewall body
   and Compose files as the fixture with those keys left out.

Every check runs inside the worker that owns it and uses that worker's own profile. The
harness never reads a credential on the host, and the model key, the Paperclip key and
the tracking password stay inside the sandbox.

## How a queued job gets its tracking credentials

Every private worker can read the whole queue, and the queue keeps the command and the
environment of every task it holds, so a tracking password must never travel as a job
argument or as a queue environment value. The worker that submits a job writes its own
`MLFLOW_TRACKING_URI`, `MLFLOW_TRACKING_USERNAME` and `MLFLOW_TRACKING_PASSWORD` values
to `job.env` inside the result folder it already owns. The file is mode `0640` and
belongs to the `campo-jobs` group, which is the group the queue user runs as, so the
queue user reads it and nobody outside the sandbox does. The worker wraps the job so
that the file loads first:

```sh
sh -c 'set -a; . job.env; set +a; exec "$@"'
```

The values reach the job's own environment, and never the queue state, the `pueue add`
command line, or `/proc`. A private worker in the same group could still open that file
if it went looking for it, so keep private data out of job commands and logs, as
[configuration](configuration.md) says. The unit test records the argument list the
worker hands to `pueue add` and requires that no tracking value is in it, and it runs
the wrapper to require that the job does read the file.

## Keep evidence and clean up

The evidence directory holds `original-run-record.json`, `result.json`, the applied copy
of the configuration, and one output folder per worker. Keep those files and note the
Campo commit, the model route, and the Forgejo repository. If a check fails, keep the
failure and any partial evidence and don't report a pass.

Remove the VM with `./campo sandbox destroy data-science-s8` and confirm the prompt,
then delete the private configuration, the test repository, and the throwaway issue.
