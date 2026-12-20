#!/usr/bin/env bash
# Bring up the local-testnet mesh on Incus: ensure project/bridge/profile,
# build the validator image once (provision.sh inside a template instance),
# seed the shared config volume, start the four validators, smoke check.
#
# Safe to re-run: the image is reused while AITBC_REF/AITBC_REPO_URL are
# unchanged, the seed is idempotent, and existing instances resume from
# their root disks. `down.sh` is the only reset.
#
# Knobs (env vars, all optional):
#   INCUS                incus binary path override   (default: incus — path only, no args;
#                                                        project selection is INCUS_PROJECT's job)
#   INCUS_PROJECT        incus project for the mesh        (default aitbc-lt)
#   INCUS_BRIDGE         dedicated bridge for the mesh     (default aitbc-ltbr0)
#   BRIDGE_SUBNET        bridge subnet cidr                (default 10.103.8.0/24)
#   INCUS_POOL           storage pool for root disks + the config volume (default local)
#   IMAGE_ALIAS          published image alias             (default aitbc-local-testnet)
#   CHAIN_ID             chain id baked into genesis/envs  (default aitbc-local-1)
#   AITBC_REF            git ref the image clones          (default main)
#   AITBC_REPO_URL       git remote                        (default public GitHub mirror)
#   *_RPC_PORT           host ports for check.sh           (defaults 8202-8205)
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

