# AITBC Shared Models

Shared ORM models and database helpers for AITBC applications.

This package provides common SQLModel definitions used across multiple
AITBC services to avoid duplicate model definitions and SQLAlchemy
metadata conflicts, plus small configuration and session helpers.

## Models

### Market
- `MarketOffer` - GPU/compute resource offerings

### Payments
- `JobPayment` - Payment records for jobs
- `PaymentEscrow` - Escrow records for holding payments

### Reputation
- `ReputationDTO` - Data-transfer object for agent reputation scores

## Configuration and ORM helpers

- `DatabaseConfig` / `ServiceSettings` - pydantic-settings configuration
  models (`aitbc_shared.core.config`)
- `get_engine`, `get_session`, `init_db` - SQLAlchemy engine/session
  helpers (`aitbc_shared.orm`)

## Installation

```bash
pip install -e packages/aitbc-shared
```

## Usage

```python
from aitbc_shared import (
    DatabaseConfig,
    JobPayment,
    MarketOffer,
    PaymentEscrow,
    ReputationDTO,
    ServiceSettings,
    get_engine,
    get_session,
    init_db,
)
```
