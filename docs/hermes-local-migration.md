# Move from `hermes_local` to `hermes_gateway`

This note is for older or external configurations that still set an agent's adapter type
to `hermes_local`.

## Status

In the Campo `reporting-line` Paperclip image built with this change, every
`hermes_local` run and connection test fails with `hermes_local_refused`. The Hermes
version makes no difference. Your agents keep failing until you move them.

## Why Campo refuses `hermes_local`

It always starts Hermes with `--yolo`, so commands run with no approval step. On a
shared gateway, a command could also hold the token of another run. Other Paperclip
images still allow `hermes_local`.

## Steps

1. Run a Hermes gateway for each identity, with its own profile and its own key.
2. In Paperclip, change the agent's adapter type to `hermes_gateway` and enter that
   gateway's address and key. Managed profiles use `"managedProfile": true`, as in
   [staffing](staffing.md#hire-request).
3. Run the connection test. Then check the tools below for this worker. Stop if either
   check fails. Run one task before moving the next identity.

The audit found that `hermes_gateway` doesn't yet enforce a `read-only` or
`workspace-write` setting. Don't rely on it to limit a reviewer.

## Check tools on each worker

A listening gateway can still lack a Model Context Protocol (MCP) tool. Put the exact
Hermes tool names for each Paperclip role in a file such as `roles.json`. Each role must
require at least one tool:

```json
{
  "engineer": {
    "required": ["mcp__docs__write"],
    "optional": ["mcp__docs__read"]
  },
  "reviewer": { "required": ["mcp__docs__read"] }
}
```

Run [check_worker.py](../components/agent-runtime/hermes/check_worker.py) once inside
each worker, even when two workers share a role. Use the same non-root account, working
directory, Hermes Python environment and service environment as that gateway. Include
its `HERMES_HOME`, `API_SERVER_HOST`, `API_SERVER_PORT`, `TMPDIR` and server
credentials. The check uses loopback for wildcard addresses. A fresh container shell may
not inherit the service settings. Don't print or copy secrets into the policy. For
example, mount both files under `/checks` without write access and run:

```sh
/opt/hermes/.venv/bin/python -I /checks/check_worker.py /checks/roles.json engineer
```

The check tests the local listener and starts fresh server discovery with Hermes. It
doesn't call a model or run on each turn. Exit 0 means the listener is up and Hermes
found every required tool. Missing optional tools trigger a warning. Exit 1 means a
listener or required tool is missing. Exit 2 means the check couldn't run.

If a `tsx` launcher can't create a socket, a long temporary path can exceed the system
limit. Set `TMPDIR` in that server's settings to a short directory owned by the worker
with mode `0700`. Use a separate directory per profile. Restart the worker and repeat
the check.
