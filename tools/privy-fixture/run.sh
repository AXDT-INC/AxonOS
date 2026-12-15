#!/bin/sh
set -eu
cd "$(dirname "$0")"
case "${1:-pilot}" in
    public|pilot) export AXON_VAULT_ACCESS_MODE="${1:-pilot}" ;;
    *) exit 2 ;;
esac
case "${AXON_FIXTURE_GATE_IMAGE:-}" in
    axonos|axonos:latest) echo "Choose a separate test image" >&2; exit 1 ;;
esac
dir=$(mktemp -d)
project="axon-privy-fixture-$$"
compose() {
    docker compose --env-file /dev/null --project-name "$project" -f compose.yaml "$@"
}
cleanup() {
    compose down --volumes
    rm -f "$dir/account.js"
    rmdir "$dir"
}
trap cleanup EXIT
compose run --rm --no-deps -T bundle > "$dir/account.js"
test -s "$dir/account.js"
compose up -d --wait pg chromium
compose run --rm --no-deps -T gate < "$dir/account.js"
