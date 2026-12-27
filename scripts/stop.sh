#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
stack=(-f docker-compose.yml -f compose.override.yaml -f compose.postgres.yaml)
if [[ -f .env ]] && grep -q '^AETHERSWAP_MANAGED_DIR=' .env; then
  exec docker compose "${stack[@]}" -f deploy/console.compose.yaml -f deploy/managed.compose.yaml stop aetherswap-inventory aetherswap aetherswap-gateway
fi
if [[ -f .env ]] && grep -q '^AETHERSWAP_CONSOLE_DIR=' .env; then
  exec docker compose "${stack[@]}" -f deploy/console.compose.yaml stop aetherswap aetherswap-gateway
fi
exec docker compose "${stack[@]}" down
