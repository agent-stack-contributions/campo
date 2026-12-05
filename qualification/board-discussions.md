# Board discussion rehearsal

On 2026-12-05, a disposable Lima sandbox ran real Zulip, Hermes and Paperclip.
The [development seed](../examples/sandbox/campo-development.yml) enrolled the
board when the first repository was imported. A local model powered the Hermes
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

## Repeat the rehearsal

Use the [development sandbox setup](../docs/development-organization.md#start-the-team)
with an approved model endpoint and a throwaway repository. Start a discussion
using the [board commands](../recipes/board-governance/README.md#hold-an-ad-hoc-meeting).

1. Check that the lead mentions the heads in Zulip, the heads answer there, and
   the secretary posts minutes from its own account.
2. Close with one assigned follow-up. Read the resulting Paperclip issue and
   confirm its parent, assignee and link to the original minutes.
3. Clear just that outbox acknowledgement in the fixture. Retry through the
   board service and confirm it returns the same issue. Check both scope denials.
4. Open another discussion and call a vote. Submit known ballots, check the tally,
   ask for minutes and close without a follow-up.
