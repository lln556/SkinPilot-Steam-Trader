#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
stack=(-f docker-compose.yml -f compose.override.yaml -f compose.postgres.yaml)
if [[ -f .env ]] && grep -q '^AETHERSWAP_MANAGED_DIR=' .env; then
  exec docker compose "${stack[@]}" -f deploy/console.compose.yaml -f deploy/managed.compose.yaml up -d --no-build --pull never --no-recreate
fi
if [[ -f .env ]] && grep -q '^AETHERSWAP_CONSOLE_DIR=' .env; then
  # Keep the existing database intact; never silently boot the business image.
  exec docker compose "${stack[@]}" -f deploy/console.compose.yaml up -d --no-build --pull never --no-recreate
fi
exec docker compose "${stack[@]}" up -d
