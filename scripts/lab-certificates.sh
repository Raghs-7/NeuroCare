#!/usr/bin/env bash
# Only for the isolated, synthetic single-node lab. Never overwrite existing keys.
set -euo pipefail
umask 077
case ${1:-} in kafka|redis) service=$1 ;; *) echo "Choose kafka or redis." >&2; exit 2 ;; esac
target=(kubectl --context "${OPD_CONTEXT:?Specify a dedicated K3s context}" -n opd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
openssl rand -hex 32 | tr -d '\n' > password
openssl req -x509 -newkey rsa:3072 -nodes -days 90 -subj "/CN=$service" \
    -addext "subjectAltName=DNS:$service" -keyout server.key -out ca.crt
if [[ $service == kafka ]]; then
    openssl pkcs12 -export -inkey server.key -in ca.crt -out server.p12 -passout file:password
    key=server.p12
else
    key=server.key
fi
"${target[@]}" create secret generic "opd-$service" --from-file=password --from-file=ca.crt --from-file="$key"
