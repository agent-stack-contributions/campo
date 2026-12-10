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

## Hold an ad hoc meeting

The
[Campo development sandbox](../../../docs/development-organization.md#discuss-a-decision)
sets up a private **Campo Board** channel with the Project Lead, the standing heads and
a separate Board Secretary. The service uses its own credentials to publish meeting
records and deliver follow-ups. Use the board when the team needs a shared decision or a
record of its reasoning. Use normal tasks and review for routine work.

For an existing installation, configure `meeting_lead` and `meeting_secretary_id` in the
Zulip layout. Map both accounts to the policy roster. Keep the secretary's Hermes
identity separate from the service account.

The chair or lead opens a fresh topic in the board channel and posts this message:

```text
Convene board
Title: Project principles

Compare the proposed principles and record the open questions. Ask Engineering
to draft the agreed version after the discussion.
```

The service mentions the lead in that topic. The lead invites each head to contribute
and uses mentions to hand off turns. When the discussion is ready to close, the lead
asks the secretary to post a message starting with `Board minutes` on its own line,
followed by the summary. Only the secretary's Zulip account can file minutes.

Campo allows 4,000 characters for a brief or follow-up description and 8,000 for
minutes. The service sends a private refusal when a submission exceeds its limit and
keeps the original message in the topic.

If a head, the lead or the chair wants a vote, post `Call board vote` followed by
`Motion: <proposal>` and an optional `Alternative: <alternative>` in the meeting topic.
The service opens a ballot topic. Only standing heads can vote. The existing majority
and deadline rules apply.

After the minutes are posted and any vote concludes, the chair or lead posts
`Close board`. To authorize one follow-up, include these three lines:

```text
Close board
Follow-up: Draft the project principles
Assign to: engineering
Description: Draft the agreed principles for review in the project repository.
```

Use the assignee's role ID from the board policy. The role needs a Paperclip agent ID in
that policy. In the sandbox, the service can file tickets only under the **Board
follow-ups** parent and assign them only to the roster. The service links the ticket and
the minutes in its closing message. When the meeting ends without a follow-up, the
closing message links the minutes alone.
