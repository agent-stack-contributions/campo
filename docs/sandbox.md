# Work in a persistent Campo sandbox

Install Git, Python 3.11 or newer, [Lima](https://lima-vm.io/docs/installation/) 2.3 or
newer and QEMU on a Linux x86-64 machine with hardware virtualization. Keep at least 28
GiB free. The Ubuntu guest has 3 CPUs, 8 GiB of memory and a 64 GiB disk that grows as
needed. The first run needs internet access to download the guest, upstream packages and
images. Run the commands from a Campo Git checkout with `ruamel.yaml` installed in the
host Python environment. You can install it from `requirements.lock`.

## Start and give the agent a brief

Campo builds its pinned Paperclip image from the
[shared runtime recipe](../recipes/runtime-images/README.md). The image includes the
Hermes Gateway workspace handoff and managed profile updates. The first install builds
it locally. A prepared disk or upgrade bundle includes it.

Start an OpenAI-compatible model server on the sandbox host. Bind it to loopback and
serve a model that supports tool calls. For Ollama, port 11434 is the default. Download
your chosen model before you start. Set its exact name and port in the YAML.

```sh
cp examples/sandbox/local-model.yml ../work.yml
./campo sandbox review work ../work.yml
./campo sandbox apply work ../work.yml
./campo sandbox credentials work
```

The model server receives the prompts, file excerpts and task data you send to the
agent. Use a local endpoint you trust. Campo connects to its `/v1` API without a
provider credential.
[Lima maps host loopback](https://lima-vm.io/docs/config/network/user/#host-ip-19216852)
to `192.168.5.2` inside the VM. Campo checks the model from Hermes on each `up`. The
guest firewall admits that host port from the Hermes container. The first repository
import closes general outbound access and keeps that route available. Omit `model` to
create a sandbox without an agent. Use a separate sandbox if you want to add or remove
the agent. You can change the endpoint, model, port or credential in place.

Open the printed sign-in URLs with the credentials shown by the second command. Zulip
uses a guest-generated certificate for `chat.campo.localhost`. Trust it for that local
site when your browser prompts.

Paperclip starts with the **Campo Sandbox** company and an empty task list. With a model
configured it also creates a **Sandbox** project and **Campo Agent**. Create a task in
that project, add a brief to the description, assign **Campo Agent** and set the status
to `Todo`. Include the outcome you want, the relevant source text and any constraints
the agent should keep. Open the task comments for the report. The starter agent can
report in Paperclip and chat in Zulip. Give it source excerpts in the task. Importing a
repository doesn't give the agent a checkout or Git access. To talk to it in Zulip, send
**Campo Agent** a direct message from the owner account.

The starter agent gets one hour per Paperclip run from the
[shared timeout default](configuration.md#native-organization-reconciliation). To change
it, set **Timeout seconds** in the agent's Hermes Gateway settings.

## Pause, resume or remove the sandbox

```sh
./campo sandbox status work
./campo sandbox stop work
./campo sandbox up work
./campo sandbox destroy work
```

`stop` keeps the disk. `up` resumes the VM using its last applied revision and model
settings and checks the local web addresses again. It uses the key stored in the VM.
Keep the model server running if you want the agent to work. Export work you want to
keep before `destroy`, which deletes the disk, repositories and credentials after
confirmation. Add `--yes` to delete without a prompt. Lima may keep the downloaded
Ubuntu image in its cache.

## Change settings or adopt an older sandbox

Edit your YAML, review the diff, then apply it. CPU and memory changes restart the VM;
choose the disk size and optional `vm.base` when you create the VM. Changing the model
settings reloads Hermes and leaves the other services running. For an authenticated
endpoint, reapplying with the same path checks for a rotated key. The review diff never
reads keys.

```sh
./campo sandbox review work ../work.yml
./campo sandbox apply work ../work.yml
```

For a sandbox created by the prior CLI, export the saved settings as YAML and apply them
to the same name. This keeps the existing VM and service ports without changing the
release or needing the original key file. Take a native backup and upgrade to a
YAML-capable release before changing its model.

```sh
./campo sandbox review work > ../work.yml
./campo sandbox apply work ../work.yml
```

## Use a Codex-compatible model gateway

Campo uses Chat Completions by default. Choose Responses if your model gateway requires
that protocol. The gateway must listen on the Lima host's loopback address, list the
selected model at `/v1/models` and serve `/v1/responses`.

For a ChatGPT subscription, sign in on the trusted gateway host using a supported
integration such as
[LiteLLM's ChatGPT provider](https://docs.litellm.ai/docs/providers/chatgpt). Give Campo
a temporary gateway key with access to the selected model. Keep the ChatGPT login and
any gateway admin key on the trusted host.

```sh
cp examples/sandbox/responses.yml ../codex.yml
# Edit the model ID, port and api_key_file to match your gateway.
./campo sandbox review codex ../codex.yml
./campo sandbox apply codex ../codex.yml
```

Use the model name your gateway lists. Keep the key in a private file (`chmod 600`),
never in YAML or Git. Paths are relative to the YAML's directory unless absolute.
Billing and model access depend on the gateway. Campo saves a private copy of the key
inside the guest so `sandbox up codex` can resume without the host file.

## Start from a prepared disk

If you have a prepared Campo disk and its matching `.sha256` file, put them in the same
directory and use a new sandbox name.

Set `vm.base: /path/to/campo-base.qcow2` in the YAML, then review and apply it to the
new name.

The prepared disk contains the Linux tools, pinned source and container images. Campo
checks that the cached inputs match the checkout. Each new sandbox still creates its own
service databases and credentials. Set `model` in the same YAML to use your model with a
prepared disk. Reuse the same base for other sandboxes.

### Build a prepared disk

Use an internet-connected Linux x86-64 host with the tools listed above and `qemu-img`.
Leave space for the builder and the exported disk. Rebuild the disk when the pinned
inputs change.

From the Campo Git checkout, run the following in Bash. The builder uses a separate Lima
directory and receives the tracked files from the selected revision.

```sh
(
  set -euo pipefail
  build=$(mktemp -d)
  export LIMA_HOME="$build/lima"
  guest=/home/campo.guest/.local/share/campo/source
  python3 -c 'from sandbox.cli import lima_config; print(lima_config({}), end="")' \
    > "$build/base.yaml"
  limactl start --tty=false --arch=x86_64 --name=campo-base "$build/base.yaml"
  # Reopen SSH with the Docker group that the first boot granted.
  limactl stop campo-base
  limactl start --tty=false campo-base
  limactl shell --workdir=/tmp campo-base mkdir -p "$guest"
  git archive HEAD | limactl shell --workdir=/tmp campo-base tar -xf - -C "$guest"
  limactl shell --workdir=/tmp campo-base env "PYTHONPATH=$guest" python3 -m sandbox.cache
  limactl shell --workdir=/tmp campo-base env "PYTHONPATH=$guest" python3 -m sandbox.cache --seal
  limactl stop campo-base
  qemu-img convert -O qcow2 -c -o compression_type=zstd \
    "$LIMA_HOME/campo-base/disk" "$build/campo-base.qcow2"
  qemu-img check "$build/campo-base.qcow2"
  (cd "$build" && sha256sum campo-base.qcow2 > campo-base.qcow2.sha256)
  limactl delete --force campo-base
  printf 'Prepared disk and checksum are in %s\n' "$build"
)
```

The cache command uses an empty guest. The seal step checks for service state and resets
the machine identity and SSH host keys. Stop the builder before exporting its disk and
boot a new sandbox from the exported copy. Move the disk and checksum together to the
directory where you keep prepared images. Use a base from a builder you trust.

## Upgrade without reopening guest internet access

Fetch the exact target commit into the host checkout and set `revision` in your YAML to
its full commit ID. Choose a release that supports `sandbox apply`. Build dependency
bundles in a separate, internet-connected disposable x86-64 Ubuntu Lima guest, never the
VM containing imported repositories. Use the prepared-disk builder commands through
`sandbox.cache` above, but archive the target commit instead of `HEAD`. Before sealing
or stopping the builder, export and copy the bundle over Lima SSH:

```sh
target=$(git rev-parse HEAD) # Must match the commit archived into this builder.
root=${XDG_STATE_HOME:-$HOME/.local/state}/campo
install -d -m 700 "$root/bundles"
limactl shell --workdir=/tmp campo-base env "PYTHONPATH=$guest" \
  python3 -m sandbox.bundle /tmp/campo-inputs.tar
(umask 077; limactl shell --workdir=/tmp campo-base cat /tmp/campo-inputs.tar \
  > "$root/bundles/$target.tar")
```

Keep the builder's `LIMA_HOME` and `guest` settings from the earlier commands. Skip
sealing if you're building a bundle. Stop and remove the builder when finished. Use a
trusted builder because bundles carry executable dependencies. Keep free space for the
archive, extracted inputs, and previous release. The disconnected guest checks the
target's input pins, wheels, sources and loaded image IDs before deployment.

Before upgrading, follow the shared [backup and recovery procedure](operations.md):
quiesce writes, back up native data, credentials and profile state, and verify a restore
in isolation. Resume the guest but keep it idle for the upgrade. Put the real backup ID
and attestations in a private JSON file with mode `0600`:
`{"id":"your-backup-id","verified":true,"restore_tested":true}`. The flags attest to
work you performed. Follow the backup and restore procedure before setting them.

```sh
./campo sandbox review work ../work.yml
./campo sandbox apply work ../work.yml --backup-receipt ../backup.json
./campo sandbox status work
```

Missing or inadmissible inputs fail before migrations. Correct the bundle and retry; the
previous configuration is still applied. An interrupted deployment leaves a journal and
the previous applied revision. Stop affected services and restore the matching native
data first; never downgrade a migrated database in place. Write a private mode `0600`
receipt `{"id":"your-backup-id","native_restore_complete":true}` after that restore.
Then run `./campo sandbox recover work --restore-receipt ../restore.json`. This
reconciles and verifies the previous release. If a change to the model settings fails,
retry the reviewed YAML or export and apply the last applied settings to revert it.

### Rehearse in a disposable sandbox

Use a fresh name such as `rehearsal` in all the commands above. Install with
`examples/sandbox/local-model.yml`, make a Paperclip task, import a local fixture and
push a fixture branch to sandbox Forgejo. Create a Hermes session and record a harmless
memory marker. Record the task ID, branch tip, and profile, session and memory before
the next steps.

1. Switch to the authenticated Responses YAML with an endpoint-scoped synthetic key and
   a reachable Responses gateway. Keep the same `revision`. Apply, make an actual
   model-backed turn, and verify the profile and the unrelated service identities.
2. Change `revision` to a different pinned commit with sandbox apply support. Build its
   bundle, take and attest a tested backup, then apply and compare the recorded task,
   branch, profile, session and memory. Stop and resume without the host key file.
3. Before doing the successful upgrade, try that target with no bundle and confirm
   `status` still shows the original revision. Correct the bundle and retry. For the
   migration failure path, fault-inject a failed verification on a separate disposable
   copy, restore real native data and verify with `recover` and `status`.

Each VM has its own Docker daemon and data. Lima forwards web ports to host loopback.
Campo creates the sandbox's credentials inside the VM and stages tracked Git source
without mounting the checkout or importing site settings. Paperclip connects to the
Hermes gateway over HTTPS on an internal Docker network. The VM blocks outbound traffic
to private networks while allowing downloads during setup. The model route is opt-in.

For other deployment layouts, Hindsight or observability, see the
[installation and configuration guide](configuration.md).

## Move repositories into and out of Forgejo

With the sandbox running, import the checked-out commit from a local Git repository. Use
`--ref` to select another commit or branch. Repeat the import with a different name for
each repository you want to work on.

```sh
./campo sandbox repo add work example ../example --ref HEAD
```

The import creates a private sandbox Forgejo repository with Actions disabled. It
protects `main` with a pull request and an approval. Use the sandbox Forgejo account to
add collaborators. Push work on separate branches and give each reviewer their own
sandbox account. If an import stops partway through, repeat the same command. Use a new
name for a different starting commit.

The first import closes general outbound access on the guest's external interfaces
before sending repository data. The local web addresses and the selected model port
still work. Prepare any dependencies you need before importing.

The import supports Git repositories with SHA-1 object IDs and complete history. A
bundle includes all history reachable from the selected commit. Review that history
before importing private code. The import leaves uncommitted files, other refs and host
Git credentials on the host. It doesn't fetch Git LFS objects or submodule contents.

Allow 28 GiB for the guest and service images. Leave extra disk space for repository
history, Git bundles and temporary copies on the host and guest. Campo sets no fixed
repository size cap. Each Git command can run for up to 15 minutes. A transfer inside
the guest can run for up to 45 minutes.

### Collect the tested commit

Copy the full commit ID you tested from Forgejo. Select the branch that contains it.
Export stops if the branch now points to another commit.

```sh
./campo sandbox repo export work --ref example=feature \
  --expect "example=$TESTED_COMMIT" --out ../campo-handoff
./campo sandbox repo collect ../campo-handoff --into ../campo-review
git --git-dir=../campo-review/example.git diff main candidate
```

Pass one `--ref` and one `--expect` per repository. The handoff records each branch,
starting commit, selected commit and tree. Uncommitted work stays in the sandbox.
Collection checks the bundles and creates fresh bare Git repositories with `main` at the
starting commit and `candidate` at the selected commit. When you're ready to use a
change, fetch the local `candidate` branch into your normal checkout and follow its PR
process.

To use your own Git identity for a pull request, collect with `--author-from` and point
it at a trusted local checkout where you've set your Git name and email.

```sh
./campo sandbox repo collect ../campo-handoff --into ../campo-review \
  --author-from /path/to/your/checkout
git fetch ../campo-review/example.git submission
```

The `submission` branch has new commit IDs and the same file contents as `candidate`.
The original `candidate` keeps the sandbox authors and any commit signatures. Review
`submission` before opening a pull request through your usual Git hosting account.
