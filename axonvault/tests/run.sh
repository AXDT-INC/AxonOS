#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
fixture=$(mktemp -d)
project="axonvault-check-$(date +%s)-$$"
export AXON_VAULT_CONFIG_DIR="$fixture" AXON_VAULT_ORIGIN=https://app.axonos.test:8443
export AXON_VAULT_DOMAIN=app.axonos.test:8443 AXON_SNAPSHOT_DAYS=7 AXON_RECEIPT_DAYS=3
compose() { docker compose --env-file /dev/null -p "$project" -f compose.yaml -f tests/compose.yaml "$@"; }
cleanup() {
    compose down --volumes --remove-orphans --rmi local
    rm -rf -- "$fixture"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
python3 tests/make-fixture.py "$fixture"
compose up --build -d --wait edge chromium
compose run --rm --no-deps -T acceptance
compose run --rm --no-deps -T --entrypoint /usr/bin/python3 acceptance -B /tests/browser_approval.py
compose exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U gate -d gate < tests/session-scope.sql
echo "PASS restricted wallet lookup, current and grace expiry, reserved guest exclusion"
