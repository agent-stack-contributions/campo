#!/bin/sh
# Exercise a configured Nexus instance whose operator has accepted the license.
set -eu

if [ "$#" -ne 3 ]; then
    echo "Usage: sh recipes/package-repository/check.sh SITE_FILE PACKAGE_PORT CA_FILE" >&2
    exit 2
fi
recipe=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
site=$1
port=$2
ca=$3
host=192.168.5.2

apply() {
    ansible-playbook -i 'package_repository,' -c local "$recipe/deploy.yml" \
        -e "@$site" -e "package_upstream=$1"
}

expect() {
    status=$1
    method=$2
    path=$3
    actual=$(curl -sS --max-time 30 --cacert "$ca" \
        --connect-to "$host:$port:127.0.0.1:$port" -X "$method" \
        -o /dev/null -w '%{http_code}' "https://$host:$port$path")
    printf '%s %s: %s\n' "$method" "$path" "$actual"
    test "$actual" = "$status"
}

trap 'apply read-through' EXIT
apply read-through
npm=/repository/campo-npm
pypi=/repository/campo-pypi
expect 404 GET /service/rest/v1/security/anonymous
expect 404 GET /
expect 403 POST "$npm/is-number"
expect 200 GET "$npm/is-number"
expect 200 GET "$pypi/simple/packaging/"
expect 200 GET "$npm/is-number/-/is-number-7.0.0.tgz"
expect 200 GET "$pypi/packages/packaging/24.2/packaging-24.2-py3-none-any.whl"
apply cache-only
expect 200 GET "$npm/is-number/-/is-number-7.0.0.tgz"
expect 200 GET "$pypi/packages/packaging/24.2/packaging-24.2-py3-none-any.whl"
expect 404 GET "$npm/string-width-cjs"
expect 404 GET "$pypi/simple/rfc3339-validator/"
