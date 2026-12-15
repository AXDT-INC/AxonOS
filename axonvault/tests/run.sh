#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
fixture=$(mktemp -d)
project="axonvault-check-$(date +%s)-$$"
export AXON_VAULT_CONFIG_DIR="$fixture" AXON_VAULT_ORIGIN=https://app.axonos.test:8443
export AXON_VAULT_DOMAIN=app.axonos.test:8443 AXON_SNAPSHOT_DAYS=7 AXON_RECEIPT_DAYS=3
pilot_overlay=
unset AXON_VAULT_ACCESS_MODE
case "${1:-}" in
    pilot) pilot_overlay=tests/pilot.yaml ;;
    public) pilot_overlay=tests/pilot.yaml; export AXON_VAULT_ACCESS_MODE=public ;;
    "") ;;
    *) exit 2 ;;
esac
compose() { docker compose --env-file /dev/null -p "$project" -f compose.yaml -f tests/compose.yaml ${pilot_overlay:+-f "$pilot_overlay"} "$@"; }
cleanup() {
    compose down --volumes --remove-orphans --rmi local
    rm -rf -- "$fixture"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
python3 tests/make-fixture.py "$fixture"
if [ -n "$pilot_overlay" ]; then
    export AXON_TEST_UID="$(id -u)" AXON_TEST_GID="$(id -g)"
    mkdir -m 755 "$fixture/pilot"
    mkdir -m 700 "$fixture/client"
    printf '[]\n' > "$fixture/pilot/subjects.json"
    chmod 444 "$fixture/pilot/subjects.json"
    compose up --build -d --wait public-proxy
    if [ "${1:-}" = public ]; then
        compose run --rm --no-deps -T --entrypoint /usr/bin/python3 acceptance -B /tests/acceptance.py
        compose run --rm --no-deps -T --entrypoint /usr/bin/python3 acceptance -B /tests/public_access.py public
        export AXON_VAULT_ACCESS_MODE=pilot
        compose up -d --wait issuer vault edge
        # Nginx resolves its upstreams at startup.
        compose restart edge
        compose run --rm --no-deps -T --entrypoint /usr/bin/python3 acceptance -B /tests/public_access.py rollback
        exit
    fi
    compose run --rm --no-deps -T acceptance
    exit
fi
compose up --build -d --wait public-proxy chromium
compose run --rm --no-deps -T acceptance
compose run --rm --no-deps -T --entrypoint /usr/bin/python3 acceptance -B /tests/browser_approval.py
compose exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U gate -d gate < tests/session-scope.sql
echo "PASS restricted wallet lookup, current and grace expiry, reserved guest exclusion"
