# AITBC Runtime Directory Structure

**Last Updated:** 2026-05-28

This document outlines the standard Linux system directories used by AITBC for runtime data.

## Standard System Directories

### `/var/lib/aitbc/`

**Purpose**: Application data and databases

- `keystore/` - Blockchain private keys and certificates
- `data/` - Application databases (.db, .sqlite files); the chain DB is chain-scoped at `data/<chain_id>/chain.db`
- `logs/` - Application log files

### `/etc/aitbc/`

**Purpose**: Configuration files

- Environment files (.env)
- Service configuration
- Network settings

### `/var/log/aitbc/`

**Purpose**: System logging


## /var/log/aitbc/

**Purpose**: Application/system logs that are not journal entries. Service
logs themselves live in journald (`journalctl -u aitbc-<unit>`); this
directory holds run outputs, monitoring reports, and miner/client logs
(e.g. `host_gpu_miner.log`, `monitoring_report_*.txt`, `qa_cycle.log`).
Treat directory listings as point-in-time snapshots — contents drift.

## Security & Permissions

- **Keystore**: Restricted permissions (600/700)
- **Config**: Read-only for services, writable for admin
- **Logs**: Writable by services, readable by admin

## Migration from Repo

Runtime data has been moved from `/opt/aitbc/data/` to system standard directories:

- Old: `/opt/aitbc/data/keystore/` → New: `/var/lib/aitbc/keystore/`
- Old: `/opt/aitbc/data/` → New: `/var/lib/aitbc/data/`

## SystemD Integration

Services should be updated to use these standard paths:

- `Environment=KEYSTORE_PATH=/var/lib/aitbc/keystore`
- `Environment=DB_PATH=/var/lib/aitbc/data`
- `Environment=LOG_PATH=/var/log/aitbc`
