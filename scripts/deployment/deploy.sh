#!/bin/bash

# AITBC Systemd Deployment Script
# One-command setup for AITBC services using systemd
# This script handles automated deployment of AITBC services on Linux servers

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/../utils/deploy_common.sh"
# #4094 (DEPLOY-FETCH-UNSIGNED-HTTP-1): plaintext-http refusal + commit
# signature verification for the clone/pull paths below.
# shellcheck disable=SC1091
source "$SCRIPT_DIR/git-update-guard.sh"

# Configuration
REPO_ROOT="${REPO_ROOT:-/opt/aitbc}"
VENV_DIR="$REPO_ROOT/venv"
PYTHON_VERSION="3.13"
# Backups live outside the repo: under $REPO_ROOT/.backup the `cp -r` below
# copied the repo into its own subdirectory, and rollback then looked for a
# file (-type f) that the dir-named backups never matched. Deliberately NOT
# /var/backups/aitbc — that is aitbc-backup.service's retention-managed tree.
BACKUP_DIR="${AITBC_DEPLOY_BACKUP_DIR:-/var/backups/aitbc-deploy}"

# #3115 (the #892 genus): every path this script writes must be relocatable
# so pins/tests can run it against scratch dirs and never touch live state.
AITBC_ETC_DIR="${AITBC_ETC_DIR:-/etc/aitbc}"
AITBC_SECRETS_DIR="${AITBC_SECRETS_DIR:-/run/aitbc/secrets}"

# Check prerequisites
check_prerequisites() {
    log "Checking system prerequisites..."

    check_root

    # Check Linux distribution
    if [[ ! -f /etc/os-release ]]; then
        error "Cannot detect Linux distribution"
    fi
    # shellcheck disable=SC1091
    source /etc/os-release
    log "Detected OS: $PRETTY_NAME"

    # Check Python version
    require_command python3

    PYTHON_VER=$(python3 --version | awk '{print $2}')
    log "Python version: $PYTHON_VER"
    require_min_version "$PYTHON_VER" "$PYTHON_VERSION" "Python"

    # Check systemd
    require_command systemctl

    # Check required system tools
    require_commands git curl jq

    success "Prerequisites check passed"
}

# Install system dependencies
install_dependencies() {
    log "Installing system dependencies..."

    if [[ "$ID" == "ubuntu" ]] || [[ "$ID" == "debian" ]]; then
        apt-get update
        apt-get install -y \
            python3-venv \
            python3-dev \
            build-essential \
            libssl-dev \
            libffi-dev \
            postgresql \
            postgresql-contrib \
            redis-server \
            nginx \
            jq \
            curl \
            git
    elif [[ "$ID" == "centos" ]] || [[ "$ID" == "rhel" ]] || [[ "$ID" == "fedora" ]]; then
        dnf install -y \
            python3-venv \
            python3-devel \
            gcc \
            openssl-devel \
            libffi-devel \
            postgresql-server \
            postgresql-contrib \
            redis \
            nginx \
            jq \
            curl \
            git
    else
        warning "Unsupported distribution. Please install dependencies manually"
        return 0
    fi

    success "System dependencies installed"
}

# Setup repository
setup_repository() {
    log "Setting up repository..."

    # Create backup of existing deployment
    if [[ -d "$REPO_ROOT" ]]; then
        log "Creating backup of existing deployment..."
        BACKUP_TIMESTAMP=$(date +%Y%m%d_%H%M%S)
        BACKUP_PATH="$BACKUP_DIR/backup_$BACKUP_TIMESTAMP"
        mkdir -p "$BACKUP_DIR"
        cp -r "$REPO_ROOT" "$BACKUP_PATH" || error "Backup failed — refusing to deploy without a rollback path"
        log "Backup created at: $BACKUP_PATH"
    fi

    # Clone or update repository
    if [[ -d "$REPO_ROOT/.git" ]]; then
        log "Updating existing repository..."
        cd "$REPO_ROOT"
        local_origin_url="$(git remote get-url origin 2>/dev/null || true)"
        if [ -n "$local_origin_url" ] && ! aitbc_git_check_transport "$local_origin_url" "origin remote"; then
            error "origin remote uses plaintext http — set AITBC_ALLOW_INSECURE_HTTP=1 to override"
        fi
        local local_prev_head
        local_prev_head=$(git rev-parse HEAD)
        git fetch origin || warning "Git fetch failed, continuing with existing code"
        local local_upstream
        local_upstream=$(git rev-parse --abbrev-ref '@{u}' 2>/dev/null || echo "origin/main")
        aitbc_git_verify_range "$REPO_ROOT" "$local_prev_head" "$local_upstream" "deploy.sh update" || \
            error "incoming commits failed signature verification (AITBC_UPDATE_SIGVERIFY=require)"
        git merge --ff-only "$local_upstream" || warning "Git merge failed, continuing with existing code"
    else
        log "Cloning repository..."
        # Default to the public mirror; override with REPO_URL for a private source.
        REPO_URL="${REPO_URL:-https://github.com/oib/AITBC.git}"
        if ! aitbc_git_check_transport "$REPO_URL" "clone remote"; then
            error "clone remote uses plaintext http — set AITBC_ALLOW_INSECURE_HTTP=1 to override"
        fi
        git clone "$REPO_URL" "$REPO_ROOT"
        aitbc_git_verify_head "$REPO_ROOT" HEAD "deploy.sh clone" || \
            error "cloned HEAD failed signature verification (AITBC_UPDATE_SIGVERIFY=require)"
    fi

    success "Repository setup completed"
}

