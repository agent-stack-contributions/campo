# Try Campo in a disposable sandbox

Install Git, Python 3.11 or newer, [Lima](https://lima-vm.io/docs/installation/) 2.3 or
newer and QEMU on a Linux x86-64 machine with hardware virtualization. Keep at least 28
GiB free. The Ubuntu guest has 3 CPUs, 8 GiB of memory and a 64 GiB disk that grows as
needed. The first run needs internet access to download the guest, upstream packages and
images. Use a Campo Git checkout.

```sh
./campo sandbox up demo
./campo sandbox credentials demo
```

Open the Paperclip, Zulip or Forgejo address printed by the first command. The second
command prints the three local sign-ins. Zulip uses a certificate created inside the
guest. The browser may ask you to trust it for this local site. Trust the certificate
for the local site when your browser prompts.

Paperclip contains the **Campo Sandbox** company and the completed **Try a Campo task**
issue. Open its comments to see the report made by **Campo Agent**. In Zulip, open the
**Campo** channel and mention **Campo Agent** with the text `Campo sandbox hello` to try
the connection yourself. The model is a local test fixture with scripted responses. The
task dispatch, report and Zulip messages all go through the actual services.

## Keep or remove the sandbox

```sh
./campo sandbox status demo
./campo sandbox stop demo
./campo sandbox up demo
./campo sandbox destroy demo --yes
```

`stop` keeps the sandbox state. `up` resumes the named VM using the revision from its
first run and checks its local web addresses again. `status` shows the initial task and
chat results as history. Use a new name to try another Campo revision. `destroy` deletes
that sandbox and its disk. Omit `--yes` for a confirmation prompt. Lima may keep the
downloaded Ubuntu image in its cache.

## Start from a prepared disk

If you have a prepared Campo disk and its matching `.sha256` file, put them in the same
directory and use a new sandbox name.

```sh
./campo sandbox up demo --base /path/to/campo-base.qcow2
```

The prepared disk contains the Linux tools, pinned source and container images. Campo
checks that the cached inputs match the checkout. Each new sandbox still creates its own
service databases and credentials and runs the sample task and chat. You can use the
same base for another sandbox after destroying the first.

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
to private networks while allowing downloads.

This quickstart covers the four core services on Linux x86-64. For ARM hosts, real-model
configuration, Hindsight or observability, see the
[installation and configuration guide](configuration.md).

## Move repositories into and out of Forgejo

Start a new sandbox from the Campo checkout that provides the handoff commands. Import a
commit or branch from a local Git checkout. Repeat the import for each repository you
want to work on.

```sh
./campo sandbox up work
./campo sandbox repo add work example ../example --ref main
```

The import creates a private sandbox Forgejo repository with Actions disabled. It
protects `main` with a pull request and an approval. Use the sandbox Forgejo account to
add collaborators. Push work on separate branches and give each reviewer their own
sandbox account. If an import stops partway through, repeat the same command. Use a new
name for a different starting commit.

The first import closes outbound network access on the guest's external interfaces
before sending repository data. The sandbox's local services still work through their
loopback ports. Use the base image or prepare dependencies before importing.

The import supports Git repositories with SHA-1 object IDs and complete history. A
bundle includes all history reachable from the selected commit. Review that history
before importing private code. The import leaves uncommitted files, other refs and host
Git credentials on the host. It doesn't fetch Git LFS objects or submodule contents.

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
