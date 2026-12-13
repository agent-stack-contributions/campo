# Shared packages for Campo sandboxes

Campo sandboxes can install Python and Node packages from one repository on the trusted
host. The packages stay in a shared cache. Each agent has its own files and package
manager. Use this service for public packages.

## Deploy once on the sandbox host

This recipe uses Nexus Repository Community Edition, PostgreSQL, and Nginx. Run it on a
trusted Linux host with Docker Compose and Campo's Ansible tools. Copy
[site.example.yml](site.example.yml) outside the checkout. Use a dedicated directory and
two free loopback ports.

Set the two password files to private random values. Use letters and numbers in the
database password. Set the TLS certificate and key paths. The certificate needs an IP
SAN for `192.168.5.2`, the address Lima uses for the host. Keep the key in the operator
environment and give sandboxes the public CA certificate. Set
`package_tls_ca_certificate` to that same CA file so the recipe verifies the chain
before publishing the listener. Omitting this setting skips the chain check. A private
signing CA needs `CA:TRUE` in basic constraints and `keyCertSign` in key usage.

```sh
ansible-playbook -i 'package_repository,' -c local \
  components/packages/repository/deploy.yml -e @/private/packages/site.yml
```

On the first run, deploy stops until an operator accepts the
[Community Edition license](https://www.sonatype.com/dnt/usage/community-edition-eula).
Open the Nexus administration UI at `http://127.0.0.1:18791` (or your configured
`package_admin_port`), sign in as `admin` with the password from the site file's
`package_admin_password_file`, and accept the license. Use an SSH local port forward
when administering a remote host. Run the same playbook again to publish the package
endpoint.

The administration API stays on its own loopback port. Nexus grants the anonymous
identity read access to two public proxy repositories. The TLS port only serves those
two paths and only admits GET and HEAD.
[Lima's default network](https://lima-vm.io/docs/config/network/user/) maps the host's
loopback to `192.168.5.2` inside the guest. The sandbox firewall allows its workers to
reach the TLS port. Any process on the host can use the public package cache. The
operator owns the credentials, certificate renewal and backups.

## Connect a sandbox

Add the following to the sandbox YAML and run `campo sandbox apply` as usual. The same
shared service can supply any number of sandboxes on this host.

```yaml
packages:
  port: 18443
  ca_file: /private/packages/ca.pem
  minimum_age_days: 3
```

Campo configures the lead and managed workers. Use `uv`, `pip`, `npm`, or `pnpm` in
their terminal sessions. Campo keeps general guest internet traffic closed once setup is
complete. The model endpoint keeps its own route. The Nexus recipe serves npm at
`/repository/campo-npm/` and PyPI at `/repository/campo-pypi/simple/`. The optional
`npm_path` and `pypi_path` settings describe an existing registry that you manage
separately. They change the sandbox's client URLs.

## Fill the cache or work offline

With `package_upstream: read-through`, Nexus fetches missing files from npm or PyPI.
Upstreams can learn which package names were requested. Run a locked install on a
trusted machine to fill the cache for the intended platform. Then set
`package_upstream: cache-only` and rerun the playbook. Nexus keeps serving cached files
and stops contacting upstream for those repositories. A missing file in this mode needs
a later import or a return to read-through. This setting applies to all sandboxes using
the same endpoint.

Package client settings delay new releases and disable npm and pnpm install scripts by
default. With pip 26.2.2, Campo sets `PIP_UPLOADED_PRIOR_TO=P3D` for the three-day
delay. Use a package index that provides upload timestamps and a client that supports
the setting. Use an approved feed with server-side rules for mandatory restrictions. A
direct Git dependency or an installer that fetches a browser from a separate website
needs its own trusted source. Keep site URLs and credentials out of Git.

For new npm locks, Campo omits registry URLs from registry entries. The lock still holds
versions and integrity hashes. For a portable Python install, use a hashed requirements
file from your project's lock or produce one with `uv pip compile --generate-hashes`. A
`uv.lock` that selects the private mirror can contain its URL. Keep that URL out of
public changes. Validate exported locks against the intended registry.

Use the Python and Node clients available in your worker image. For example, use
`python -m venv .venv` and `.venv/bin/python -m pip` when the image keeps pip out of its
runtime environment.

Back up the two service volumes and the private inputs if you need to restore the cache
as well as the repository settings. Track storage and request volume against the limits
of Community Edition.

## Find a package or ask for a missing one

Agents should use a proven library before they write their own code, so they need a
quick way to see what they can install. The TLS port serves only the two client paths,
not the Nexus search API, so an agent checks one package name at a time from its
terminal:

```sh
pip index versions tenacity
npm view p-retry version license
```

A name that the repository can't supply fails with a "not found" error. In read-through
mode that means the package doesn't exist upstream or is newer than the release delay.
In cache-only mode it can also mean nobody has imported it yet. `npm view` shows the
license. For a Python package, read the license on its PyPI page, or run `pip show`
after a trial install in a throwaway virtual environment.

To ask for a missing package, the agent asks its lead in the Paperclip task. It gives
the package name and version, its license, and what it would replace. The lead brings
the request to the operator, because the cache serves every sandbox on the host. The
operator fills the cache with a locked install on a trusted machine, or switches to
read-through for a while, as described above. Prefer packages with a permissive license,
such as MIT, BSD or Apache 2.0.

## Check the package repository

Run the smoke test on a test repository set to read-through. It checks both package
routes, denies writes and administration, and warms two package files.

```sh
sh components/packages/repository/check.sh read-through 18443 /private/packages/ca.pem
```

Apply `package_upstream: cache-only` using the deployment recipe. The cache-only check
requests the same files plus two packages that must still be uncached
(`string-width-cjs` and `rfc3339-validator`).

```sh
sh components/packages/repository/check.sh cache-only 18443 /private/packages/ca.pem
```

The check only makes HTTP requests. Apply the original site configuration when you
finish.