# Create virtual environment (idempotent: keep existing venv when it is usable)
create_venv() {
    log "Setting up Python virtual environment..."

    if [[ -d "$VENV_DIR" ]] && [[ -x "$VENV_DIR/bin/python" ]]; then
        log "Virtual environment already exists, reusing it"
        return 0
    fi

    if [[ -d "$VENV_DIR" ]]; then
        warning "Virtual environment exists but is incomplete, recreating it"
        rm -rf "$VENV_DIR"
    fi

    python3 -m venv "$VENV_DIR"
    success "Virtual environment created"
}

# Install Python dependencies using declarative profiles (mirrors setup.sh/update.sh)
install_python_dependencies() {
    log "Installing Python dependencies..."

    # Activate virtual environment
    # shellcheck disable=SC1091
    source "$VENV_DIR/bin/activate"

    # Upgrade pip
    pip install --upgrade pip setuptools wheel

    local PROFILE="server-no-gpu"
    if [[ -f "$AITBC_ETC_DIR/blockchain.env" ]]; then
        # #2787: systemd-env parse, not source — env files carry key material
        # and `source` would execute $(...) inside them.
        local _env_reader="$REPO_ROOT/scripts/utils/systemd-env.sh"
        local _hw _bm _mr
        _hw=$("$_env_reader" get "$AITBC_ETC_DIR/blockchain.env" HARDWARE_PROFILE 2>/dev/null || true)
        _bm=$("$_env_reader" get "$AITBC_ETC_DIR/blockchain.env" BLOCKCHAIN_MODE 2>/dev/null || true)
        _mr=$("$_env_reader" get "$AITBC_ETC_DIR/blockchain.env" MARKET_ROLE 2>/dev/null || true)
        if [[ "$_hw" == "gpu" ]]; then
            PROFILE="provider-gpu"
        elif [[ "$_bm" == "hub" ]]; then
            PROFILE="hub"
        elif [[ "$_mr" == "customer" ]]; then
            PROFILE="customer-no-gpu"
        else
            PROFILE="server-no-gpu"
        fi
    fi

    if [[ -x "$REPO_ROOT/scripts/deployment/install-profiles.sh" ]]; then
        "$REPO_ROOT/scripts/deployment/install-profiles.sh" "$PROFILE" || error "Profile installation failed"
    else
        warning "install-profiles.sh not found, falling back to requirements.txt"
        if [[ -f "$REPO_ROOT/requirements.txt" ]]; then
            pip install -r "$REPO_ROOT/requirements.txt" || error "Failed to install requirements"
        else
            error "No requirements.txt found and install-profiles.sh is missing"
        fi
    fi

    # Reinstall the root and repo-local packages editable in one dependency-free
    # invocation. The requirements/profile install above owns external deps; a
    # resolving editable reinstall conflicts with the root's non-editable
    # direct references to the same local path packages (#4542).
    if [[ -x "$REPO_ROOT/scripts/utils/install-path-packages.sh" ]]; then
        "$REPO_ROOT/scripts/utils/install-path-packages.sh" "$VENV_DIR" || warning "Failed to install repo-local path packages"
    else
        warning "install-path-packages.sh not found; repo-local packages not refreshed"
    fi

    if [[ -d "$REPO_ROOT/cli" ]]; then
        cd "$REPO_ROOT/cli"
        pip install -e . || warning "Failed to install AITBC CLI"
    fi

    success "Python dependencies installed"
}

