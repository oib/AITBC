# Service User Management

**Last Updated:** 2026-06-19
**Version:** v0.5.0

## Overview

AITBC services should run as non-root users for security. This document describes the unified user management approach for all AITBC services.

## Current User Distribution

Current unit files run almost all services as the `aitbc` user; root is used only for backup/secret-loading tasks.

| User | Services | Purpose |
|------|----------|---------|
| `aitbc` | blockchain-node, blockchain-p2p, blockchain-rpc, blockchain-explorer, blockchain-event-bridge, bridge-monitor, coordinator-api, agent-coordinator, governance, market, exchange, pool-hub, gpu, miner, wallet, edge, whisper, ffmpeg, island-ipfs, api-gateway, hermes-agent, trading | Standard runtime user |

(The deployed IPFS unit is `aitbc-island-ipfs`; there is no `aitbc-ai-engine`
service — `apps/ai-engine/` ships candidate units that are not deployed.)
| `root` | aitbc-backup, aitbc-load-secrets | Tasks requiring access to protected backup/secret paths |

## Unified User Approach

### Recommendation: Use `aitbc` User

For v0.5.0, we recommend standardizing on a single `aitbc` user for most services, with exceptions for services that require specific capabilities:

**Standard User: `aitbc`**

- Most services should run as `aitbc`
- Member of `aitbc` group
- Member of `aitbc-services` group
- Member of `video` and `render` groups (for GPU access)

**Exceptional Users:**

- `aitbc-blockchain` - Keep for blockchain-specific services (may need separate permissions)
- Services requiring `root` - Should be refactored to avoid root requirement

## Deployment Scripts

### 1. Create Unified User

```bash
sudo ./scripts/deployment/create_aitbc_user.sh
```

This script:

- Creates `aitbc` group (system group)
- Creates `aitbc` user (system user, no login shell)
- Adds user to supplementary groups (aitbc-services, video, render)
- Sets up proper directory permissions
- Creates required directories with correct ownership

### 2. Update Service Files

```bash
sudo ./scripts/deployment/unify_service_users.sh
```

This script:

- Finds all `.service` files in `/opt/aitbc/apps`
- Updates `User=` directive to `aitbc`
- Updates `Group=` directive to `aitbc`
- Skips services already using `aitbc`
- Reports summary of changes

### 3. Apply Changes

```bash
# Reload systemd configuration
sudo systemctl daemon-reload

# Restart all AITBC services
sudo systemctl restart aitbc-*

# Verify services are running
sudo systemctl status aitbc-*
```

## User Permissions

### Directory Permissions

| Directory | Owner | Group | Permissions | Purpose |
|-----------|-------|-------|-------------|---------|
| `/var/lib/aitbc` | aitbc | aitbc | 755 | Application data |
| `/var/log/aitbc` | aitbc | aitbc | 755 | Application logs |
| `/run/aitbc` | aitbc | aitbc | 755 | Runtime data |
| `/etc/aitbc` | root | aitbc | 750 | Configuration (secrets) |

### Group Memberships

- `aitbc` - Primary group for aitbc user
- `aitbc-services` - Shared group for all AITBC services
- `video` - GPU access (for AI/GPU services)
- `render` - GPU access (for AI/GPU services)

## Service-Specific Considerations

### GPU Services

Services that need GPU access (miner, gpu, ai-engine) require:

- Membership in `video` group
- Membership in `render` group
- Access to `/dev/dri/*` devices

### Blockchain Services

Blockchain services may need:

- Network access for P2P communication
- File system access for blockchain data
- Potentially separate user for isolation

### Root-Required Services

Only backup and secret-loading units run as root. All other services already run as `aitbc`:

- `aitbc-backup` - Runs as `root` to read protected data; backup artifacts are restricted on creation
- `aitbc-load-secrets` - Runs as `root` to write service secrets to `/run/aitbc/secrets/`

## Verification

After user unification, verify:

```bash
# Check user exists
id aitbc

# Check group memberships
groups aitbc

# Check service user assignments
systemctl show aitbc-coordinator-api --property=User
systemctl show aitbc-blockchain-node --property=User

# Check service status
systemctl status aitbc-*

# Check logs for permission errors
journalctl -u aitbc-coordinator-api -n 50
```

## Log Rotation

### Log Rotation Configuration

AITBC services use systemd journal for logging by default, which is rotated by systemd-journald. For services that write to log files, logrotate is configured.

