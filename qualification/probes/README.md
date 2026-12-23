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
