# Probes

Small scripts that check a live sandbox from the inside. They're standard library
only, so they run in any worker without installing anything.

## Shared-loopback Dashboard probe (CAM-124)

Every managed slot shares one loopback, so a worker can reach the gateway and the
Hermes Dashboard of every other slot. `dashboard_loopback.py` checks what each
listening port in 18642 to 18699 shows to a caller without credentials:

- whether a token-shaped value appears in any page, redirect or API answer
- the status codes of public and private Dashboard APIs

It reports only status codes and the name of any token pattern that matched. It
never prints, stores or sends a token.

Run it from a worker:

```sh
python3 qualification/probes/dashboard_loopback.py
```

A port counts as a Dashboard when `/api/status` answers 200 with a JSON object
(public on every Hermes Dashboard, absent on the slot gateway), or when `/` shows
the Hermes bootstrap script or redirects to `/login`. That also catches a headless
Dashboard (`HERMES_SERVE_HEADLESS`) and one with no built frontend, which answer
404 on every page. A port counts as a gateway when `/health` answers 200 and
nothing marks it as a Dashboard.

With Dashboards started only on demand (CAM-523), no Dashboard should listen while
the sandbox is idle. Check that with `--expect-idle`, which fails if any port
answers like a Dashboard. Slot gateways still listen and don't count.

Run it only when the sandbox is idle. A Dashboard stays up for 120 seconds after the
last admin call, and one left behind by a failed start can stay until the fallback
sweep, about every 15 minutes. With `agent_approvals` set to `manual` or `smart`,
Dashboards stay on. Exit 1 is expected in all of these cases.

Exit codes, the first that applies wins:

- 1: exposure found (a token-shaped value, a `Set-Cookie` given to the caller
  without credentials, or a private API answering without auth), or with
  `--expect-idle` a Dashboard is listening.
- 4: inconclusive. A listening port is neither a confirmed gateway nor a confirmed
  Dashboard, a request failed, a port accepted no connection in time (a hung
  listener; only a refused connect counts as closed), the root redirected somewhere other than `/login`,
  or a body exceeded the scan limit or ended before its declared length.
  The probe can't say that port exposes nothing, so it doesn't
  pass it.
- 3: nothing was checked. No port in the range listens or, with `--expect-idle`,
  no slot gateway answers either. An idle sandbox still has its gateways, so this
  means the probe ran somewhere that can't see the slot loopback.
- 0: every listening port was classified and read in full, and none exposes
  anything.

## Worker park and wake probe (CAM-521 slice B0)

`park_wake.py` runs the live B0 check from the parking design note on one idle,
unpinned worker. It records what the worker was, stops it with a 90 second timeout,
wakes it with the same `docker compose up` command that ensure will use, waits for
the gateway health answer, and then watches for 10 minutes. Its report contains
stop time, kill and exit status, start and health timings, the number of gateway
starts and guest memory.

Pause the worker's Paperclip agent first so no task is dispatched while the worker
is stopped. Run this on the Lima host from the Campo checkout, replacing
`slot-11001` only if the idle worker has another name. It runs in the
`campo-reference` guest and writes the JSON report to the current directory on the
host. The probe never prints tokens and redacts token-shaped values in its report.

The probe looks the worker's gateway port up in
`<home>/private/team/hermes-runtimes.json` (override with `--runtimes-file`, or
pass `--gateway-port` directly). It reads `gateway_state.json` and
`gateway-starts.log` from the managed profile under
`/opt/data/profiles/paperclip-<agentId>/` and asks `/health` from inside the slot
container, because managed slots share Paperclip's network namespace and publish
no ports. Run it where the guest's `docker` can exec into the slot.

```sh
LIMA_HOME="${XDG_STATE_HOME:-$HOME/.local/state}/campo/vm" \
  limactl shell --workdir=/home/campo.guest campo-reference \
  sudo python3 - --worker slot-11001 \
  < qualification/probes/park_wake.py | tee park-wake-report.json
```

Run it three times with separate invocations. After each wake, resume the agent in
Paperclip during the 10 minute watch and start a task that runs for more than four
minutes; confirm the task completes. Do the same twice more with four other workers
busy. Each run should show one new gateway start, no kill, a gateway that answers
health without a Dashboard call, and the same profile and session.

For B0 step 7 (Paperclip server recreated while the worker is stopped), record the
stopped state first, recreate the server, then wake the worker from that saved
state:

