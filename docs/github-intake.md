# GitHub issue intake

A script on the host reads a repository's open GitHub issues. It creates one Paperclip
task for each approved one. A script makes that choice, not a model. The task holds the
triage guidance for the Lead, then the checked title and body. It never includes
comments.

It's **off** until the owner finishes the checklist below and starts the timer. Its
tests use stand-in servers. Nobody has run it against real GitHub or a real Paperclip.

## Which issues it picks up

It picks up an issue when either rule holds.

- **Maintainer issue.** The author, everyone who edited the body and everyone who
  renamed the title are on the maintainer list.
- **Labeled issue.** It carries the approval label, a maintainer applied it last.
  Neither title nor body changed at or after that moment. A change by anyone else must
  also be at least `quiet_hours` older than the label.

The quiet time exists because someone can edit an issue after a maintainer reads it and
before the label lands. GitHub doesn't record what the maintainer read. A recent change
by a non-maintainer refuses the label. Wait and read the issue again. Then remove and
apply the label.

This has a limit. A maintainer may label from a page loaded more than `quiet_hours` ago.
That can still approve text they didn't see. Reload the issue before you label it.

Set `quiet_hours` from 1 to 8760 (one year). A longer wait would switch the label rule
off.

The edit history may not list the last edit time. That counts as a change by a
non-maintainer.

Anything unclear means no task. Examples are an empty maintainer list or an API error.
Others are a missing field and a history too long for one page.

A changed issue that passes again updates the same task. A change that doesn't pass
leaves the task unchanged.

An optional top-level `ownership` block applies the
[initiative ownership policy](ownership.md) after these approval checks and before Campo
creates or updates a Paperclip task. Set `ownership.team` to the claiming team and
configure its remits, repositories, projects, initiatives, exclusions, and signals in
the same block. Campo skips other-team and excluded issues, and issues with uncertain
ownership, without creating or modifying a task. The log uses `ownership_excluded` or
`ownership_uncertain` as the reason prefix.

## Reason codes

The log shows each skipped issue as `issue=<number> skipped reason=<code>`.

| Code                             | Meaning                                            |
| -------------------------------- | -------------------------------------------------- |
| `not_approved`                   | Not a maintainer's issue and no approval label     |
| `edited_by_non_maintainer`       | A maintainer's issue that someone else changed     |
| `label_event_missing`            | The label is there but no record of who applied it |
| `label_not_by_maintainer`        | A form or a non-maintainer applied the label       |
| `edited_after_approval`          | Title or body changed at or after the label        |
| `edited_shortly_before_approval` | A non-maintainer changed it too near the label     |
| `truncated_history`              | More edits, events or labels than one page holds   |
| `missing_field`                  | The response lacked something the checks need      |

A run that stops as a whole logs `nothing picked up reason=...`.

## Questions for the author

The filter's GitHub token can't write. The Lead writes a question on the task and a
maintainer posts it on the issue. The author answers by editing the issue body.

Some issues needed the label. For those, the maintainer reads the new text and waits out
the quiet time. Then they remove and apply the label. A maintainer's own edit to a
maintainer issue needs no label.

## Run it on the host

Finish the checklist first. From a Campo checkout in `~/campo`:

1. Create `~/campo/.venv` and install `requirements.lock` into it with
   `--require-hashes`.
2. Copy [the settings](../examples/host/github-intake/intake.yml) to
   `~/.config/campo/github-intake.yml` and fill them in.
3. Put the two credentials in `~/.config/campo/github-intake.env` (mode 0600):
   `CAMPO_INTAKE_GITHUB_TOKEN` and `CAMPO_INTAKE_PAPERCLIP_KEY`.
4. Copy the [service](../examples/host/github-intake/campo-github-intake.service) and
   [timer](../examples/host/github-intake/campo-github-intake.timer) to
   `~/.config/systemd/user/`.
5. Run `systemctl --user daemon-reload`, then
   `systemctl --user start campo-github-intake.service`, and read
   `journalctl --user -u campo-github-intake.service`.
6. Run `systemctl --user enable --now campo-github-intake.timer`. The timer needs user
   lingering (`loginctl enable-linger`) to run while nobody has a session.

To switch it off: `systemctl --user disable --now campo-github-intake.timer`.

The folder `~/.local/state/campo-github-intake/` records each pickup. Keep it. Without
it, issues older than seven days in the record get a second task.

## Owner checklist for Phase 1

These are the owner's jobs. All are open. "Unverified" marks behavior nobody has checked
against the real service.

- [ ] Create one approval label. No issue form may set it. Unverified: a form's own
      `labels:` key probably applies to anyone's submission.
- [ ] Give triage rights to maintainers and nobody else. Unverified: GitHub drops labels
      that users without push access set through the API. The API description says so.
- [ ] Collect each maintainer's numeric user ID for `maintainer_ids`.
- [ ] Keep field filing accounts off that list. No maintainer authorizes field filing
      with their own account.
- [ ] Create an Issues token for the filter with read access, stored on the host and
      nowhere else. Unverified: how a fine-grained token behaves with this query.
- [ ] Create a Paperclip API credential for the filter, stored on the host and nowhere
      else. Limit it as far as Paperclip allows. Unverified: which limits it offers.
- [ ] Install and enable the host timer (steps above). Unverified on a real host.
- [ ] Create the field filing App ("campo-intake": Issues read/write, Metadata read,
      device flow on, no webhook, installed on the public repository and no other) and
      the filing accounts. Unverified: a device-flow token can't push.
- [ ] Have each deployment supply its private list of names and hosts to redact from
      field reports.
- [ ] Protect `main`: require a pull request, code owner review and checks. Dismiss
      stale approvals. Forbid force pushes and App bypass. Unverified: how branch
      protection treats App reviews.
- [ ] Before switching on, check on a test issue that `userContentEdits`, `lastEditedAt`
      and the label and rename events look as the filter expects, and that
      `lastEditedAt` equals the newest `editedAt`. If it doesn't, the filter refuses
      edited issues. Unverified: none of this query has run against real GitHub.
