#!/usr/bin/env bash
# Provision the local-testnet validator image rootfs. Runs INSIDE the
# template container via `incus exec ... bash /root/provision.sh`, after
# up.sh has attached the nic (egress for apt/git) and the shared config
# volume. Env knobs come from `incus exec --env`:
#   AITBC_REPO_URL        git remote (default the public GitHub mirror)
#   AITBC_REF             branch, tag, or commit sha (default main)
#   AITBC_PROVISION_ROOT  prefix for every absolute path written (test seam;
#                         unset in production -> real /opt, /etc, /var)
set -euo pipefail

AITBC_REPO_URL=${AITBC_REPO_URL:-https://github.com/oib/AITBC.git}
AITBC_REF=${AITBC_REF:-main}

ROOT=${AITBC_PROVISION_ROOT:-}
OPT_DIR=${ROOT}/opt/aitbc
UNIT_DIR=${ROOT}/etc/systemd/system
APT_LISTS=${ROOT}/var/lib/apt/lists

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
    python3 \
    python3-venv \
    python3-pip \
    git \
    curl \
    ca-certificates \
    redis-server \
    sqlite3
rm -rf "${APT_LISTS}"/*

# requirements.txt pins every dependency to the interpreter the repo was
# locked against (python_full_version == "3.13.5" markers throughout), so a
# base image shipping a different 3.13.x fails here loudly instead of
# silently installing an empty dependency set.
python3 -c 'import sys; v = sys.version_info; assert (v.major, v.minor, v.micro) == (3, 13, 5), f"AITBC requires Python 3.13.5, got {v.major}.{v.minor}.{v.micro}"'

# The repo is cloned inside the instance rather than copied from the host:
# the checkout is ~2 GB, and cloning means the mesh always runs the
# published tree at AITBC_REF — the same code a fresh cloner gets.
# rm -rf first: a previous run may have died between `remote add` and the
# trailing `rm -rf .git`, leaving a repo whose `origin` then rejects
# re-adding ("remote origin already exists") — and a plain re-run over an
# existing tree also fails checkout on untracked files. Runtime state
# lives in /var/lib/aitbc and the config volume, never under the checkout,
# so wiping it is safe and makes every run start from the same clean slate.
# Separate commands, not an && chain: a mid-chain fetch failure is exempt
# from `set -e` and would only surface later at pip.
rm -rf "${OPT_DIR}"
git init "${OPT_DIR}"
git -C "${OPT_DIR}" remote add origin "${AITBC_REPO_URL}"
git -C "${OPT_DIR}" fetch --depth 1 origin "${AITBC_REF}"
git -C "${OPT_DIR}" checkout FETCH_HEAD
rm -rf "${OPT_DIR}/.git"

# requirements.txt references ./packages/... path deps relative to the repo
# root, so pip must run from there.
cd "${OPT_DIR}"
python3 -m venv "${OPT_DIR}/venv" \
    && "${OPT_DIR}/venv/bin/pip" install --no-cache-dir --upgrade pip \
    && "${OPT_DIR}/venv/bin/pip" install --no-cache-dir -r requirements.txt

# Every instance boots the same per-node supervisor; the node name comes
# from the instance hostname (Incus sets it to the instance name).
mkdir -p "${UNIT_DIR}"
cat > "${UNIT_DIR}/aitbc-local-node.service" <<UNIT
[Unit]
Description=AITBC local testnet node (examples/local-testnet)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=${OPT_DIR}/examples/local-testnet/node-start.sh
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

systemctl enable aitbc-local-node.service

echo "provisioned: python $(python3 -V 2>&1) repo=${AITBC_REF@Q} (${AITBC_REPO_URL})"
