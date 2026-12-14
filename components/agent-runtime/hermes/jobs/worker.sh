#!/bin/sh
set -eu
# Hermes rebuilds supplementary groups when it drops root. Docker group_add
# alone would disappear; give the image's hermes account the queue group.
if ! getent group 11000 >/dev/null; then
    groupadd -g 11000 campo-jobs
fi
usermod -aG "$(getent group 11000 | cut -d: -f1)" hermes
exec /opt/hermes/docker/entrypoint-dispatch.sh "$@"
