# Developer Documentation - AITBC

Build on the AITBC platform: SDKs, APIs, bounties, and resources for developers.

## Quick Start

### Prerequisites

- Git
- Python 3.13.5+ (all services and CLI)
- Node.js 18+ (for frontend, where applicable)
- PostgreSQL 15+ and Redis 7+ (for live services)
- systemd (for service management)

### Setup Development Environment

```bash
# Clone the repository
git clone https://github.com/oib/AITBC.git
cd aitbc

# One-command setup: creates venv, installs deps, installs pre-commit, runs checks
./scripts/dev/setup.sh

# Or with service startup after setup
./scripts/dev/setup.sh --services

# Re-run checks only (no install)
./scripts/dev/setup.sh --check
```

### Manual Setup (without the script)

```bash
python3 -m venv venv
source venv/bin/activate
./scripts/deployment/install-profiles.sh hub
pip install -e cli/
pre-commit install
```

## Architecture Overview

The AITBC platform consists of:

- **Blockchain Node** (Python/FastAPI) - Multi-validator PoA consensus with optional PBFT
- **Coordinator API** (Python/FastAPI) - Job orchestration
- **Market Web** — static `website/` pages plus shared TypeScript/React packages under `packages/` (`@aitbc/web`, `@aitbc/theme-provider`)
- **CLI** (Python/Click) - Operator and developer tooling
- **MCP Operation Server** (Python) - Secure live-node management

## Contributing

### How to Contribute

1. Fork the repository on GitHub
2. Create a feature branch: `git checkout -b feature/amazing-feature`
3. Make your changes
4. Add tests for new functionality
5. Ensure all tests pass: `make test`
6. Submit a pull request

### Code Style

- **Python**: Follow PEP 8, use `ruff` (linting + formatting)
- **TypeScript**: Use Prettier and ESLint

### Git Hooks

`pre-commit install` installs two hook types, not one. The config names both in
`default_install_hook_types`, so the bare command is enough — it did not used to be, and the
bandit hook went unrun for as long as that was true (V23-85).

- **pre-commit** — ruff, ruff-format, mypy over the clean scope, and the repo's own checks
  (merge markers, undocumented `type: ignore`, float money, OpenAPI drift, `set -euo pipefail`
  in touched shell scripts).
- **pre-push** — bandit, at `--severity-level medium`. Configured in `[tool.bandit]` in
  `pyproject.toml`. It reports 0 today, so anything it reports is something you introduced.

To run either by hand:

```bash
pre-commit run --all-files
```

```bash
pre-commit run bandit --hook-stage pre-push --all-files
```

If bandit flags something you believe is a false positive, mark the line `# nosec BXXX` with
the specific ID and a comment saying why — never a bare `# nosec`, and never a rule added to
`skips` for a single site.

### Pull Request Process

1. Update documentation for any changes
2. Add unit tests for new features
3. Ensure CI/CD pipeline passes
4. Request review from core team
5. Address feedback promptly

## Bounty Program

Get paid to contribute to AITBC! Check open bounties on GitHub.

### Current Bounties

- **$500** - Implement REST API rate limiting
- **$750** - Add Python async SDK support
- **$1000** - Optimize ZK proof generation
- **$1500** - Implement cross-chain bridge
- **$2000** - Build mobile wallet app

### Research Grants

- **$5000** - Novel consensus mechanisms
- **$7500** - Privacy-preserving ML
- **$10000** - Quantum-resistant cryptography

### How to Apply

1. Check open issues on GitHub
2. Comment on the issue you want to work on
3. Submit your solution
4. Get reviewed by core team
5. Receive payment in the network tokens

> **New Contributor Bonus:** First-time contributors get a 20% bonus on their first bounty!

## Join the Community

### Developer Channels

- **Discord #dev** - General development discussion
- **Discord #core-dev** - Core protocol discussions
- **Discord #bounties** - Bounty program updates
- **Discord #research** - Research discussions

### Events & Programs

- **Weekly Dev Calls** - Every Tuesday 14:00 UTC
- **Hackathons** - Quarterly with prizes
- **Office Hours** - Meet the core team
- **Mentorship Program** - Learn from experienced devs

### Recognition

- Top contributors featured on website
- Monthly contributor rewards
- Special Discord roles
- Annual developer summit invitation
- Swag and merchandise