INCUS=${INCUS:-incus}
PROJECT=${INCUS_PROJECT:-aitbc-lt}
BRIDGE=${INCUS_BRIDGE:-aitbc-ltbr0}
SUBNET=${BRIDGE_SUBNET:-10.103.8.0/24}
POOL=${INCUS_POOL:-local}
IMAGE=${IMAGE_ALIAS:-aitbc-local-testnet}
TPL=aitbc-lt-tpl
VOLUME=aitbc-lt-config
AITBC_REPO_URL=${AITBC_REPO_URL:-https://github.com/oib/AITBC.git}
AITBC_REF=${AITBC_REF:-main}
CHAIN_ID=${CHAIN_ID:-aitbc-local-1}
STAMP=.image-ref

NODES=(hub follower-1 follower-2 follower-3)
# Derive the dotted prefix from BRIDGE_SUBNET (10.103.8.0/24 -> 10.103.8)
# so a subnet override moves every static IP with it.
NET=${SUBNET%/*}; NET=${NET%.*}
declare -A IP=(
    [hub]=$NET.113
    [follower-1]=$NET.37
    [follower-2]=$NET.79
    [follower-3]=$NET.99
)
declare -A RPORT=(
    [hub]=${HUB_RPC_PORT:-8202}
    [follower-1]=${FOLLOWER_1_RPC_PORT:-8203}
    [follower-2]=${FOLLOWER_2_RPC_PORT:-8204}
    [follower-3]=${FOLLOWER_3_RPC_PORT:-8205}
)

ic() { "$INCUS" --project "$PROJECT" "$@"; }

# --- prerequisites -------------------------------------------------------

if ! "$INCUS" list --project "$PROJECT" >/dev/null 2>&1; then
    echo "up.sh: '$INCUS' cannot reach an Incus server (are you in the incus group / is the daemon up?)" >&2
    exit 1
fi

"$INCUS" project show "$PROJECT" >/dev/null 2>&1 || "$INCUS" project create "$PROJECT"
"$INCUS" network show "$BRIDGE" >/dev/null 2>&1 || \
    "$INCUS" network create "$BRIDGE" "ipv4.address=$NET.1/24" ipv4.nat=true

# Project-scoped default profile: root disk on the pool, nic added per
# instance (static IPs on the dedicated bridge). `project create` already
# makes an empty default profile — ensure the root disk exists either way.
ic profile show default >/dev/null 2>&1 || ic profile create default
ic profile device list default | grep -qx root || \
    ic profile device add default root disk pool="$POOL" path=/

ic storage volume show "$POOL" "$VOLUME" >/dev/null 2>&1 || \
    ic storage volume create "$POOL" "$VOLUME"

# --- image ----------------------------------------------------------------

want_ref="$AITBC_REPO_URL $AITBC_REF"
image_ready() {
    [ -f "$STAMP" ] && [ "$(cat "$STAMP")" = "$want_ref" ] && \
        ic image list --format csv | awk -F, '{print $1}' | grep -qx "$IMAGE"
}

wait_exec() { # <instance> <seconds>
    local deadline=$(( $(date +%s) + $2 ))
    until ic exec "$1" -- true >/dev/null 2>&1; do
        [ "$(date +%s)" -lt "$deadline" ] || { echo "up.sh: $1 never answered incus exec" >&2; return 1; }
        sleep 3
    done
}

if image_ready; then
    echo "image $IMAGE up to date ($AITBC_REF)"
else
    echo "building validator image from $AITBC_REPO_URL @ $AITBC_REF ..."
    ic info "$TPL" >/dev/null 2>&1 && ic delete "$TPL" --force
    ic init images:debian/13 "$TPL"
    ic config device add "$TPL" eth0 nic name=eth0 network="$BRIDGE" ipv4.address="$NET.250"
    ic config device add "$TPL" config disk source="$VOLUME" pool="$POOL" path=/etc/aitbc-local
    ic start "$TPL"
    wait_exec "$TPL" 180

    echo "provisioning (apt + repo clone + venv — several minutes) ..."
    ic exec --env AITBC_REPO_URL="$AITBC_REPO_URL" --env AITBC_REF="$AITBC_REF" "$TPL" \
        -- bash -c 'cat > /root/provision.sh' < provision.sh
    ic exec --env AITBC_REPO_URL="$AITBC_REPO_URL" --env AITBC_REF="$AITBC_REF" "$TPL" \
        -- bash /root/provision.sh

    # Seed BEFORE publishing/starting validators: seed.py is idempotent and
    # writes only into the shared volume (never the image rootfs), so the
    # published image carries no key material.
    echo "seeding config volume (idempotent — skips when already seeded) ..."
    ic exec --env CHAIN_ID="$CHAIN_ID" --env AITBC_EXAMPLE_ENVDIR=/etc/aitbc-local "$TPL" \
        -- /opt/aitbc/venv/bin/python /opt/aitbc/examples/local-testnet/seed.py

    # Incus refuses to publish a running instance; the template is deleted
    # two lines later, so a plain stop beats publish --force (which would
    # needlessly restart it first).
    # --reuse: a rebuild replaces the previous image under the same alias;
    # without it `publish` dies on "Aliases already exists" once any image
    # carries $IMAGE (i.e. every rebuild after the first).
    ic stop "$TPL"
    ic publish "$TPL" --alias "$IMAGE" --reuse
    ic delete "$TPL" --force
    echo "$want_ref" > "$STAMP"
fi

# --- instances ------------------------------------------------------------

for n in "${NODES[@]}"; do
    if ic info "$n" >/dev/null 2>&1; then
        state=$(ic list "$n" --format csv --columns s | tail -1)
        if [ "$state" != "RUNNING" ]; then
            echo "starting existing instance $n"
            ic start "$n"
        fi
        continue
    fi
    echo "creating instance $n (${IP[$n]}, rpc 127.0.0.1:${RPORT[$n]})"
    ic init "$IMAGE" "$n"
    ic config device add "$n" eth0 nic name=eth0 network="$BRIDGE" ipv4.address="${IP[$n]}"
    # proxy dials `connect` from the host netns: the target must be the
    # instance's bridge IP, not 127.0.0.1 (that would hairpin to the host).
    ic config device add "$n" rpc proxy listen="tcp:127.0.0.1:${RPORT[$n]}" connect="tcp:${IP[$n]}:8202"
    ic config device add "$n" config disk source="$VOLUME" pool="$POOL" path=/etc/aitbc-local
    ic start "$n"
done

# Seed through the hub instance on the reuse path (build path already seeded
# inside the template). Idempotent either way. Validators that booted before
# the seed landed restart-loop on the missing genesis and recover on their
# own (Restart=always in aitbc-local-node.service).
wait_exec hub 120
ic exec --env CHAIN_ID="$CHAIN_ID" --env AITBC_EXAMPLE_ENVDIR=/etc/aitbc-local hub \
    -- /opt/aitbc/venv/bin/python /opt/aitbc/examples/local-testnet/seed.py

echo
echo "mesh starting — validators need ~1-3 min to boot and elect a proposer."
echo "watch progress:  $INCUS --project $PROJECT exec hub -- journalctl -u aitbc-local-node -f"
echo "smoke check:     ./check.sh"
./check.sh
