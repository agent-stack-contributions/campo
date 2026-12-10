# Board discussion rehearsal

On 2026-12-05, a disposable Lima sandbox ran real Zulip, Hermes and Paperclip.
The [development seed](../../examples/sandbox/campo-development.yml) enrolled the
board when the first repository was imported. The configured model powered the Hermes
replies. The two meetings discussed the order of sections in a fixture README.

The native replies and first set of minutes came from the sandbox running
`a9c37e4`. The first follow-up attempt could not list company issues. A later
attempt could not submit an explicit project ID. The shared governance recipe
at `7a7cf9b` delivered the pending ticket under a scoped parent, then ran the second meeting. The
readback below queries the original Zulip messages, governance state and Paperclip
records in that sandbox. The existing CI infrastructure jobs did not run this
rehearsal.

## Zulip and Hermes

```text
Zulip channel invite-only: True
Original Zulip senders: 14 chair, 16 board-service, 17 chief-of-staff, 19 chief-of-staff, 20 engineering, 22 quality, 23 architecture, 24 product, 47 board-secretary
Lead message 19 mentions all four heads; message 47 contains secretary minutes.
No-vote close: 83 links minutes 47 and CAM-4
Ballot records: 98 engineering yes, 99 architecture yes, 100 quality yes, 101 product yes
Published tally: 107 approved; secretary minutes: 113; close command: 114; no follow-up.
```

The four ballots were submitted through the enrolled Zulip accounts with test
choices. Hermes supplied the lead and head replies and both sets of minutes.
The sender readback checked the original messages for later edits.

## Paperclip

```text
Paperclip CAM-4: parent Board follow-ups; assignee Engineering; linked minutes 47.
Lost acknowledgement: one matching issue before and after; same issue ID: True
Outside approved parent: HTTP 403 Task bridge key is outside its approved parent or project boundary.
Outside allowed assignee list: HTTP 403 Task bridge key cannot assign work to that agent.
Temporary assignee-check key revoked.
```

To test replay, the rehearsal cleared the delivery acknowledgement for the
existing outbox row in the disposable SQLite database. It read the service
snapshot to retry delivery, then compared the issue count and Paperclip issue ID
with their values before the retry. The board service key made the request
without a parent. A second key restricted to Engineering requested an assignment
to Architecture under the correct parent. The fixture revoked that key after the
request.

## Upgrade and repeat after review

The first repeat on `9c807f9` uncovered an upgrade failure. All four heads and
the secretary started before Zulip was ready. Their adapters reported `fatal`
after a connection timeout. Campo skipped recovery because it recognized their
saved settings. The lead also proposed using a shell command for a mention.
The chair denied the command and continued in Zulip.

The recovery change checks each worker's live Zulip connection during apply.
It keeps connected workers running and uses the existing profile reconfiguration
to start a failed attachment once Zulip is ready.

The standard `campo sandbox apply` reran at
`66097ca94e7c9a48e1a2b0619d70e0de01818da8`. All five adapters again reported
`fatal` before board setup and all five were connected when apply finished.
The installed governance modules and systemd unit matched that revision.
The evidence commit changes this document alone.

```text
Native Zulip gateway state after apply: all four heads and secretary connected.
Opened 143; board service mention 145; native lead reply 158.
engineering: chair mention 159; native reply 160.
architecture: chair mention 162; native reply 163.
quality: chair mention 164; native reply 165.
product: chair mention 166; native reply 167.
No-vote close 183 links secretary minutes 175 and CAM-9. Paperclip kept one issue with the same ID after replay.
Ballots: [('engineering', 196), ('architecture', 197), ('quality', 198), ('product', 199)]. Approval 205; secretary minutes 231; close 239 without a ticket.
Outside approved parent: HTTP 403 Task bridge key is outside its approved parent or project boundary.
Outside allowed assignee list: HTTP 403 Task bridge key cannot assign work to that agent.
Temporary assignee-check key revoked.
```

The chair denied proposed shell commands and used normal Zulip mentions to
continue. The secretary's first minutes request hit a model HTTP 429. A retry in
Zulip returned the minutes. The chair approved no shell commands.

## Repeat the rehearsal

Use the [development sandbox setup](../../docs/development-organization.md#start-the-team)
with an approved model endpoint and a throwaway repository. Start a discussion
using the [board commands](../../components/governance/board/README.md#hold-an-ad-hoc-meeting).

1. Check that the lead mentions the heads in Zulip, the heads answer there, and
   the secretary posts minutes from its own account.
2. Close with one assigned follow-up. Read the resulting Paperclip issue and
   confirm its parent, assignee and link to the original minutes.
3. Clear just that outbox acknowledgement in the fixture. Retry through the
   board service and confirm it returns the same issue. Check both scope denials.
4. Open another discussion and call a vote. Submit known ballots, check the tally,
   ask for minutes and close without a follow-up.
