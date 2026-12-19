#!/usr/bin/env bash
# Build the image, seed the config volume, start the mesh, then run the
# smoke check. Safe to re-run: the seed volume is only populated once per
# `down.sh -v`, and validators resume from their data volumes.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

# Podman is preferred: it is the tested runtime and needs no docker daemon.
# `podman compose` delegates to whatever compose provider is installed
# (podman-compose or docker-compose) against the podman socket. Docker
# compose remains as a fallback for hosts where docker is the only runtime;
# set COMPOSE="..." to force a runner.
if [ -n "${COMPOSE:-}" ]; then
    :
elif command -v podman >/dev/null 2>&1 && podman compose version >/dev/null 2>&1; then
    COMPOSE="podman compose"
elif docker compose version >/dev/null 2>&1; then
    COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE="docker-compose"
else
    echo "up.sh: need 'podman compose', 'docker compose', or 'docker-compose' on PATH (or set COMPOSE=...)" >&2
    exit 1
fi
echo "compose runner: $COMPOSE"

$COMPOSE up -d --build

echo
echo "mesh starting — validators need ~1-3 min to boot and elect a proposer."
echo "watch progress:  $COMPOSE logs -f"
echo "smoke check:     ./check.sh"
./check.sh