## Developer Resources

### Documentation

- [Full API Documentation](../architecture/3_coordinator-api.md)
- [Architecture Guide](../architecture/2_components-overview.md)
- [Protocol Specification](../architecture/2_components-overview.md)
- [Security overview](../security/SECURITY.md) and [API key management](../security/api-key-management.md)

### Tools & SDKs

- [AITBC SDK](../../packages/py/aitbc-sdk/README.md) — `packages/py/aitbc-sdk`
- [AITBC Agent SDK](../../packages/py/aitbc-agent-sdk/README.md) — `packages/py/aitbc-agent-sdk`
- [Getting Started](../getting-started/README.md)

### Development Environment

- [Local Testnet](1_overview.md)
- [Block Explorer](../blockchain/0_readme.md#explorer-web)

### Learning Resources

- [Getting Started](../getting-started/README.md)
- [Scenarios](../scenarios/README.md)
- Blog Posts
- ZK notes: [ZK Verification Guide](../contracts/ZK-VERIFICATION.md),
  [scenario 47](../scenarios/47_zk_high_value_jobs.md)

## Example: Adding a New API Endpoint

The coordinator-api uses Python with FastAPI. Here's how to add a new endpoint:

### 1. Define the Schema

```python
# File: coordinator-api/src/coordinator_api/schemas/<feature>.py
# (schemas are a package — add a module there, not a flat schemas.py)

from pydantic import BaseModel
from typing import Optional

class NewFeatureRequest(BaseModel):
    """Request model for new feature."""
    name: str
    value: int
    options: Optional[dict] = None

class NewFeatureResponse(BaseModel):
    """Response model for new feature."""
    id: str
    status: str
    result: dict
```

### 2. Create the Router

```python
# File: coordinator-api/src/coordinator_api/routers/new_feature.py

from fastapi import APIRouter, Depends, HTTPException
from ..schemas import NewFeatureRequest, NewFeatureResponse
from ..services.new_feature import NewFeatureService

router = APIRouter(prefix="/v1/features", tags=["features"])

@router.post("/", response_model=NewFeatureResponse)
async def create_feature(
    request: NewFeatureRequest,
    service: NewFeatureService = Depends(get_new_feature_service),
):
    """Create a new feature."""
    try:
        result = await service.process(request)
        return NewFeatureResponse(
            id=result.id,
            status="success",
            result=result.data
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
```

### 3. Write Tests

```python
# File: coordinator-api/tests/test_new_feature.py

import pytest
from fastapi.testclient import TestClient
from coordinator_api.main import app

client = TestClient(app)

def test_create_feature_success():
    """Test successful feature creation."""
    response = client.post(
        "/v1/features/",
        json={"name": "test", "value": 123}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert "id" in data

def test_create_feature_invalid():
    """Test validation error."""
    response = client.post(
        "/v1/features/",
        json={"name": ""}  # Missing required field
    )
    assert response.status_code == 422
```

> **💡 Pro Tip:** Run `make test` locally before pushing. The CI pipeline will also run all tests automatically on your PR.

## Frequently Asked Questions

### General

- **How do I start contributing?** - Check our "Getting Started" guide and pick an issue that interests you.
- **Do I need to sign anything?** - Yes, you'll need to sign our CLA (Contributor License Agreement).
- **Can I be paid for contributions?** - Yes! Check our bounty program or apply for grants.

### Technical

- **What's the tech stack?** - Python (FastAPI/Click/SQLModel) for the blockchain node, APIs, CLI and most services; TypeScript/Vite for the market frontend; Solidity for standalone contracts.
- **How do I run tests?** - Use `make test` or check specific component documentation.
- **Where can I ask questions?** - Discord #dev channel is the best place.

### Process

- **How long does PR review take?** - Usually 1-3 business days.
- **Can I work on multiple issues?** - Yes, but submit one PR per feature.
- **What if I need help?** - Ask in Discord or create a "help wanted" issue.

## Getting Help

- **Documentation**: `docs/` in this repository (no `docs.example.net` site exists)
- **Issues**: [Report on GitHub](https://github.com/oib/AITBC/issues)
- **Email**: [security@example.net](mailto:security@example.net) (operator domain)