**Installation:**

```bash
# Install logrotate configuration
sudo cp /opt/aitbc/scripts/deployment/aitbc-logrotate.conf /etc/logrotate.d/aitbc

# Test logrotate configuration
sudo logrotate -d /etc/logrotate.d/aitbc

# Force logrotate to run immediately
sudo logrotate -f /etc/logrotate.d/aitbc
```

**Logrotate Configuration:**

- Main logs: Daily rotation, 14 days retention
- Audit logs: Daily rotation, 30 days retention
- Monitoring logs: Daily rotation, 7 days retention
- Compressed after rotation (delaycompress)
- Created with 0640 permissions (aitbc:aitbc)

**Systemd Journal Configuration:**
Fleet hosts carry a managed drop-in at `/etc/systemd/journald.conf.d/zz-aitbc-journald.conf` (shipped from `aitbc-ops` `fleet/systemd/`; the `zz-` prefix sorts after every letter-prefixed name — the earlier `99-` name sorted *before* `aitbc-cap.conf` and silently lost every conflict, #4454):

```ini
[Journal]
SystemMaxUse=500M
MaxRetentionSec=1day
```

Retention is **1 day** on every host (operator ruling, 7 Dec 2026 — the
RAM/disk-tight containers set the bound). Incident evidence older than
24h is archived by hand. Verify the effective value with
`systemd-analyze cat-config systemd/journald.conf`.

**LogsDirectory Directive:**
Some services use `LogsDirectory=aitbc` in systemd service files to ensure log directory creation with proper permissions:

- Directory: `/var/log/aitbc`
- Owner: aitbc:aitbc
- Permissions: 0755

**Verification:**

```bash
# Check logrotate configuration
cat /etc/logrotate.d/aitbc

# Check log directory permissions
ls -la /var/log/aitbc

# Check systemd journal size
journalctl --disk-usage

# Check logrotate status
sudo logrotate -d /etc/logrotate.d/aitbc
```

## Rollback

If issues occur after user unification:

```bash
# Restore previous service files from git
git checkout apps/*/*.service

# Reload systemd
sudo systemctl daemon-reload

# Restart services
sudo systemctl restart aitbc-*
```

## Security Considerations

### Benefits of Non-Root Users

- **Privilege Isolation** - Compromised service cannot affect system
- **Audit Trail** - Clear attribution of actions
- **Principle of Least Privilege** - Services only have needed permissions
- **Compliance** - Meets security best practices

### Risks of Root Users

- **System Compromise** - Compromised root service can affect entire system
- **Audit Issues** - Harder to track which service performed actions
- **Compliance Violations** - Many security standards prohibit root services

## Migration Strategy

### Phase 1: Create Unified User

- Run `create_aitbc_user.sh`
- Verify user and group creation
- Set up directory permissions

### Phase 2: Update Service Files

- Run `unify_service_users.sh`
- Review changes
- Commit updated service files

### Phase 3: Test in Staging

- Deploy to staging environment
- Restart services
- Verify all services start correctly
- Check logs for permission errors

### Phase 4: Deploy to Production

- Deploy during maintenance window
- Monitor service startup
- Have rollback plan ready

## Troubleshooting

### Permission Denied Errors

If services fail to start with permission errors:

```bash
# Check file ownership
ls -la /var/lib/aitbc
ls -la /var/log/aitbc
ls -la /etc/aitbc

# Fix ownership
sudo chown -R aitbc:aitbc /var/lib/aitbc
sudo chown -R aitbc:aitbc /var/log/aitbc
sudo chown root:aitbc /etc/aitbc
sudo chmod 750 /etc/aitbc
```

### GPU Access Issues

If GPU services fail to access GPU:

```bash
# Check group membership
groups aitbc

# Add to video/render groups
sudo usermod -aG video,render aitbc

# Verify device access
ls -la /dev/dri/*
```

### Service Won't Start

If service won't start after user change:

```bash
# Check service logs
journalctl -u <service-name> -n 100

# Check user can access required files
sudo -u aitbc ls -la /var/lib/aitbc
sudo -u aitbc ls -la /var/log/aitbc

# Test service startup manually
sudo -u aitbc /opt/aitbc/venv/bin/python -m <service-module>
```

## See Also

- [Infrastructure monitoring](../infrastructure/monitoring-setup.md)
- Secret Management
- [Service Configuration](configuration.md)
