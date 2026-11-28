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
first run. Use a new name to try another Campo revision. `destroy` deletes that sandbox
and its disk. Omit `--yes` for a confirmation prompt. Lima may keep the downloaded
Ubuntu image in its cache.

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

Each VM has its own Docker daemon and data. Lima forwards web ports to host loopback.
Campo creates the sandbox's credentials inside the VM and stages tracked Git source
without mounting the checkout or importing site settings. Paperclip, Hermes and the demo
model use HTTP inside an internal Docker network. The VM blocks outbound traffic to
private networks while allowing downloads.

This quickstart covers the four core services on Linux x86-64. For ARM hosts, real-model
configuration, Hindsight or observability, see the
[installation and configuration guide](configuration.md).
