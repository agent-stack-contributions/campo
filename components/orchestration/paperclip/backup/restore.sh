#!/bin/sh
set -eu
[ "$#" = 1 ] || { printf 'Usage: %s BACKUP_DIRECTORY\n' "$0" >&2; exit 2; }
backup=$1
: "${COMPOSE_PROJECT_NAME:?Set COMPOSE_PROJECT_NAME to a new project name}"
(
    cd "$backup"
    sha256sum -c SHA256SUMS
)
containers=$(docker compose ps -a -q)
volumes=$(docker volume ls -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME")
if [ -n "$containers" ] || [ -n "$volumes" ]; then
    printf 'Restore requires a fresh Compose project.\n' >&2
    exit 1
fi
docker compose up -d --wait db
docker compose exec -T db sh -ec '
    export PGPASSWORD="$POSTGRES_PASSWORD"
    exec pg_restore --no-password --exit-on-error --single-transaction \
        --no-owner --no-privileges --username="$POSTGRES_USER" --dbname="$POSTGRES_DB"
' < "$backup/database.dump"

docker compose run -T --rm --no-deps --entrypoint tar server \
    -C /paperclip -xpf - < "$backup/data.tar"
