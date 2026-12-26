#!/bin/sh
set -eu
: "${TLS_CA_B64:?}" "${TLS_CRT_B64:?}" "${TLS_KEY_B64:?}"
directory=${1:-/tls}
umask 022
mkdir -p "$directory"
cd "$directory"
umask 077
echo "$TLS_CA_B64" | base64 -d > ca.crt
echo "$TLS_CRT_B64" | base64 -d > node.crt
echo "$TLS_KEY_B64" | base64 -d > node.key
cat node.crt node.key > node.pem
chmod 644 ca.crt node.crt
chmod 600 node.key node.pem
