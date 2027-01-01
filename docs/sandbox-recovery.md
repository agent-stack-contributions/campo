# Review interrupted sandbox work

After a reboot or forced stop, start the sandbox with `./campo sandbox up work`. Then
run `./campo sandbox status work` or `./campo sandbox doctor work`. Under
`Work waiting for your decision`, both commands show issues that Paperclip has put on
hold because it couldn't confirm what a run did before it stopped. Each entry names the
issue and the run, if known, and links to the issue in Paperclip.

Open the link on the board and check what the run completed before deciding how it
should proceed. Campo doesn't clear holds or restart work from this report. The report
is separate from the doctor checks: a hold doesn't change the exit code. If the report
is unavailable or incomplete, check Paperclip and try again. An unavailable report
doesn't mean there are no holds.

If the sandbox uses a [Runner VM](sandbox.md#start-the-runner-virtual-machine), `up`
creates it again after the sandbox is ready. If that fails, the sandbox still starts and
`up` prints the reason and the `runner create` command to run. While the VM is offline,
`status` shows `Runner VM: offline` and pull requests wait for their checks.

During install and upgrade, Docker Compose waits for the managed services to pass health
checks. Snapshot recovery starts the saved containers directly. Campo gives Paperclip up
to five minutes to answer through the host port before recovery fails.

## Updates hold new runs

From before the snapshot until the update ends, Paperclip starts no new run. Work that
arrives waits and runs afterward, and both delivery timers in the sandbox skip their
passes. Updates without a snapshot, such as a model change, hold new runs too.

- If Campo refuses the update, or the update fails and Campo restores the snapshot, the
  hold ends with it.
- If the command dies before Campo seals the hold, or during an update without a
  snapshot, the hold ends by itself after two hours.
- If the command dies after Campo seals the hold but before the snapshot completes, run
  `./campo sandbox recover <name>` to end the hold. `doctor` reports the hold.
- If it dies after the snapshot, or you used `--keep-failed`, agents stay idle until
  `./campo sandbox recover <name>` succeeds. `doctor` reports the hold.
- A restore discards everything written in the sandbox since the snapshot. It can't undo
  what runs already did outside the sandbox.

The update that first installs this isn't protected: it starts the old Paperclip and
timer services. Run it by hand at a quiet time. An update on a sandbox that can't keep a
hold across a restart says that it doesn't hold new runs.
