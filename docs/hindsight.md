# Private memory for Hermes profiles

The stack can manage one Hindsight API and its worker under systemd. Each enrolled
Hermes profile gets its own API key, PostgreSQL schema and configured bank. Hermes keeps
its built-in memory and can save short lessons to Hindsight. The provider can recall
those lessons when the profile starts a fresh chat.

## Prepare the server

Use a supported Linux host with Python, PostgreSQL 17 and pgvector. Create an empty
database and an application login that owns it. A database administrator must enable
pgvector once with `CREATE EXTENSION vector;`. Give the application login access to this
database so Hindsight can create a schema for each tenant. Run inference through an
approved local OpenAI-compatible endpoint.

Prepare the offline artifacts under an operator-owned directory.

1. Check out the Hindsight repository at the revision in
   [the component catalog](../config/catalog/components.yml). Stage the same checkout on
   the Hindsight and Hermes hosts.
2. On a build host matching the server's OS, architecture and Python, resolve
   `hindsight-api-slim[local-ml,local-onnx]==1.1.0` into a pip lock with exact versions
   and wheel hashes. Download the wheels to the server's `wheelhouse` directory. Use a
   CPU wheel source for PyTorch on CPU servers. Set `embedding_model` and
   `reranker_model` to the prepared model snapshot directories. The service loads these
   files offline. Keep the existing embedding model during a service replacement to
   preserve recall behavior.
3. Stage the `hindsight-client==1.1.0` and `aiohttp-retry==2.9.1` wheels on the Hermes
   host. The recipe verifies both hashes and builds the memory variant offline from the
   selected Hermes image. The provider uses the external API client. It starts from
   already installed Hermes dependencies. If the base image lacks pnpm, supply
   `hindsight_tool_cache` with the archives for the pinned version in the package
   manager's `fetch-<sha256>` layout. Hermes checks and installs them during the offline
   build.
4. Copy
   [the Hindsight inventory example](../examples/host/inventory/hindsight/hosts.yml) to
   your private inventory. Fill in the database connection and keys using the
   [Vault example](../examples/host/inventory/vault.example.yml). Run
   `openssl rand -hex 32` once per tenant. Use underscores in tenant names.
5. Keep the API on loopback. Supply a checked private HTTPS ingress for role containers
   that reach it across hosts or network namespaces. The example renders a dedicated
   virtual host into an existing Nginx installation. Use the site TLS certificate and
   restrict access to the required source addresses. The API still checks the profile's
   own credential. On a dedicated fresh Nginx host, disable the distribution's default
   HTTP site before starting it.

## Build and check the connected host image

This standalone check doesn't enroll profiles. Host render and apply don't build or
select the image. Use a disposable Linux host with a local Docker builder, a non-root
operator and the Python environment from `requirements.lock`.

Preload the `hermes-managed` image by its registry and digest in
`components/build/pins.env`. Use a clean, complete checkout of `extension_source` at
`extension_revision` in `config/catalog/components.yml`. Prepare the two wheels from
step 3 above. From the Campo root, run:

```sh
python -m control_plane.host.hindsight_image /srv/hindsight/source /srv/hindsight/wheels
```

If the base lacks pnpm (the JavaScript package manager), add
`--pnpm-archive /path/to/fetch-<sha256>/<archive>` for each approved pnpm archive. Use
the original file names. Supply public package files, never a profile or credentials.
The builder exports the committed Hermes provider, checks its version and verifies file
hashes. It uses the recipe Dockerfile with pulls and build networking disabled. Missing
inputs stop the build. The last line names the local image. Keep it for the check.
Remove it with `docker image rm` when you finish testing.

For the live check, use a test tenant on Hindsight 1.1.0. Its secure web address must be
reachable and trusted from Docker. Require authentication. In the bank `gateway-test`,
save the sentence "The Campo gateway verification phrase is violet orchard compass."
Wait until the server can recall it. Put the tenant key alone in a private file (64
hexadecimal digits, mode `0600`). Run:

```sh
python -m control_plane.host.hindsight_gate https://memory.example.org gateway-test /private/gate.key
```

