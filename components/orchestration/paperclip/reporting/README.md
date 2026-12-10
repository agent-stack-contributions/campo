# Report to Paperclip from isolated Hermes profiles

Use Paperclip's native task-scoped keys and its pinned `paperclip-task.mjs` helper to
post reports from isolated Hermes profiles. This Compose recipe uses HAProxy to limit
which profiles and API routes can reach Paperclip. Paperclip checks who made each
request, which tasks they can write, and which run made the report.

## Set up the route

1. Use an internal Docker bridge for the profile containers. Give admitted profiles
   stable IP addresses. Write one address per line in a private allowlist file. Profiles
   outside this list cannot use the route.
2. Provide a Unix socket named `api.sock` in a private host directory. It must connect
   to Paperclip's HTTP port. On separate hosts, use a native OpenSSH local forward to
   the remote loopback listener. Use a server-pinned host key and a tunnel identity
   restricted to that destination. Keep the tunnel key and socket outside every profile.
3. In a private Compose environment file, set `HERMES_GATEWAY_NETWORK` to the existing
   bridge, `PAPERCLIP_SOCKET_DIRECTORY` to the socket directory, and
   `PAPERCLIP_REPORTING_SOURCES` to the allowlist. Set `PAPERCLIP_SOCKET_UID` and
   `PAPERCLIP_SOCKET_GID` to the socket owner's non-root IDs. If Paperclip uses another
   internal authority, set `PAPERCLIP_UPSTREAM_HOST`.
4. Check the native config and start the reporting route.

   ```sh
   docker network inspect --format '{{.Internal}}' YOUR_GATEWAY_NETWORK
   docker compose --env-file /private/reporting.env run --rm --no-deps reporting haproxy -c -f /usr/local/etc/haproxy/haproxy.cfg
   docker compose --env-file /private/reporting.env up -d
   ```

   The network check should return `true`. Compose publishes no host port. Hermes
   profiles on the bridge use `http://paperclip-reporting:18610` as `PAPERCLIP_API_URL`.

## Stage the task helper

Campo stages the pinned Paperclip helper when it applies a sandbox. If you run the
standalone managed-profile example, build the
[managed Paperclip image](../../../build/README.md) from this revision. Stage the helper
from the pinned Paperclip checkout. Run this command from the Campo root.

```sh
sh components/orchestration/paperclip/reporting/stage-helper.sh \
  /path/to/pinned-paperclip /path/to/task-helper \
  components/orchestration/paperclip/reporting/task-helper-unblock.patch
```

The staged helper includes
[Paperclip PR #23317](https://github.com/paperclipai/paperclip/pull/23317) until the
pinned Paperclip revision includes that change.

Ansible stages the helper at `paperclip/task-helper` inside the stack directory. Sandbox
setup sets `PAPERCLIP_TASK_BRIDGE_DIR` to that directory before applying the worker
Compose file. When running the standalone Compose example, set the same variable to the
directory you staged. Each worker mounts it read-only.

## Report from a current run

Issue a distinct Paperclip `task_bridge` key scoped to the reporting project. Give each
profile only its own key. Pass the current Paperclip run ID to the task helper as
`PAPERCLIP_RUN_ID`. The
[managed-profile example](../../../agent-runtime/hermes/hire/README.md) exposes the
helper as a report-only tool. Existing profiles can use the same helper with their own
restricted tool configuration. To mark a task blocked, name the action you need to take
before work can resume, or use an existing unresolved blocker or pending decision.
Paperclip still requires a review path for `in_review`. The tool reads the issue before
a blocked report and sends nothing when every blocker is already done or cancelled,
because Paperclip would wake the agent again.

Before switching a profile, post to its assigned issue during a current run. Read back
the comment's author and `createdByRunId` from Paperclip. Try an out-of-scope write
during that run and confirm Paperclip refuses it. The route admits identity and inbox
reads, a read of one issue, issue creation, comments, and status changes.

## Add or retire a profile

Use the [native managed-profile example](../../../agent-runtime/hermes/hire/README.md).
Paperclip manages the hire and retirement. Hermes starts the role in its own store. The
retired `/staffing` endpoint has no route in this recipe. The listener forwards task
requests for admitted profiles.

The worker-to-listener hop uses HTTP inside the private Docker bridge. SSH protects
traffic between hosts. The listener logs the source address, selected backend and HTTP
result. Before replacing an existing route, check reporting and an unrelated task write
from an admitted profile with an active run.