```sh
LIMA_HOME="${XDG_STATE_HOME:-$HOME/.local/state}/campo/vm" \
  limactl shell --workdir=/home/campo.guest campo-reference \
  sudo python3 - --worker slot-11001 --stop-only --state /tmp/park-wake-step7.json \
  < qualification/probes/park_wake.py

# Recreate the Paperclip server here.

LIMA_HOME="${XDG_STATE_HOME:-$HOME/.local/state}/campo/vm" \
  limactl shell --workdir=/home/campo.guest campo-reference \
  sudo python3 - --worker slot-11001 --wake-only --state /tmp/park-wake-step7.json \
  < qualification/probes/park_wake.py
```

If any step fails, the report includes a recovery record and the probe runs the
same `compose up` command once more before exiting 1. Confirm `/health` answers
and resume the agent before repeating the run. If the stop step itself failed, the
report's `operator_action` says the worker may still be running, so check it with
`docker ps` before resuming the agent.

The report records the safe `active_work` field of the worker's `gateway_state.json`
before the stop and after the watch, along with `active_agents`, `parked_profiles`
and `served_profiles`. It cannot see background work that is not represented in
that file (for example queued Paperclip callbacks or scheduled jobs in the task
system). Record any such work you saw before stopping and check it after the wake;
the probe does not measure its latency or whether it resumed.

Exit codes: 0 pass, 1 failed check (recovery was attempted), 2 bad arguments or
missing sandbox state. The report is also printed as JSON on standard output.

## What a pass doesn't cover

- It shows only what the worker it runs in can reach. The Paperclip server
  container and the host need their own run.
- `/api/ws` and `/api/pty` get a plain GET, never a WebSocket upgrade, so a socket
  that accepts an upgrade without auth isn't detected.
- It sends no credentials, so a token that a Dashboard serves only after a login
  isn't visible.
- Tokens are found by pattern. A secret in a shape the script doesn't list, or
  shorter than 20 characters, isn't reported.
- Ports past 18699 aren't probed. Pass `--last` when there are more than 29 slots.

## Why a script of its own

gitleaks (pinned in `mise.toml`) has token rules, but it scans files and git
history, not live HTTP answers. `curl` could fetch the pages, but a shell wrapper
would still need its own logic to tell a gateway from a Dashboard, to drop each
match before printing and to report failed requests. A standard-library Python
script does all of that in one place, has tests, and runs in any worker without
installing anything.


## Worker parking live checks (CAM-521 slice B5)

`parking_live.py` covers the "Live checks after B4" from the parking design note.
Use it only on a sandbox where worker parking is on, which is the default for
managed Hermes with approvals off. It never changes settings. Run one check at a time from the Campo checkout on
the Lima host, with `SANDBOX` set to the guest's name:

```sh
LIMA_HOME="${XDG_STATE_HOME:-$HOME/.local/state}/campo/vm" \
  limactl shell --workdir=/home/campo.guest "$SANDBOX" \
  sudo python3 - parks --worker slot-11001 < qualification/probes/parking_live.py
```

Replace `parks --worker slot-11001` with the check you need. Exit 0 is a pass, 1 is
a failure and 2 means the sandbox wasn't ready or the arguments were wrong, so
nothing was proved. Give `--worker` only workers that have an agent.

| Live check | What the probe checks | Still by hand |
|---|---|---|
| Idle worker parks and frees memory | `parks --worker slot-N` | Leave that agent idle and outside the warm pool, and keep the guest quiet |
| Issue, comment, routine and Zulip turn wake a worker | `wakes --worker slot-N`, once per kind: health and image | Give the work when asked and confirm each run finishes |
| Apply, scoped apply, upgrade and reboot leave it parked | `parked --worker slot-N` after each | Run the operation, then run `wakes` to check the new image |
| Dashboard call and model change on a parked worker | `dashboard --worker slot-N`: the Dashboard starts | The call itself and the model change |
| Board heads and Secretary stay running | `pinned` | Ask each one a question in Zulip |
| 8 workers wake together | `burst` with `--worker` 8 times, all parked: health within 900 s and Zulip healthy | That 8 real runs each start within 900 s. This check wakes workers without runs |
| Parking off brings workers back | Apply with `enabled: false`, then `awake`. After switching to `manual` approvals, `awake --dashboards` | Watch that no more than two start at once |
| Doctor passes and leaves workers parked | `parked --worker slot-N` after doctor | Run `campo sandbox doctor` and confirm it passes |
| New board head stays running | `pinned` after waiting past `idle_minutes`, before and after disabling the board | Connect and disable the board. Check that the new worker is in the report |

`parks` accepts `--min-freed-mib` (default 200) and `--wait` in seconds. The design
expects about 306 MiB, and other services move the reading.

`dashboard` and `burst` wake workers without telling Paperclip. Paperclip still
counts them as parked and doesn't park them again until each has had a run, or the
Paperclip server restarts. Give each of those agents a short task afterwards, and
don't use them for `parks` before that.
