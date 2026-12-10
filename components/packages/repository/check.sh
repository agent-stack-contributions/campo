#!/bin/sh
# Exercise a configured Nexus instance whose operator has accepted the license.
set -eu

if [ "$#" -ne 3 ]; then
    echo "Usage: sh components/packages/repository/check.sh MODE PACKAGE_PORT CA_FILE" >&2
    exit 2
fi
mode=$1
port=$2
ca=$3
host=192.168.5.2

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

npm=/repository/campo-npm
pypi=/repository/campo-pypi
case $mode in
    read-through)
        expect 404 GET /service/rest/v1/security/anonymous
        expect 404 GET /
        expect 403 POST "$npm/is-number"
        expect 200 GET "$npm/is-number"
        expect 200 GET "$pypi/simple/packaging/"
        ;;
    cache-only)
        expect 404 GET "$npm/string-width-cjs"
        expect 404 GET "$pypi/simple/rfc3339-validator/"
        ;;
    *)
        echo "Mode must be read-through or cache-only." >&2
        exit 2
        ;;
esac
expect 200 GET "$npm/is-number/-/is-number-7.0.0.tgz"
expect 200 GET "$pypi/packages/packaging/24.2/packaging-24.2-py3-none-any.whl"
