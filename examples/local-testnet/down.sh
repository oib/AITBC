#!/usr/bin/env bash
# Stop the mesh and delete every volume — chain state AND the throwaway key
# material in the config volume. This is the only supported teardown; a
# "stopped" mesh still holds live-looking secrets on disk.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

if docker compose version >/dev/null 2>&1; then
    COMPOSE="docker compose"
elif podman compose version >/dev/null 2>&1; then
    COMPOSE="podman compose"
elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE="docker-compose"
else
    echo "down.sh: need 'docker compose', 'podman compose', or 'docker-compose' on PATH" >&2
    exit 1
fi

$COMPOSE down -v --remove-orphans
echo "mesh stopped; all volumes (chain state + keys) removed."
