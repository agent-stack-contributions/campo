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

During install and upgrade, Docker Compose waits for the managed services to pass health
checks. Snapshot recovery starts the saved containers directly. Campo gives Paperclip up
to five minutes to answer through the host port before recovery fails.
