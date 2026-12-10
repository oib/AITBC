#!/bin/bash
# Install AITBC Python dependencies from poetry.lock based on a hardware/profile.
# Mirrors the profile names used by setup.sh / update.sh.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
POETRY_VENV="$REPO_ROOT/venv-poetry"
POETRY="$POETRY_VENV/bin/poetry"
PROFILE="${1:-hub}"

RED='\033[0;31m'
YELLOW='\033[1;33m'
NC='\033[0m'

# shellcheck disable=SC1091
source "$REPO_ROOT/venv/bin/activate"

cd "$REPO_ROOT"

# Load the agent follow-up helper; record failures so the parent script/agent can investigate.
__install_agent_followup_path="$REPO_ROOT/scripts/utils/agent_followup.sh"
if [ -f "$__install_agent_followup_path" ]; then
    # shellcheck disable=SC1090
    source "$__install_agent_followup_path"
    agent_followup_init

    __install_warning() {
        agent_record_warning "$*"
        echo -e "${YELLOW}[WARNING]${NC} $*" >&2
    }
    __install_error() {
        agent_record_error "$*"
        agent_print_followup
        echo -e "${RED}[ERROR]${NC} $*" >&2
        exit 1
    }
    warning() { __install_warning "$@"; }
    error()   { __install_error "$@"; }

    __install_err_trap() {
        local exit_code=$?
        # Do not record a generic error if the script already exited intentionally.
        # EXIT trap will take care of printing.
        if [ -n "${AITBC_AGENT_FOLLOWUP_PRINTED:-}" ]; then
            return
        fi
        agent_record_error "install-profiles.sh command failed: $BASH_COMMAND (exit $exit_code)"
    }
    trap '__install_err_trap' ERR
    trap 'agent_print_followup' EXIT
fi

case "$PROFILE" in
    provider-gpu|gpu)
        EXTRAS="gpu ml security observability sqlcipher"
        ;;
    ai|ml)
        EXTRAS="ml security observability sqlcipher"
        ;;
    fhe)
        EXTRAS="fhe security observability sqlcipher"
        ;;
    hub)
        EXTRAS="search security observability sqlcipher"
        ;;
    customer-no-gpu|server-no-gpu|default)
        EXTRAS="security observability sqlcipher"
        ;;
    *)
        warning "Unknown profile '$PROFILE', falling back to base dependencies"
        EXTRAS="security observability sqlcipher"
        ;;
esac

# Additional extras beyond the profile default can still be appended via
# AITBC_EXTRA_EXTRAS="search" if a non-hub node needs meilisearch.
if [ -n "${AITBC_EXTRA_EXTRAS:-}" ]; then
    EXTRAS="${EXTRAS}${EXTRAS:+ }${AITBC_EXTRA_EXTRAS}"
fi

# aitbc-whisper is an opt-in shop service (never auto-enabled by setup.sh):
# add its dep extra only when this node actually runs it — signalled by the
# service env file or an enabled unit — so the ctranslate2/onnxruntime
# stack does not land on every follower (#3772).
if [ -f /etc/aitbc/aitbc-whisper.env ] || systemctl is-enabled aitbc-whisper >/dev/null 2>&1; then
    EXTRAS="${EXTRAS}${EXTRAS:+ }whisper"
fi

# Ensure a Poetry >=2.4.1 venv exists. If the venv is stale (e.g. created by
# an older setup.sh with Poetry 1.8.x), re-run pip install --upgrade so
# pyproject.toml's [project] / package-mode metadata is understood.
if [ ! -x "$POETRY" ]; then
    echo "Bootstrapping Poetry into $POETRY_VENV ..."
    python3 -m venv "$POETRY_VENV"
fi
"$POETRY_VENV/bin/pip" install -q --upgrade "poetry>=2.4.1,<3" poetry-plugin-export
POETRY="$POETRY_VENV/bin/poetry"

mkdir -p "$REPO_ROOT/.requirements"
REQ_FILE="$REPO_ROOT/.requirements/requirements-$PROFILE.txt"

if [ -n "$EXTRAS" ]; then
    "$POETRY" export --only main --extras "$EXTRAS" --without-hashes -o "$REQ_FILE" || {
        error "poetry export --extras '$EXTRAS' failed (profile: $PROFILE)"
    }
else
    "$POETRY" export --only main --without-hashes -o "$REQ_FILE" || {
        error "poetry export failed (profile: $PROFILE)"
    }
fi

