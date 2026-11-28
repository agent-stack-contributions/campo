#!/bin/sh
set -eu
umask 077
[ "$#" = 1 ] || { printf 'Usage: %s NEW_BACKUP_DIRECTORY\n' "$0" >&2; exit 2; }
backup=$1

# The caller stops Paperclip writes first so attachments match the database.
running=$(docker compose ps --status running -q server)
if [ -n "$running" ]; then
    printf 'Stop Paperclip writes before this backup.\n' >&2
    exit 1
fi
mkdir "$backup"
docker compose exec -T db sh -ec '
    export PGPASSWORD="$POSTGRES_PASSWORD"
    exec pg_dump --no-password --lock-wait-timeout=10s --format=custom \
        --no-owner --no-privileges --username="$POSTGRES_USER" --dbname="$POSTGRES_DB"
' > "$backup/database.dump"
docker compose exec -T db pg_restore --list < "$backup/database.dump" > /dev/null

docker compose run -T --rm --no-deps --entrypoint tar server \
    -C /paperclip -cpf - . > "$backup/data.tar"
tar -tf "$backup/data.tar" > /dev/null
(
    cd "$backup"
    sha256sum database.dump data.tar > SHA256SUMS
)
