# Managed profile qualification

Build the two managed images using the
[shared build recipe](../../components/build/README.md). Check out the
Paperclip base revision in its build pins and stage the task helper with the
[reporting recipe](../../components/orchestration/paperclip/reporting/README.md#stage-the-task-helper).

On a disposable Linux Docker host with the pinned PostgreSQL image loaded,
run from this repository:

```sh
python3 -m tests.native_hermes_hire.check \
  --paperclip-image agent/paperclip:managed \
  --hermes-image agent/hermes:managed \
  --task-bridge /path/to/paperclip-task.mjs --delegated
```

The delegated run exercises both native hire routes with a manager key. Both
routes must refuse an unapproved policy, an unrelated manager and adapter
overrides. With the approved configuration, each hire reaches readiness,
saves a 14,400-second run timeout, reports a task and retires. Run again without
`--delegated` to check the operator path with the `staff add` adapter settings and
with an explicit shorter limit.

The fixture launches the managed-profile Compose example with fresh volumes,
synthetic credentials and no external route. A deterministic local model uses
the actual report tool. The test checks named-profile readiness with the saved
key, reads back completed and blocked reports with their run IDs, and checks that retirement
stops the gateway, revokes both credentials and keeps memory.

Run the separate two-profile check using the same Hermes build:

```sh
python3 -m tests.native_hermes_hire.profile_isolation \
  --hermes-image agent/hermes:managed \
  --task-bridge /path/to/paperclip-task.mjs
```

Each worker can open its own mode-0600 credential. Its peer's volume is absent.
A foreign UID cannot open the credential even inside the container. An
unauthenticated worker cannot manage profiles, and cannot see the Dashboard key
or process. The check starts and retires each named gateway through its Dashboard.

Also run the integrated check with both images. Paperclip hires two profiles
before either retires. Each worker opens its own credential file and attempts
to open the peer file. The peer path must be absent from that worker's mount.

```sh
python3 -m tests.native_hermes_hire.managed_isolation \
  --paperclip-image agent/paperclip:managed \
  --hermes-image agent/hermes:managed \
  --task-bridge /path/to/paperclip-task.mjs
```

Add `--recursive` and use the Paperclip `reporting-line` image to qualify a
manager hiring a lead and the lead hiring a worker. The worker reports its
assigned task before retirement. A move to an unrelated reporting line must
fail with Paperclip's reason. The test retires the worker before the lead.

Run the slot recycle check with both images to verify that two hires can use the same
port and worker in sequence. The second hire must be unable to open the first
profile's credential file or its archived store.

```sh
python3 -m tests.native_hermes_hire.slot_recycle \
  --paperclip-image agent/paperclip:managed \
  --hermes-image agent/hermes:managed \
  --task-bridge /path/to/paperclip-task.mjs
```
