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

With Dashboards started only on demand (CAM-523), no Dashboard should listen while
the sandbox is idle. Check that with `--expect-idle`, which fails if any port
answers like a Dashboard. Slot gateways still listen and don't count.

Exit codes: 0 no exposure, 1 exposure found or, with `--expect-idle`, a Dashboard
listening, 3 nothing listening in the range.
