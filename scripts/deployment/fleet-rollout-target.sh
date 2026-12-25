#!/bin/bash
# Resolve the fleet rollout pin: origin/main as of one fetch (#5303).
#
# Run once before a multi-host ff wave while main may still be moving.
# Export the printed full sha as AITBC_DEPLOY_SHA (or pass --at) on every
# host's update.sh so each checkout lands on exactly this commit.
#
# Usage:
#   export AITBC_DEPLOY_SHA="$(/opt/aitbc/scripts/deployment/fleet-rollout-target.sh)"
#   # or: fleet-rollout-target.sh --gitea
#
# Honors the same remote resolution as update.sh: AITBC_GIT_REMOTE,
# AITBC_GITEA_REMOTE, --gitea, --remote.
set -euo pipefail

AITBC_ROOT="${AITBC_ROOT:-/opt/aitbc}"
GIT_REMOTE="${AITBC_GIT_REMOTE:-origin}"

_GIT_UPDATE_GUARD="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/git-update-guard.sh"
# shellcheck source=git-update-guard.sh
. "$_GIT_UPDATE_GUARD"

while [ $# -gt 0 ]; do
    case "$1" in
        --remote) GIT_REMOTE="$2"; shift 2 ;;
        --gitea)
            if [ $# -gt 1 ] && [[ "$2" != --* ]]; then
                GIT_REMOTE="$2"
                shift 2
            else
                GIT_REMOTE=$(git -C "$AITBC_ROOT" remote get-url gitea 2>/dev/null || git -C "$AITBC_ROOT" remote get-url origin)
                shift
            fi
            ;;
        -h|--help)
            sed -n '3,12p' "$0"
            exit 0
            ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done

if [ ! -d "$AITBC_ROOT/.git" ]; then
    echo "fleet-rollout-target: no git checkout at $AITBC_ROOT" >&2
    exit 1
fi

effective_url=$(git -C "$AITBC_ROOT" remote get-url "$GIT_REMOTE" 2>/dev/null || printf '%s' "$GIT_REMOTE")
if ! aitbc_git_check_transport "$effective_url" "git remote '$GIT_REMOTE'"; then
    exit 1
fi

git -C "$AITBC_ROOT" fetch "$GIT_REMOTE" main
git -C "$AITBC_ROOT" rev-parse FETCH_HEAD
