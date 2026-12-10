#!/bin/sh
# Supply the running vault container name. Only its image ID is read.
set -eu
cd "$(dirname "$0")"
image=$(docker inspect --type container --format '{{.Image}}' "${1:?supply the deployed vault container name}")
case "$image" in sha256:*) ;; *) exit 1 ;; esac
work=$(mktemp -d)
project="axonvault-restore-drill-$$"
compose() { docker compose --env-file /dev/null -p "$project" -f "$work/compose.yaml" "$@"; }
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/keys"
python3 make-fixture.py "$work/keys"
cp "$work/keys/issuer/signing.pem" "$work/keys/vault/"
cp "$work/keys/ca.pem" "$work/keys/vault/"
chmod 444 "$work/keys/vault/ca.pem" "$work/keys/vault/signing.pem"
cp restore-drill.mjs "$work/drill.mjs"
chmod 444 "$work/drill.mjs"
cat > "$work/compose.yaml" <<YAML
services:
  drill:
    image: "$image"
    pull_policy: never
    network_mode: none
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    command: ["node", "/drill.mjs"]
    volumes:
      - ./keys/vault:/fixture:ro
      - ./drill.mjs:/drill.mjs:ro
    tmpfs:
      - /records:uid=1000,gid=1000,mode=0700
      - /backups:uid=1000,gid=1000,mode=0700
      - /witness:uid=1000,gid=1000,mode=0700
    environment:
      AXON_LISTEN: 127.0.0.1
      AXON_SERVICE_MODE: secure
      AXON_DOMAIN: drill.invalid
      AXON_RECIPIENT: synthetic-test
      AXON_OIDC_ISSUER: https://drill.invalid
      AXON_OIDC_CLIENT_ID: synthetic-native
      AXON_OIDC_AUDIENCE: urn:synthetic:private-sync
      AXON_OIDC_JWKS: /fixture/jwks.json
      AXON_TLS_CERT: /fixture/tls.pem
      AXON_TLS_KEY: /fixture/tls.key
YAML
echo "Disposable backup/restore drill on $image"
compose run --rm --no-deps -T drill
