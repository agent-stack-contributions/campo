# Check planned sandbox stops and snapshot recovery

Use a disposable sandbox with the pinned Paperclip and Hermes images. Record the Campo
commit, image digests, run IDs, and results. Use the disposable sandbox for every stop.

## Check a planned stop

1. Start a task that stays active while you run `campo sandbox stop NAME`. Let the task
   finish within the drain window. Check that Paperclip stops before the gateways and
   database. Start the sandbox again. Check that the task finished once, without a retry
   or a recovery action.
2. Repeat with `--drain-timeout 0` while a task is active. Campo must refuse to halt the
   guest. Check that the task can still finish. This is the current behavior, not a
   confirmed gateway cancel.
3. In the disposable sandbox, repeat with `--force` and an active gateway run. After
   startup, check that `status` and `doctor` show the recovery action for that run.
   Check that neither Paperclip nor Hermes starts the task again.

## Check a restored snapshot

Use an update that takes a recovery snapshot after the drain. Keep the failed update in
place with `--keep-failed` so that you can run `campo sandbox recover NAME`. Check that
the database, Paperclip server, gateways, and dashboards start in that order. Check that
the command waits for Paperclip health before it reports success. Recovery gives
Paperclip two minutes plus five seconds per Paperclip container, up to five minutes.
Repeat with enough workers to reproduce a slow boot and record the time from VM boot to
Paperclip health.

## Check gateway stop proof when the image supports it

The planned halt path waits for active work to finish or refuses to stop. It has no
proof that Hermes stopped an active run. The stop proof in the CAM-220 design needs a
separate live check with the pinned images.

With the stop proof in place, trigger a planned halt with an active, issue-scoped
gateway run. Record the terminal Hermes status, confirm that the session still contains
finished tool results, and check that Paperclip links one retry to the original run
through `retryOfRunId`. Make sure the agent doesn't enter the error state and Hermes
doesn't start a second turn on its own. Repeat with a stop that Hermes can't confirm.
Paperclip must keep the recovery action and must not retry the run on its own.