# Configure environment
configure_environment() {
    log "Configuring environment variables..."

    # Create /etc/aitbc directory
    mkdir -p "$AITBC_ETC_DIR"

    # Setup node.env if it doesn't exist. node.env.example is the legacy
    # name; the shipped template is node.env.open-island (#4147 — the old
    # file was removed, so this branch never fired and node.env was never
    # created).
    if [[ ! -f "$AITBC_ETC_DIR/node.env" ]]; then
        if [[ -f "$REPO_ROOT/examples/node.env.example" ]]; then
            cp "$REPO_ROOT/examples/node.env.example" "$AITBC_ETC_DIR/node.env"
        elif [[ -f "$REPO_ROOT/examples/node.env.open-island" ]]; then
            cp "$REPO_ROOT/examples/node.env.open-island" "$AITBC_ETC_DIR/node.env"
        fi
        if [[ -f "$AITBC_ETC_DIR/node.env" ]]; then
            # #3190: env files can carry secrets — owner-only, never 0644.
            chmod 600 "$AITBC_ETC_DIR/node.env"
            warning "Created $AITBC_ETC_DIR/node.env from template. Please edit with node-specific values"
        fi
    fi

    # Generate unique node IDs if the template placeholders are still
    # present. #4147: NODE_ID is the hub lease identity and the shipped
    # placeholders (aitbc-follower, <unique-uuid-here>) are shared by every
    # node that copies them — generate one node-<uuid> per missing or
    # placeholder key, the same convention setup.sh uses (#4143). Existing
    # real values are never clobbered.
    if [[ -f "$AITBC_ETC_DIR/node.env" ]]; then
        if grep -q "node-<unique-uuid-here>" "$AITBC_ETC_DIR/node.env"; then
            log "Generating unique node IDs..."
            UUID=$(uuidgen | tr -d '-')
            sed -i "s/node-<unique-uuid-here>/node-$UUID/g" "$AITBC_ETC_DIR/node.env"
            sed -i "s/ait1<unique-uuid-here>/ait1$UUID/g" "$AITBC_ETC_DIR/node.env"
            log "Generated node IDs with UUID: $UUID"
        fi

        NODE_ENV_FILE_DEPLOY="$AITBC_ETC_DIR/node.env"
        NODE_ID_GEN="node-$(cat /proc/sys/kernel/random/uuid 2>/dev/null | tr -d '-' || python3 -c 'import uuid; print(uuid.uuid4().hex)')"
        for _key in NODE_ID P2P_NODE_ID; do
            _lower=$(echo "$_key" | tr 'A-Z' 'a-z')
            _cur=$(sed -n "s/^${_key}=//p" "$NODE_ENV_FILE_DEPLOY" | tail -n1)
            [ -n "$_cur" ] || _cur=$(sed -n "s/^${_lower}=//p" "$NODE_ENV_FILE_DEPLOY" | tail -n1)
            case "$_cur" in
                ""|aitbc|aitbc-follower|*"<unique-uuid-here>"*)
                    if grep -q "^${_key}=" "$NODE_ENV_FILE_DEPLOY"; then
                        sed -i "s|^${_key}=.*|${_key}=${NODE_ID_GEN}|" "$NODE_ENV_FILE_DEPLOY"
                    elif grep -q "^${_lower}=" "$NODE_ENV_FILE_DEPLOY"; then
                        sed -i "s|^${_lower}=.*|${_key}=${NODE_ID_GEN}|" "$NODE_ENV_FILE_DEPLOY"
                    else
                        echo "${_key}=${NODE_ID_GEN}" >> "$NODE_ENV_FILE_DEPLOY"
                    fi
                    ;;
            esac
        done
        unset _key _lower _cur NODE_ENV_FILE_DEPLOY NODE_ID_GEN
    fi

    # Setup blockchain.env if it doesn't exist
    if [[ ! -f "$AITBC_ETC_DIR/blockchain.env" ]]; then
        if [[ -f "$REPO_ROOT/examples/blockchain.env.example" ]]; then
            # Copy example and strip comments for production use
            grep -v '^#' "$REPO_ROOT/examples/blockchain.env.example" | grep -v '^$' > "$AITBC_ETC_DIR/blockchain.env" || true
        fi

        # Add defaults if file is empty
        if [[ ! -s "$AITBC_ETC_DIR/blockchain.env" ]]; then
            cat > "$AITBC_ETC_DIR/blockchain.env" << EOF
