# Native Hermes profiles for Paperclip hires

This opt-in Compose recipe pairs Paperclip with a dedicated Hermes profile host. A
native Paperclip hire with adapter type `hermes_gateway` and
`adapterConfig.managedProfile: true` uses the operator's policy. Hermes creates and
starts the named profile. Paperclip binds a per-profile gateway key as a saved secret
reference, verifies the name and credential, and releases work. Native termination stops
the gateway, revokes its keys, and moves its store out of the worker's mount. The next
hire can use the same port with an empty store.

The Dashboard runs in a separate container with its own process namespace and credential
mount. It uses the native s6 control FIFO on the slot's supervisor volume to start and
retire the named gateway. The worker cannot see the Dashboard process or credential
file. The two-profile Linux test also checks that native management rejects
unauthenticated requests, and that both gateways start and retire.

## Pin the components

Build the `managed` variant of both images with the
[shared recipe](../../../build/README.md). Stage the pinned Paperclip helper using the
[reporting recipe](../../../orchestration/paperclip/reporting/README.md). Set
`PAPERCLIP_TASK_BRIDGE_DIR` to the directory holding the staged helper.

An instance administrator can authorize a managed hire directly. Set
`allowReportingLineHires` to `true` in the operator-owned policy to permit managers with
native hiring permission to use the approved profile inside their own reporting line.
The example gives each profile a key scoped to one project.

## Configure a fresh stack

1. Provide the Compose variables in a private environment file outside the checkout. Set
   `POSTGRES_PASSWORD`, `PAPERCLIP_DATABASE_URL` (host `db`), `BETTER_AUTH_SECRET`,
   `PAPERCLIP_PROFILE_IMAGE`, `HERMES_PROFILE_IMAGE`, `HERMES_PROFILE_UID`,
   `HERMES_PROFILE_GID`, `HERMES_PROFILE_GATEWAY_PORT`, and the file paths required by
   [compose.yml](compose.yml). Use one random admin token. Give Paperclip access to its
   copy. Keep the Dashboard copy in a private host directory, readable by the Dashboard
   UID. The worker has no token mount.
2. Copy [policy.example.json](policy.example.json) outside the checkout. Supply the
   model URL and model name for the dedicated profile host. Use a model endpoint enabled
   for that host. Keep the Hermes root, Docker launch environment, and managed
   environment free of provider credentials. Reserve one port for this profile host. The
   policy enables memory and narrow MCP tools backed by Paperclip: `report_task` for
   reporting status through the task helper, plus read-only `list_issue_documents` and
   `get_issue_document` for inspecting evidence documents through the profile's
   `task_bridge` key. Paperclip scopes `task_bridge` reads to issues assigned to or
   created by that profile. With the `reporting-line` image, the profile can also read
   documents of a directly linked blocker, sibling, or parent issue. This works only
   when someone else made the link, and it leaves out the comments attached to the
   document. No shell, workspace, or write access is added.
3. Run `docker compose --env-file /path/to/private.env up -d` from this directory. Sign
   in to Paperclip over the local bound port and create a company and reporting project.
   Update the mounted policy with those IDs, then submit a native hire with the adapter
   selection above. The policy is read when preparing or retiring a managed agent.
4. Wait for lifecycle state `ready`. Assign a task in the selected project and instruct
   the agent to use its report tool with the issue ID and current run ID. To retire
   after work settles, use Paperclip's native termination action.

Campo sandboxes start isolated workers as needed. For a standalone deployment, use
[profile.compose.yml](profile.compose.yml) once per simultaneously running managed
profile. Use Docker Compose and Docker Engine versions that support volume subpaths.
Give each slot its own Compose project, worker and Dashboard, non-root UID and GID,
profile volume, and supervisor volume. List each slot in `slots` with its gateway port,
private Dashboard origin, and token file as mounted in Paperclip. Mount that token only
in Paperclip and the corresponding Dashboard. Keep the named gateway route separate from
the Dashboard route.

Paperclip reserves one slot per live profile and sends lifecycle requests to that slot's
Dashboard. It rejects repeated ports, Dashboard origins and token paths. Keep the routes
and token mounts for existing bindings until their profiles have retired. A legacy
policy can still name a single port.

The recipe initializes an active directory and a separate archive directory in the slot
volume. The worker mounts only the active directory. After s6 confirms that the gateway
is down, the Dashboard removes the two runtime keys and moves the contents of the active
store into the archive. That leaves an empty store for the next hire. The archive
retains sessions and memory for recovery and is mounted only in the Dashboard. Paperclip
releases the reservation when retirement completes. A paused agent keeps its reservation
so it can resume.

For a dedicated slot reached through a private network, include
[routes.compose.yml](routes.compose.yml) after `profile.compose.yml`, with the site
network overlay last. Give the worker an address on that network and set
`HERMES_SLOT_ADDRESS` to the same address. Set `HERMES_SLOT_DISPATCH_SOURCE` to the
allowed caller's IP and `PAPERCLIP_REPORTING_UPSTREAM` to the reporting listener's host
and port. The proxy sends named-profile requests to the gateway. Dashboard requests use
the same source restrictions and still require the Dashboard token. The reporting proxy
listens only on loopback inside the slot.

To upgrade a slot created before subpath mounts were added, retire its existing agent
with the old recipe before applying the new Compose file and Hermes pin. The previous
data at the root of the volume stays outside the new worker mount.

The provided preset gives the worker memory and reporting tools. Production admission
also requires proof that the worker cannot read the Dashboard management credential.

To give managed agents Forgejo access, approve the repository and teams once using the
[Forgejo access recipe](../../../git-host/forgejo/agent-access/README.md). Its Compose
overlay tells Paperclip to load the plugin and require it for managed hires.

The [disposable qualification](../../../../qualification/native-hermes-hire/README.md)
uses synthetic credentials and a deterministic local model on a Docker network with no
external route.
