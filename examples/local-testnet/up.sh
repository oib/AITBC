#!/usr/bin/env bash
# Build the image, seed the config volume, start the mesh, then run the
# smoke check. Safe to re-run: the seed volume is only populated once per
# `down.sh -v`, and validators resume from their data volumes.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

if docker compose version >/dev/null 2>&1; then
    COMPOSE="docker compose"
elif podman compose version >/dev/null 2>&1; then
    COMPOSE="podman compose"
elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE="docker-compose"
else
    echo "up.sh: need 'docker compose', 'podman compose', or 'docker-compose' on PATH" >&2
    exit 1
fi
echo "compose runner: $COMPOSE"

$COMPOSE up -d --build

echo
echo "mesh starting — validators need ~1-3 min to boot and elect a proposer."
echo "watch progress:  $COMPOSE logs -f"
echo "smoke check:     ./check.sh"
./check.sh
