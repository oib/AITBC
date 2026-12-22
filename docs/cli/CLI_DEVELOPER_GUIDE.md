# AITBC CLI Developer Guide

**Last Updated:** 2026-12-22

This guide explains how to extend the production `aitbc` CLI (`aitbc_cli`) built on **Click**. The legacy argparse `unified_cli.py` stack is retired; new work belongs in `cli/aitbc_cli/`.

## Table of Contents

1. [Architecture Overview](#architecture-overview)
2. [Command Registration Flow](#command-registration-flow)
3. [Execution Flow](#execution-flow)
4. [Adding a New Command](#adding-a-new-command)
5. [Common Patterns](#common-patterns)
6. [Testing and Tooling](#testing-and-tooling)

## Architecture Overview

| Piece | Location |
|-------|----------|
| Entry point | `/usr/local/bin/aitbc` → `python -m aitbc_cli.core.main` (fleet venv: `/opt/aitbc/venv`) |
| Root group | `cli/aitbc_cli/core/main.py` |
| Command groups | `cli/aitbc_cli/commands/` (one module or package per domain) |
| Shared helpers | `cli/aitbc_cli/utils/` (`output`, `http_client`, `error_handling`, wallet helpers) |

Groups and top-level commands are registered on the root `@click.group` in `main.py`. Most groups use **`LazyGroup` / `LazyCommand`** proxies so `aitbc --help` stays fast and survives missing optional dependencies.

```
User → click (main.py) → command module → AITBCHTTPClient / wallet / RPC → formatted output
```

Further reference: [CLICK_CLI.md](./CLICK_CLI.md), `docs/cli/commands/` per-command pages.

## Command Registration Flow

### 1. Implement the command in a group module

Commands live as Click decorators on a `@click.group()` in `cli/aitbc_cli/commands/<area>.py` (or a subpackage such as `market/offers.py` re-exported from `market/__init__.py`).

```python
# cli/aitbc_cli/commands/example.py
from __future__ import annotations

import click

from ..utils import output, success
from ..utils.error_handling import abort


@click.group(name="example")
def example():
    """Example command group."""


@example.command()
@click.option("--name", required=True, help="Name to greet")
@click.pass_context
def hello(ctx: click.Context, name: str):
    """Print a greeting."""
    success(f"Hello, {name}!")
    output({"name": name}, ctx.obj.get("output_format", "table"))
```

### 2. Wire the group in `main.py`

Add a lazy proxy next to the other groups:

```python
example = _lazy("aitbc_cli.commands.example", "example", name="example", group=True)
```

Attach it to the root CLI object (search for `cli.add_command` in `main.py`).

### 3. Optional: document the command

Add or update a page under `docs/cli/commands/` and link it from the feature index if the command is user-facing.

## Execution Flow

1. **Parse** — Click resolves global options (`--format`, `--debug`, config paths) on the root context (`ctx.obj`).
2. **Load** — First use of a group imports its module (or surfaces `_UnavailableCommand` with a clear error).
3. **Run** — The command callback calls services via `AITBCHTTPClient`, wallet loaders, or subprocess helpers.
4. **Output** — Use `output()`, `success()`, `warning()`, and `abort()` from `aitbc_cli.utils` instead of raw `print`/`sys.exit`.

## Adding a New Command

**Example: `aitbc example ping`**

1. Add `ping` as a subcommand on the `example` group (see snippet above).
2. For HTTP backends, read URLs from `get_config()` in `aitbc_cli.core.config` rather than hard-coding fleet hosts.
3. Expose `--format table|json` via `@OUTPUT_FORMAT_OPTION` where other commands in the group already do.
4. Run locally:

```bash
cd /opt/aitbc
source .venv/bin/activate   # after `poetry install`, or use /opt/aitbc/venv on fleet nodes
python -m aitbc_cli.core.main example hello --name dev
```

## Common Patterns

### HTTP service call

```python
from aitbc_cli.utils.http_client import AITBCHTTPClient, NetworkError
from aitbc_cli.core.config import get_config

config = get_config()
client = AITBCHTTPClient(base_url=config.coordinator_url, timeout=30)
result = client.get("/v1/market/offers")
```

### Wallet-backed request

Follow an existing command in the same domain (`market/offers.py`, `transactions.py`) for `--wallet` / signing conventions.

### Error handling

Use `abort(ctx, "message", from_exception=exc)` for user-visible failures; reserve bare `except` for optional dependency boundaries (see `LazyGroup._load`).

### Naming

- CLI group names use **hyphens** on the user-facing side (`agent-task`, `gpu-onchain`).
- Python modules use **underscores** (`agent_task.py`).

## Testing and Tooling

- **Unit tests:** `tests/cli/` — invoke commands with `click.testing.CliRunner` where possible.
- **Pre-commit:** `ruff` and `mypy` cover `cli/aitbc_cli/`; run on touched files before commit.
- **Generator / validator scripts** under `cli/tools/` may still reference older layouts — prefer copying an existing `aitbc_cli` command as the template.

## Resources

- User-facing CLI index: [CLICK_CLI.md](./CLICK_CLI.md)
- Contributing (venv): [../CONTRIBUTING.md](../CONTRIBUTING.md)
- Per-command reference: `docs/cli/commands/`