# Toolchain pins (pip/setuptools/wheel) leak into the lockfile through
# transitive dev deps like pip-api, and installing them would downgrade the
# very toolchain doing the installing -- update.sh upgrades pip, then this
# would pin it straight back. The toolchain floats; the lockfile pins libs.
TOOLCHAIN_FILTER='^(pip|setuptools|wheel)[[:space:]]*(==|[<>=!~])'
# aitbc-shared declares the real repo-root `aitbc` dependency. Poetry export
# never emits the root project itself, so add it as an editable candidate in
# the same pip resolver run; without this a fresh venv has no candidate for
# `aitbc>=0.30.0` and resolution fails atomically (#4542). Use the absolute
# repo path here: this generated file lives under .requirements/, while `-e .`
# would depend on pip's caller-cwd relative-path behaviour. The root's own
# metadata references path deps as ordinary direct URLs, so strip pip's
# editable marker from those lines too — editable and non-editable direct
# requirements for the same package conflict in one resolver run.
{ printf '%s\n' "-e $REPO_ROOT"
  grep -vE "$TOOLCHAIN_FILTER" "$REQ_FILE" \
    | sed "s|-e file://$REPO_ROOT/|$REPO_ROOT/|g"; } > "$REQ_FILE.filtered"
pip install -r "$REQ_FILE.filtered" || {
    error "pip install -r '$REQ_FILE' failed"
}

# ---------------------------------------------------------------------------
# Dependency tiers.
#
# The export above is `--only main`, so for a long time nothing on this path
# installed a test runner. That is not drift -- it is what this script does --
# and it collided with pyproject's addopts, which unconditionally pass
# --reruns (pytest-rerunfailures). Result: profile-installed nodes could not
# run pytest at all; collection aborted with "unrecognized arguments". Every
# profile-installed node was in that state.
#
#   test tier -- every node. Small, and a node that cannot run its own tests
#                cannot be verified after a deploy.
#   dev  tier -- the IDE host and the designated dev nodes only. mypy, ruff,
#                pre-commit, bandit, pip-audit, ipython, types-*.
#                Which hosts are dev nodes is deployment-specific -- see docs/deployment/fleet-roles.md.
#
# Versions for the test tier come from requirements-dev.txt used as a
# constraints file, so both tiers stay pinned to the same poetry.lock export.
# ---------------------------------------------------------------------------

if [ -f "$REPO_ROOT/requirements-test.txt" ]; then
    echo "Installing test tier (every node)..."
    constraint_args=()
    if [ -f "$REPO_ROOT/requirements-dev.txt" ]; then
        # Not usable as constraints verbatim -- the export carries extras
        # (coverage[toml]) and pip rejects those in a constraints file.
        TEST_CONSTRAINTS="$(mktemp)"
        # One EXIT trap: clean the temp file AND still print the agent
        # follow-up (a bare rm-only trap here used to replace it).
        trap 'rm -f "$TEST_CONSTRAINTS"; declare -F agent_print_followup >/dev/null && agent_print_followup || true' EXIT
        "$REPO_ROOT/scripts/utils/dev-constraints.sh" > "$TEST_CONSTRAINTS" || {
            error "failed to build constraints from requirements-dev.txt"
        }
        constraint_args=(-c "$TEST_CONSTRAINTS")
    fi
    pip install -r "$REPO_ROOT/requirements-test.txt" "${constraint_args[@]}" || {
        error "pip install -r requirements-test.txt failed"
    }
fi

# Whether this host is a dev node is a property of its configuration, not its
# name or its hardware profile -- node2 is a dev node AND a GPU follower running
# 18 services, so the two axes have to compose rather than being alternative
# profile names.
IS_DEV_NODE=0
[ "${AITBC_DEV_NODE:-0}" = "1" ] && IS_DEV_NODE=1
[ -f /etc/aitbc/dev-node ] && IS_DEV_NODE=1
if [ -f /etc/aitbc/blockchain.env ] && grep -qE '^AITBC_DEV_NODE=1' /etc/aitbc/blockchain.env 2>/dev/null; then
    IS_DEV_NODE=1
fi

if [ "$IS_DEV_NODE" = "1" ]; then
    if [ -f "$REPO_ROOT/requirements-dev.txt" ]; then
        echo "Dev node: installing dev tier..."
        # Same toolchain filter as the profile install above: pip/setuptools/
        # wheel pins in the dev file must not downgrade the running toolchain.
        grep -vE "$TOOLCHAIN_FILTER" "$REPO_ROOT/requirements-dev.txt" > "$REPO_ROOT/.requirements/requirements-dev.filtered.txt"
        pip install -r "$REPO_ROOT/.requirements/requirements-dev.filtered.txt" || {
            error "pip install -r requirements-dev.txt failed"
        }
    else
        error "AITBC_DEV_NODE is set but requirements-dev.txt is missing"
    fi
else
    echo "Not a dev node: skipping dev tier (mypy/ruff/pre-commit/bandit/pip-audit)."
fi
