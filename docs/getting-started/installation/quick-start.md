# Quick Start

This guide provides the fastest way to install AITBC on a new host. For the
full setup narrative (profiles, upgrades, permissions), see
[SETUP.md](../SETUP.md).

## Python environments

| Context | Interpreter / venv |
|---------|-------------------|
| **Fleet node** (`setup.sh`) | Single venv at `/opt/aitbc/venv` — created by `setup_venvs()` in `scripts/deployment/setup.sh`, dependencies via `install-profiles.sh` / central `requirements*.txt` |
| **Local development** | `poetry install` at the repo root → `source .venv/bin/activate` (see [CONTRIBUTING.md](../../CONTRIBUTING.md)) |

The `aitbc` wrapper on PATH execs `python -m aitbc_cli.core.main` inside the
fleet venv. Optional Poetry extras are documented in
[requirements-management.md](requirements-management.md).

## One-Command Installation

Run this single command on any new host to install AITBC:

```bash
bash <(curl -sSL https://raw.githubusercontent.com/oib/AITBC/main/scripts/deployment/setup.sh)
```

## Manual Installation

Or clone and run manually:

```bash
git clone https://github.com/oib/aitbc.git /opt/aitbc
cd /opt/aitbc
chmod +x scripts/deployment/setup.sh
./scripts/deployment/setup.sh
```

**Note:** GitHub is the public repository. For internal development, use the Gitea repository instead.

## What the Setup Script Does

1. **Prerequisites Check**
   - Verifies Python 3.13.5+, pip3, git, systemd
   - Checks for root privileges

2. **Repository Setup**
   - Clones AITBC repository to `/opt/aitbc`
   - Handles multiple repository URLs for reliability

3. **Python environment**
   - Creates `/opt/aitbc/venv` if missing (`python3 -m venv venv`)
   - Installs dependencies from the central requirements system
   - Uses profile-based installation via `install-profiles.sh` (not one venv per service)

4. **Runtime Directories**
   - Creates standard Linux directories:
     - `/var/lib/aitbc/keystore/` - Blockchain keys
     - `/var/lib/aitbc/data/` - Database files
     - `/var/lib/aitbc/` - Service HOME (logs go to journald)
     - `/etc/aitbc/` - Configuration files
   - Sets proper permissions and ownership

5. **PostgreSQL Databases**
   - Installs PostgreSQL if not present
   - Creates databases for all AITBC services
   - Creates dedicated users for each database
   - Grants necessary privileges

6. **Systemd Services**
   - Installs service files to `/etc/systemd/system/`
   - Enables auto-start on boot
   - Provides fallback manual startup

7. **Service Management**
   - Installs systemd units; manage with `systemctl start|stop|status aitbc-*`
   - Sets up health monitoring
   - Configures logging

## Post-Installation

After running the setup script:

```bash
# Check service health
/opt/aitbc/scripts/monitoring/health_check.sh

# Service status / start all
systemctl status 'aitbc-*'
systemctl start aitbc-coordinator-api aitbc-blockchain-rpc aitbc-blockchain-p2p aitbc-exchange aitbc-market aitbc-trading aitbc-wallet

# View logs (journald)
journalctl -f -u 'aitbc-*'
```

## See Also

- [Prerequisites](prerequisites.md)
- [Requirements Management](requirements-management.md)
- [Blockchain Setup](../node/blockchain-setup.md)
