#!/bin/sh
set -eu

if [ "$#" -ne 2 ]; then
    echo "Usage: sh verify-tls.sh CERTIFICATE_FILE CA_FILE" >&2
    exit 2
fi

certificate=$1
ca=$2
work=$(mktemp -d)
trap 'rm -f -- "$work/leaf.pem" "$work/intermediates.pem"; rmdir -- "$work"' EXIT

# Nginx files can contain the leaf followed by any intermediate certificates.
awk -v leaf="$work/leaf.pem" -v intermediates="$work/intermediates.pem" '
    { sub(/\r$/, "") }
    /^-----BEGIN CERTIFICATE-----$/ { certificate++; in_pem=1 }
    in_pem { print > (certificate == 1 ? leaf : intermediates) }
    /^-----END CERTIFICATE-----$/ { in_pem=0 }
    END { if (certificate == 0 || in_pem) exit 1 }
' "$certificate"

set -- -x509_strict -purpose sslserver -verify_ip 192.168.5.2 -CAfile "$ca"
if [ -s "$work/intermediates.pem" ]; then
    set -- "$@" -untrusted "$work/intermediates.pem"
fi
openssl verify "$@" "$work/leaf.pem"
