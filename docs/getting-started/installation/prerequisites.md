# Prerequisites

**Last updated:** 2026-12-22

This guide covers the system and software requirements for installing AITBC.
For the supported install path (fleet venv at `/opt/aitbc/venv`, profile-based
dependencies via `scripts/deployment/setup.sh`), start with
[SETUP.md](../SETUP.md) and [Quick Start](quick-start.md). Local contributors
use `poetry install` at the repo root — see [CONTRIBUTING.md](../../CONTRIBUTING.md).

## System Requirements

- **Operating System**: Linux with **systemd** (Debian/Ubuntu recommended for fleet installs)
- **Python**: 3.13.5 or higher on fleet nodes (`/opt/aitbc/venv`); local contributors use Poetry 3.13 — [CONTRIBUTING.md](../../CONTRIBUTING.md)
- **pip3**, **git**
- **Root privileges** (or `sudo`) for `setup.sh`

## Hardware Requirements

Profiles differ; numbers below align with [SETUP.md](../SETUP.md).

### Follower / customer (join an island)

- CPU: 2+ cores
- RAM: **2 GB** minimum (~10 GB disk)
- GPU: optional (detected by `setup.sh`)

### Hub or shop (produce blocks and/or sell compute)

- CPU: 8+ cores recommended
- RAM: 16+ GB recommended
- Storage: 100+ GB SSD (NVMe for heavy shop / DB workloads)
- GPU shop: NVIDIA GPU with CUDA (see [miner quick start](../mining/miner-quick-start.md))

### Multi-node fleets

- Scale hub and shop nodes independently; GPU shops need stable outbound HTTPS to the hub.

## Software Dependencies

### Core Requirements

- Python 3.13.5+
- pip3
- git
- systemd

### Optional Requirements

- PostgreSQL (for production databases)
- Redis (for caching and pub/sub)
- nginx (for reverse proxy)
- CUDA Toolkit 12.4 (for GPU support)

## System Dependencies

```bash
# System dependencies
apt update
apt install -y \
    build-essential \
    python3-dev \
    python3-venv \
    python3-pip \
    git \
    curl \
    wget \
    gnupg \
    lsb-release \
    software-properties-common \
    apt-transport-https \
    ca-certificates

# CUDA dependencies (for GPU support)
apt install -y \
    nvidia-cuda-toolkit \
    nvidia-cudnn \
    libnvidia-common
```

## Verification

Check your system meets the prerequisites:

```bash
# Check Python version
python3 --version

# Check pip3
pip3 --version

# Check git
git --version

# Check systemd
systemctl --version

# Check root privileges
whoami
```

## Network Requirements

Ensure your firewall allows the following ports:

### Required Ports

- **Outbound**: Port 443 to hub.example.net (all hub APIs are proxied
  through nginx — `/rpc/*` for the blockchain RPC, `/agent/*` for the agent
  coordinator; the raw service ports 8202/8107 are loopback/LAN-only on the
  hub)
- **Inbound**: none strictly required on a follower/customer node — it dials
  out to the hub. (If you run the chain node's P2P listener it binds on
  8200 by default, not 7070 — 7070 is the hub-only gossip relay.)

### UFW Configuration Example

```bash
# Allow outbound to the hub (nginx proxies all APIs on 443)
ufw allow out to hub.example.net port 443

# Followers need no inbound rules; if you do run a P2P listener it
# defaults to 8200, not 7070:
# ufw allow 8200/tcp

ufw enable
```

### DNS Resolution

Ensure your system can resolve hub.example.net:

```bash
# Test DNS resolution
nslookup hub.example.net
ping hub.example.net
```

## See Also

- [Quick Start](quick-start.md)
- [Requirements Management](requirements-management.md)
- [Installation](installation.md)
