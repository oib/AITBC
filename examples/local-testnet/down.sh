#!/usr/bin/env bash
# Stop the mesh and delete every instance — chain state AND the throwaway
# key material (both live in the instance root disks and the shared config
# volume, which this removes). This is the only supported teardown; a
# "stopped" mesh still holds live-looking secrets on disk.
#
# The published image, bridge, project and storage volume container are
# kept for a fast re-up (like a compose image surviving `down`).
# `./down.sh --purge` removes those too.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

INCUS=${INCUS:-incus}
PROJECT=${INCUS_PROJECT:-aitbc-lt}
BRIDGE=${INCUS_BRIDGE:-aitbc-ltbr0}
POOL=${INCUS_POOL:-local}
IMAGE=${IMAGE_ALIAS:-aitbc-local-testnet}
VOLUME=aitbc-lt-config
TPL=aitbc-lt-tpl

ic() { "$INCUS" --project "$PROJECT" "$@"; }

for n in hub follower-1 follower-2 follower-3 "$TPL"; do
    ic info "$n" >/dev/null 2>&1 && ic delete "$n" --force && echo "deleted $n"
done

ic storage volume show "$POOL" "$VOLUME" >/dev/null 2>&1 && \
    ic storage volume delete "$POOL" "$VOLUME" && echo "deleted config volume $VOLUME"

if [ "${1:-}" = "--purge" ]; then
    ic image list --format csv | awk -F, '{print $1}' | grep -qx "$IMAGE" && \
        ic image delete "$IMAGE" && echo "deleted image $IMAGE"
    rm -f .image-ref
    "$INCUS" network delete "$BRIDGE" 2>/dev/null && echo "deleted bridge $BRIDGE" || true
    "$INCUS" project delete "$PROJECT" && echo "deleted project $PROJECT"
fi

echo "mesh stopped; all instances and the config volume (chain state + keys) removed."
