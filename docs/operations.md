# Install, upgrade and recover

1. Provision Linux, Docker/Compose, SSH trust, DNS/TLS, SMTP and private secrets. Choose
   a stable stack ID and dedicated storage. Bootstrap native owner accounts.
2. Select a reviewed revision and install its pinned tools. Copy inventory outside Git
   and run preflight. Adopt an existing service through an owner-reviewed plan.
3. Deploy to a disposable environment first. Check native login, profile storage,
   denials and persistence. Reachability alone doesn't qualify staffing or delivery.
4. Create the company, realm and named identities through native interfaces. Admit tools
   and projects before enabling schedules. Preserve existing platform IDs.
5. Make backups with native PostgreSQL, Zulip, Forgejo and profile tools. Test restore
   in isolation. For `upgrade.yml`, set `stack_backup_receipt` with `id`,
   `verified: true` and `restore_tested: true`. These fields are attestations; they
   don't run or prove a backup.
6. On a failed migration, stop the affected service and restore matched native data. Set
   `stack_restore_receipt` with `id` and `native_restore_complete: true` before
   `recover.yml`. An image rollback can't reverse a database migration. Keep volumes,
   keys and memories; don't erase them as an automatic recovery step.

The operator owns backup and recovery of external services. The recipes don't change
them. Check mode can't prove builds, provider access or credential denials. Inspect
native logs privately. Tasks hide secret-bearing output and diffs. Task budgets differ
from short collector and readiness deadlines.

For production adoption, compare rendered and live configuration first. Preserve IDs,
keys, volumes, routines and delivery protocols. Migrate through the existing admission
gate, one component at a time. Check independent review and native readback before
continuing. Don't replace live bridges or inference and signing paths to make a recipe
pass.

## Move an existing deployment onto the recipes

Rehearse the move at the current application revision. Change image pins after the first
deployment has read back the restored state.

- **Paperclip.** Use the same Compose layout for new and migrated installations. Take a
  logical backup with native `pg_dump`, and keep the instance files and secret-store
  encryption material with the backup. Restore into a separate PostgreSQL 18 deployment
  with scheduling disabled and no access to live integrations. Check the app revision,
  accounts and tasks, attachment storage, and secret access before admitting traffic. A
  PostgreSQL 17 volume requires a PostgreSQL major-version migration first. Use a new
  project and restore the dump there.
- **Hermes.** Restore each native profile root to `<stack_root>/hermes/roles/<profile>`
  under its own UID and GID. Keep the existing per-profile keys and model settings in
  private inventory. Bring up the target with schedules disabled and qualify the
  gateway, session store and chat and task routes before moving traffic.
- **Zulip.** Keep the current server external until the upstream Compose deployment has
  restored its database and uploads and verified the existing realm and account IDs. The
  shared layout uses PostgreSQL 18 and Zulip's built-in search. Test a migration from
  `pgroonga` before moving a database that uses it. Freeze writes and take a native
  `pg_dump` plus a snapshot of the Zulip `/data` volume. Run `pg_dump` and `pg_restore`
  from the database container. The pinned Zulip application image ships an older
  PostgreSQL client. Restore into separate storage with the target Zulip app stopped.
  Verify message IDs, authenticated bot access and attached file bytes before switching
  traffic. See the
  [Zulip backup guidance](https://zulip.readthedocs.io/en/stable/production/export-and-import.html).

`installation: adopt` admits a reviewed directory for management. The backup, data
transfer and traffic switch are separate operator actions.

Use the same layout and lifecycle for fresh and moved services. Choose host placement,
volume roots, endpoint addresses and model providers in inventory. Keep a deployment
external while another owner manages it or its state migration still needs a rehearsal.

## Put an isolated Zulip server behind the existing listener

Restore the database, uploads, secrets and TLS files before moving traffic. Some native
installs use PostgreSQL search dictionaries installed on the old host. Copy the files
the restored dictionaries reference and mount them with `:ro` in the database service.
Match the host's existing open-file limit if lower than the upstream Compose setting.

Keep Zulip on an internal Docker bridge with an explicit address and no published ports.
Configure Zulip to trust the bridge gateway as its proxy. Set private `zulip_ingress`
inventory with the container, network, container address, primary hostname, any
`additional_authorities`, certificate, certificate key, CA file, firewall file, firewall
service, firewall table, Nginx worker UID, preview port and legacy site name. The
firewall service must support reload and load the named file. The existing table must
have `input` and `output` chains.

Run `components/chat/zulip/deploy/zulip-ingress.yml` to admit host-side HTTPS traffic to
the selected container and start a loopback preview on the existing Nginx service. Test
the preview, sign-in and service denials before freezing the source writes. After the
final native restore, run the playbook with `zulip_ingress_activate: true` to select the
new site on port 443. The original site file stays in place. For rollback, select the
original site, check the Nginx config and reload it. Reconcile writes against the
current database before bringing the old app back.

List any shared Nginx files that the original site loads in `live_http_includes`. These
files load with the live route. Before stopping the original service, run the playbook
with `zulip_ingress_check_only: true`. It checks the full replacement layout with Nginx
while the original site serves traffic.
