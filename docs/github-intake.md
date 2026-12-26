# GitHub issue intake

A script on the host reads a repository's open GitHub issues and creates one Paperclip
task for each approved one. A script makes that choice, not a model. The task holds the
triage guidance for the Lead, then the title and body that were checked. Comments are
never included.

It is **off** until the owner finishes the checklist below and starts the timer. It has
been tested against stand-in servers only, never against real GitHub or a real
Paperclip.

## Which issues are picked up

An issue is picked up when either rule holds.

- **Maintainer issue.** The author, everyone who edited the body and everyone who
  renamed the title are on the maintainer list.
- **Labelled issue.** It carries the approval label, a maintainer applied it most
  recently, and neither title nor body changed at or after that moment. A change by
  anyone else must also be at least `quiet_hours` older than the label.

The quiet time exists because someone can edit an issue after a maintainer reads it and
before the label lands. GitHub does not record what the maintainer read, so a recent
change by a non-maintainer refuses the label. Wait, read the issue again, then remove
and apply the label. The limit of this: a maintainer who labels from a page loaded more
than `quiet_hours` ago can still approve text they did not see. Reload the issue before
you label it. `quiet_hours` may be from 1 to 8760 (one year): a longer wait would only
switch the label rule off.

A last-edit time that the edit history does not list counts as a change by a
non-maintainer.

Anything unclear means no task: an empty maintainer list, an API error, a history too
long for one page, or a missing field.

A changed issue that passes again updates the same task. A change that does not pass
leaves the task as it was.

## Reason codes

Each skipped issue is logged as `issue=<number> skipped reason=<code>`.

| Code                             | Meaning                                            |
| -------------------------------- | -------------------------------------------------- |
| `not_approved`                   | Not a maintainer's issue and no approval label     |
| `edited_by_non_maintainer`       | A maintainer's issue that someone else changed     |
| `label_event_missing`            | The label is there but no record of who applied it |
| `label_not_by_maintainer`        | A form or a non-maintainer applied the label       |
| `edited_after_approval`          | Title or body changed at or after the label        |
| `edited_shortly_before_approval` | A non-maintainer changed it just before the label  |
| `truncated_history`              | More edits, events or labels than one page holds   |
| `missing_field`                  | The response lacked something the checks need      |

A run that stops as a whole logs `nothing picked up reason=...`.

## Questions for the author

The filter's GitHub token is read-only. The Lead writes a question on the task and a
maintainer posts it on the issue. The author answers by editing the issue body. For an
issue that needed the label, the maintainer reads the new text, waits out the quiet
time, then removes and applies the label. A maintainer's own edit to a maintainer issue
is picked up without a label.

## Run it on the host

Start only after the checklist is done. From a Campo checkout in `~/campo`:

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
   lingering (`loginctl enable-linger`) to run while nobody is logged in.

To switch it off: `systemctl --user disable --now campo-github-intake.timer`.

The record of what was picked up is in `~/.local/state/campo-github-intake/`. Keep it:
without it, issues picked up more than seven days earlier get a second task.

## Owner checklist for Phase 1

Only the owner can do these. None is done. "Unverified" marks behaviour nobody has
checked against the real service.

- [ ] Create one approval label. No issue form may set it. Unverified: a form's own
      `labels:` key probably applies to anyone's submission.
- [ ] Give triage rights to maintainers only. Unverified: GitHub drops labels set
      through the API by users without push access (from the API description).
- [ ] Collect each maintainer's numeric user ID for `maintainer_ids`.
- [ ] Keep field filing accounts off that list. No maintainer authorises field filing
      with their own account.
- [ ] Create a read-only Issues token for the filter, stored on the host only.
      Unverified: how a fine-grained token behaves with this query.
- [ ] Create a Paperclip API credential for the filter, stored on the host only and
      limited as far as Paperclip allows. Unverified: which limits it offers.
- [ ] Install and enable the host timer (steps above). Unverified on a real host.
- [ ] Create the field filing App ("campo-intake": Issues read/write, Metadata read,
      device flow on, no webhook, installed on the public repository only) and the
      filing accounts. Unverified: a device-flow token cannot push.
- [ ] Have each deployment supply its private list of names and hosts to redact from
      field reports.
- [ ] Protect `main`: pull request required, review from code owners, required checks,
      stale approvals dismissed, no force push, no bypass for Apps. Unverified: how
      branch protection treats App reviews.
- [ ] Before switching on, check on a test issue that `userContentEdits`, `lastEditedAt`
      and the label and rename events look as the filter expects, and that
      `lastEditedAt` equals the newest `editedAt` (if not, edited issues are refused).
      Unverified: none of this query has run against real GitHub.