# Blockchain Configuration
CHAIN_ID=ait-testnet
RPC_BIND_HOST=127.0.0.1
RPC_BIND_PORT=8202
P2P_BIND_HOST=127.0.0.1
P2P_BIND_PORT=7070
ENABLE_BLOCK_PRODUCTION=true
BLOCK_TIME_SECONDS=6
PROPOSER_ID=ait1<unique-proposer-id>
SUBSCRIPTION_ENABLED=true
EOF
        fi

        # #4147: shipped templates carry the literal
        # PROPOSER_ID=ait1<unique-proposer-id> placeholder which
        # validate-env.sh refuses — generate a real proposer id for files
        # this step just created.
        if grep -q "^PROPOSER_ID=ait1<unique-proposer-id>" "$AITBC_ETC_DIR/blockchain.env"; then
            DEPLOY_PROPOSER_ID="0x$(python3 -c 'import secrets; print(secrets.token_hex(20))')"
            sed -i "s|^PROPOSER_ID=ait1<unique-proposer-id>|PROPOSER_ID=$DEPLOY_PROPOSER_ID|" "$AITBC_ETC_DIR/blockchain.env"
            unset DEPLOY_PROPOSER_ID
        fi

        # #3190: env files can carry secrets — owner-only, never 0644.
        chmod 600 "$AITBC_ETC_DIR/blockchain.env"
    fi

    # Setup secrets directory
    mkdir -p "$AITBC_SECRETS_DIR"
    touch "$AITBC_SECRETS_DIR/.env"
    chmod 600 "$AITBC_SECRETS_DIR/.env"

    # #4147: validate-env.sh was written for exactly this moment but called
    # by nothing — run it so a bad env file fails the deploy here instead
    # of at first service start.
    if [[ -f "$REPO_ROOT/scripts/deployment/validate-env.sh" ]]; then
        BLOCKCHAIN_ENV_FILE="$AITBC_ETC_DIR/blockchain.env" \
        NODE_ENV_FILE="$AITBC_ETC_DIR/node.env" \
        REPO_ROOT="$REPO_ROOT" \
        bash "$REPO_ROOT/scripts/deployment/validate-env.sh" || \
            error "Environment validation failed — fix $AITBC_ETC_DIR/*.env and re-run deploy.sh"
    fi

    success "Environment configuration completed"
}

# Initialize databases
initialize_databases() {
    log "Initializing databases..."

    # Start PostgreSQL if not running
    if systemctl is-active --quiet postgresql || systemctl is-active --quiet postgresql@13-main; then
        log "PostgreSQL is already running"
    else
        log "Starting PostgreSQL..."
        systemctl start postgresql || systemctl start postgresql@13-main || warning "Failed to start PostgreSQL"
    fi

    # Create databases if they don't exist
    if command -v psql &> /dev/null; then
        for db in aitbc aitbc_coordinator aitbc_marketplace; do
            if ! sudo -u postgres psql -lqt | cut -d \| -f 1 | grep -qw $db; then
                log "Creating database: $db"
                sudo -u postgres createdb $db || warning "Failed to create database $db"
            fi
        done
    fi

    # Start Redis if not running
    if systemctl is-active --quiet redis-server || systemctl is-active --quiet redis; then
        log "Redis is already running"
    else
        log "Starting Redis..."
        systemctl start redis-server || systemctl start redis || warning "Failed to start Redis"
    fi

    success "Database initialization completed"
}

# Bring every Alembic-managed service's schema to head.
#
# This step did not exist. `initialize_databases` above creates the Postgres databases and
# nothing else, and `main` went straight from there to `start_services`, so a fresh install
# brought every service up against whatever schema happened to be present -- for services
# whose `init_db()` deliberately creates nothing, that is no schema at all. Only update.sh
# migrated, and update.sh is the path for a node that is already installed (V23-79).
#
# Shared with update.sh so the install and update paths cannot drift apart.
run_database_migrations() {
    log "Running Alembic DB migrations..."
    if ! AITBC_ROOT="$REPO_ROOT" VENV_DIR="$VENV_DIR" "$REPO_ROOT/scripts/deployment/run-migrations.sh"; then
        # `error` in deploy_common.sh exits. That is the right behaviour here: starting
        # services against a schema that failed to migrate is what this step exists to stop.
        error "Database migrations failed — not starting services"
    fi
    success "Database migrations completed"
}

