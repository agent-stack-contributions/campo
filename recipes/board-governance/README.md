# Run the board governance service

Use this optional service to record agenda items and votes from Zulip, publish board
decisions and minutes, and send approved follow-ups to Paperclip. The service uses a
local SQLite database and an operator-only Unix socket. It reconciles existing messages
and issues before creating new ones.

Install the Python files in `/opt/agent-organization/board-governance`, owned by the
operator, and install the [systemd unit](systemd/agent-organization-control.service).
Create an `agent-organization` service account and give it sole write access to
`/srv/agent-organization`. Run Paperclip on local port `3100` or use `--paperclip-port`
in the service override. Keep the existing socket and database paths for adoption.

Supply the Paperclip company, project, and web URL in the site's environment file.
Provide the role and department policy, the Zulip account and channel layout, the Zulip
CA certificate, and the two credentials at the paths referenced by the unit. Permit only
the approved Zulip LAN destination in a systemd `IPAddressAllow` drop-in. Keep the two
credentials and the database outside worker contexts.

The policy maps authorized tool reviewers to `technology` or `security`, names the
`trial_runner`, and lists `security_hold_reviewers` and `board_update_readers`. The
layout supplies the board's `timezone` and `runner_actor` alongside its standing heads
and Zulip IDs. The board socket uses the existing `chair` and `chief-of-staff` actor
IDs. Standing heads come from the site's role policy.

Before changing an existing installation, back up the database and save the old unit and
site inputs. Keep one service active for the socket and database. After switching, check
a socket snapshot and an unauthorized caller before removing the old files.
