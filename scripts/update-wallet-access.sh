#!/usr/bin/env bash
# Operator entry point. Never echo resolved configuration.
set +x
set +v
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")/.."
exec python3 -B scripts/update_wallet_access.py "$@"
