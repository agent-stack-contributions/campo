# Back up and restore Paperclip

This recipe takes a PostgreSQL dump and saves Paperclip's `/paperclip` volume. It uses
the PostgreSQL client in the running database image, so the client matches the server.
The recipe works with the stack's Compose projects that store attachments on that volume
and use the bundled PostgreSQL service.

## Take a backup

Run the commands from the installed Paperclip project. Use the same `COMPOSE_FILE` and
`COMPOSE_PROJECT_NAME` as your normal deployment. Schedule a brief write pause so the
dump and attachment files match.

```sh
docker compose stop server
/path/to/stack/components/orchestration/paperclip/backup/backup.sh /private/backups/paperclip-001
docker compose start server
```

Start Paperclip again after a failed backup too. Only use a backup when the command
succeeds and writes `SHA256SUMS`. Encrypt the backup before transferring it off-host. It
can contain your application encryption key and private data.

Save the installed image references and private Compose inputs with your recovery
instructions. Keep the secret that Paperclip uses to decrypt its saved values. If you
set `PAPERCLIP_SECRETS_MASTER_KEY_FILE` to a file outside the volume, preserve that file
separately. Back up external attachment storage separately if you use it.

## Restore into a fresh project

Prepare a fresh Compose project with empty volumes, a different project name, and
private credentials. Select the saved Paperclip image and the same PostgreSQL major
version. Keep the restored project off the production network and disable its scheduler
until recovery checks pass.

```sh
export COMPOSE_PROJECT_NAME=paperclip-restore
/path/to/stack/components/orchestration/paperclip/backup/restore.sh /private/backups/paperclip-001
docker compose up -d server
```

Verify that you can sign in, open a known attachment, and use a saved credential. Check
all three before switching traffic. If the restore stops partway through, keep the
outputs and use a new project for the next attempt.

The NAS destination, encryption recipients, retention schedule, snapshot provider, and
credentials come from the site. For an external PostgreSQL service, use its native
backup procedure and capture the Paperclip data volume during the same pause in writes.
