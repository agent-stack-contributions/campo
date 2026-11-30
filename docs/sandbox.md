# Work in a disposable Campo sandbox

Install Git, Python 3.11 or newer, [Lima](https://lima-vm.io/docs/installation/) 2.3 or
newer and QEMU on a Linux x86-64 machine with hardware virtualization. Keep at least 28
GiB free. The Ubuntu guest has 3 CPUs, 8 GiB of memory and a 64 GiB disk that grows as
needed. The first run needs internet access to download the guest, upstream packages and
images. Run the commands from a Campo Git checkout.

## Start and give the agent a brief

Start an OpenAI-compatible model server on the sandbox host. Bind it to loopback and
serve a model that supports tool calls. For Ollama, port 11434 is the default. Download
your chosen model before you start. Pass its exact name and port.

```sh
./campo sandbox up work --model qwen3:8b --model-port 11434
./campo sandbox credentials work
```

The model server receives the prompts, file excerpts and task data you send to the
agent. Use a local endpoint you trust. Campo connects to its `/v1` API without a
provider credential.
[Lima maps host loopback](https://lima-vm.io/docs/config/network/user/#host-ip-19216852)
to `192.168.5.2` inside the VM. Campo checks the model from Hermes on each `up`. The
guest firewall admits that host port from the Hermes container. The first repository
import closes general outbound access and keeps that one route available. Without either
model flag, Campo starts Paperclip, Zulip and Forgejo with no agent or model connection.
Use a new sandbox name to choose a model or change the port.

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

## Pause, resume or remove the sandbox

```sh
./campo sandbox status work
./campo sandbox stop work
./campo sandbox up work
./campo sandbox destroy work
```

`stop` keeps the disk. `up` resumes the VM using its original Campo revision and model
selection and checks the local web addresses again. Keep the model server running if you
want the agent to work. Use a new name to try another Campo revision. Export work you
want to keep before `destroy`, which deletes the disk, repositories and credentials
after confirmation. Add `--yes` to delete without a prompt. Lima may keep the downloaded
Ubuntu image in its cache.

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
./campo sandbox up codex \
  --model gpt-6.2-sol --model-port 4000 --model-transport responses \
  --model-api-key-file /path/to/sandbox-model.key
```

Use the model name your gateway lists. Campo keeps the same Hermes runtime and tools.
Billing and model access depend on the gateway you configure. After Campo saves the key
in the guest, `sandbox up codex` reuses that copy. Use a new sandbox name to switch
models or change its endpoint key.

## Start from a prepared disk

If you have a prepared Campo disk and its matching `.sha256` file, put them in the same
directory and use a new sandbox name.

```sh
./campo sandbox up work --base /path/to/campo-base.qcow2
```

The prepared disk contains the Linux tools, pinned source and container images. Campo
checks that the cached inputs match the checkout. Each new sandbox still creates its own
service databases and credentials. Pass `--model` and `--model-port` to use your model
with a prepared disk. Reuse the same base for other sandboxes.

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
