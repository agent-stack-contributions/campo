#!/bin/sh
# Apply the backport without changing Paperclip's pinned checkout.
set -eu

source=$1
destination=$2
patch=$3
helper=paperclip-task.mjs
install -d -m 0755 "$destination"
work=$(mktemp -d "$destination/.stage.XXXXXX")
trap 'rm -rf "$work"' EXIT
cp "$source/packages/adapters/hermes/skills/paperclip-task-bridge/$helper" "$work/$helper"
GIT_CEILING_DIRECTORIES=$(cd "$destination" && pwd -P) git -C "$work" apply -p6 - < "$patch"
if cmp -s "$work/$helper" "$destination/$helper"; then
    exit 0
fi
chmod 0644 "$work/$helper"
mv -f "$work/$helper" "$destination/$helper"
printf '%s\n' updated