The check compares image layers with the pinned base and starts a fresh gateway. After
the health check passes, a second process in that container loads the provider through
Hermes. Anonymous recall must return 401 (unauthorized). The provider must return the
phrase with the configured key. The check publishes no ports and removes the container
and temporary profile on exit. The container can read its own key. Revoke the test key
and delete the test bank and key file afterward.

## Enroll a profile

Add an entry like this to the role in the existing Hermes inventory:

```yaml
profile: engineering
hindsight:
  api_url: https://memory.example.org:8891
  bank_id: engineering
  key_file: /private/operator-secrets/engineering-memory.key
```

Set `hindsight_checkout` and `hindsight_wheelhouse` on the Hermes component. The key
file contains the single key for that profile's tenant. A reviewed adoption can set
`hindsight.profile_home` to the existing role's private profile directory. The recipe
preserves its sessions and merges the memory setting into its current configuration.
Select one service at a time with the stack's usual `stack_apply_services` option during
rollout. Each container keeps its own profile directory and credentials.

The image ships the locked Hindsight client where Hermes can load it with either its
bundled dependencies or a profile's existing dependency selection. Existing plugins such
as telemetry keep the dependencies their profiles already use.

If the gateway network has no route to the Hindsight host, set `hindsight_relay` on the
Hermes component. It takes a pinned HAProxy `image`, private destination `address` and
TLS `port`, the certificate's `hostname`, a `listen_address` on the gateway network, and
an existing `uplink_network`. The relay forwards a single TLS endpoint. Profiles stay on
the internal network and check the Hindsight certificate. Include `hindsight-relay` in
the first service selection during rollout.

The server chooses a tenant from the authenticated key. Bank names refer to banks within
that tenant's schema, including when two tenants use the same name. For a future
Paperclip hire, keep the built-in memory until the operator issues an individual tenant
key and enrolls the profile. On retirement remove the tenant key from the owner
configuration, reconcile the service, and confirm the old key receives HTTP 401. Keep or
erase the stored memories according to the owner's retention decision.

The provider recalls from the role's bank. Agents can save short, source-linked lessons
with the published tool. The recipe disables automatic conversation capture and copying
`MEMORY.md` and `USER.md` into Hindsight. Treat recalled content as prior observations.
Check it against trusted sources before taking action.

## Inspect and verify

To inspect memory in Hermes Desktop, stage the published Memory UI checkout at the
revision in the component catalog and set `hindsight_viewer_checkout` on the Hermes
component. The recipe installs the viewer's server plugin in each enrolled profile. Copy
the same revision's `desktop/plugin.js` to `desktop-plugins/hermes-memory-ui/plugin.js`
under the Desktop client's Hermes home. Enable Memory in Desktop and select the
connection for the profile you want to inspect.

The Desktop viewer connects through the profile's Hermes gateway. It doesn't need a
separate copy of the Hindsight key. You can also inspect a tenant with Hindsight Control
Plane or its CLI. Keep operator credentials with the operator.

Before rollout, start two disposable profiles with the same model and different test
lessons. Check that each recalls and applies its own lesson in a new session and can't
recall its peer's lesson. Read back the saved text and source. With both credentials
test cross-tenant listing, recall, mutation and deletion, and re-read both banks. Stop
the fixture API and check the profile reports provider failure and still has its native
notes. Restore the API and confirm recall resumes.

## Replace an existing service

Inventory recent clients first. Store one private PostgreSQL backup and test a restore.
Use Hindsight's `transfer/export` and `transfer/import` bank endpoints to copy the data
active applications still need. Leave history out and review bank settings before
copying webhooks or directives. Store those banks in a separate legacy tenant on the
managed server. Test existing client calls before switching them. The rest of the old
banks stay in the private backup.

Stop the previous API before starting the managed service on the selected port. Enable
one pilot profile first, then the other profiles one at a time. Restore the previous
service and configuration if the new service or a required client fails qualification.
After the rollout, retire the old agent-session collectors and unused units. Use the
existing database backup procedure for the single managed server.