# Setup systemd services
setup_systemd_services() {
    log "Setting up systemd services..."

    # Link systemd service files
    if [[ -f "$REPO_ROOT/scripts/utils/link-systemd.sh" ]]; then
        bash "$REPO_ROOT/scripts/utils/link-systemd.sh"
    else
        # Manual linking
        log "Linking systemd service files..."
        mkdir -p /etc/systemd/system
        for service in "$REPO_ROOT/systemd"/*.service; do
            if [[ -f "$service" ]]; then
                ln -sf "$service" "/etc/systemd/system/$(basename "$service")"
            fi
        done
    fi

    # Load keystore secrets before services start
    if [[ -f "$REPO_ROOT/scripts/utils/load-keystore-secrets.sh" ]]; then
        log "Loading keystore secrets..."
        bash "$REPO_ROOT/scripts/utils/load-keystore-secrets.sh" || warning "Failed to load keystore secrets"
    fi

    # Reload systemd
    systemctl daemon-reload

    # Enable recovery service to run on boot
    if systemctl list-unit-files | grep -q "aitbc-recovery.service"; then
        log "Enabling aitbc-recovery service for automatic startup on boot..."
        systemctl enable aitbc-recovery
        if systemctl is-enabled --quiet aitbc-recovery; then
            success "aitbc-recovery service enabled successfully"
        else
            error "Failed to enable aitbc-recovery service"
        fi
    else
        warning "aitbc-recovery.service not found, skipping enable"
    fi

    success "Systemd services setup completed"
}

# Start services in dependency order
start_services() {
    log "Starting AITBC services..."

    # Define service startup order
    SERVICES=(
        "postgresql"
        "redis-server"
        "aitbc-blockchain-p2p"
        "aitbc-blockchain-node"
        "aitbc-blockchain-rpc"
        "aitbc-coordinator-api"
        "aitbc-exchange-api"
        "aitbc-wallet"
        "aitbc-agent-coordinator"
        "aitbc-market"
    )

    for service in "${SERVICES[@]}"; do
        log "Starting $service..."
        if systemctl list-unit-files | grep -q "^$service.service"; then
            systemctl enable "$service" 2>/dev/null || true
            systemctl start "$service" || warning "Failed to start $service"
            sleep 2
        else
            log "$service not found, skipping"
        fi
    done

    success "Services started"
}

# Run health checks
run_health_checks() {
    log "Running health checks..."

    # Wait for services to be ready
    log "Waiting for services to stabilize..."
    sleep 10

    # Check service status
    FAILED_SERVICES=()
    for service in aitbc-blockchain-node aitbc-blockchain-rpc aitbc-coordinator-api; do
        if systemctl is-active --quiet "$service"; then
            success "$service is running"
        else
            error "$service is not running"
            FAILED_SERVICES+=("$service")
        fi
    done

    # Check API endpoints if available
    if command -v curl &> /dev/null; then
        log "Checking API endpoints..."

        # Check blockchain RPC
        if curl -sf http://localhost:8202/health > /dev/null 2>&1; then
            success "Blockchain RPC health check passed"
        else
            warning "Blockchain RPC health check failed"
        fi

        # Check coordinator API
        if curl -sf http://localhost:8203/health > /dev/null 2>&1; then
            success "Coordinator API health check passed"
        else
            warning "Coordinator API health check failed"
        fi
    fi

    if [[ ${#FAILED_SERVICES[@]} -gt 0 ]]; then
        error "Some services failed to start: ${FAILED_SERVICES[*]}"
    fi

    success "Health checks completed"
}

# Rollback deployment
rollback_deployment() {
    log "Rolling back deployment..."

    # Find latest backup
    LATEST_BACKUP=$(find "$BACKUP_DIR" -maxdepth 1 -type d -name 'backup_*' -printf '%T@ %p\n' 2>/dev/null | sort -rn | head -n 1 | cut -d' ' -f2-)

    if [[ -z "$LATEST_BACKUP" ]]; then
        error "No backup found for rollback"
    fi

    log "Restoring from: $LATEST_BACKUP"

    # Stop services — iterate live systemd units, not a pathname glob: the
    # old `for service in aitbc-*` expanded in the CWD, matched nothing, and
    # rollback restored the tree while services kept running old code (#3115).
    log "Stopping services..."
    local _svc
    while read -r _svc; do
        [ -n "$_svc" ] || continue
        systemctl stop "$_svc" 2>/dev/null || true
    done < <(systemctl list-units --type=service --state=running --no-legend --no-pager 2>/dev/null | awk '$1 ~ /^aitbc-/{print $1}')

    # Restore backup.
    #
    # This was `rm -rf "$REPO_ROOT"` followed by `cp -r`, with no confirmation: a failure
    # partway through the copy (disk full, corrupt backup) left the install directory
    # empty with nothing to fall back to. Now the old tree is moved aside, the copy is
    # verified to have succeeded, and only then is the old tree discarded.
    if [[ "${ROLLBACK_ASSUME_YES:-}" != "yes" ]]; then
        if [[ ! -t 0 ]]; then
            error "Refusing to roll back non-interactively; set ROLLBACK_ASSUME_YES=yes to proceed"
        fi
        read -r -p "This will replace $REPO_ROOT with $LATEST_BACKUP. Type 'rollback' to continue: " _confirm
        [[ "$_confirm" == "rollback" ]] || error "Rollback not confirmed; aborting"
    fi

    PREVIOUS_TREE="${REPO_ROOT}.rollback-$(date +%Y%m%d_%H%M%S)"
    log "Moving current tree aside to $PREVIOUS_TREE"
    mv "$REPO_ROOT" "$PREVIOUS_TREE"

    if ! cp -r "$LATEST_BACKUP" "$REPO_ROOT"; then
        log "Restore failed; putting the previous tree back"
        rm -rf "$REPO_ROOT"
        mv "$PREVIOUS_TREE" "$REPO_ROOT"
        error "Rollback failed to restore $LATEST_BACKUP; original tree preserved"
    fi

    log "Restore succeeded; previous tree retained at $PREVIOUS_TREE"

    # Restart services
    start_services

    success "Rollback completed"
}

# Display deployment status
display_status() {
    log "Deployment Status"
    echo "=================="
    echo "Repository: $REPO_ROOT"
    echo "Virtual Environment: $VENV_DIR"
    echo "Python: $(python3 --version)"
    echo ""
    echo "Service Status:"
    systemctl list-units --type=service --state=running | grep aitbc || echo "No AITBC services running"
    echo ""
    echo "Next Steps:"
    echo "1. Edit $AITBC_ETC_DIR/blockchain.env with blockchain configuration"
    echo "2. Edit $AITBC_ETC_DIR/node.env with node-specific values"
    echo "3. Restart services: systemctl restart aitbc-*"
    echo "4. Check logs: journalctl -u aitbc-blockchain-node -f"
    echo "5. Run health checks: $REPO_ROOT/scripts/monitoring/health_check.sh"
}

# Main deployment function
main() {
    local COMMAND="${1:-deploy}"

    case "$COMMAND" in
        "deploy")
            log "Starting AITBC deployment..."
            check_prerequisites
            install_dependencies
            setup_repository
            create_venv
            install_python_dependencies
            configure_environment
            initialize_databases
            setup_systemd_services
            # After the units are linked, not before: run-migrations.sh skips any service
            # whose unit is absent, which is how it stays role-aware. Before start_services,
            # because migrating under a running service is what corrupts one.
            run_database_migrations
            start_services
            run_health_checks
            display_status
            success "Deployment completed successfully!"
            ;;
        "rollback")
            rollback_deployment
            ;;
        "status")
            display_status
            ;;
        "health-check")
            run_health_checks
            ;;
        *)
            echo "Usage: $0 {deploy|rollback|status|health-check}"
            echo ""
            echo "Commands:"
            echo "  deploy         - Full deployment of AITBC services"
            echo "  rollback       - Rollback to previous deployment"
            echo "  status         - Display deployment status"
            echo "  health-check   - Run health checks on services"
            exit 1
            ;;
    esac
}

# Handle script interruption
trap 'error "Script interrupted"; exit 130' INT TERM

# Run main only when executed directly; sourcing the file exposes its
# functions for tests without triggering a deploy (same guard as update.sh).
if [[ "${BASH_SOURCE[0]:-$0}" == "${0}" ]]; then
    main "$@"
fi
