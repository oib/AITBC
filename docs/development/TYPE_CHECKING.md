# Type Checking Status

**Last Updated**: 2026-09-05
**MyPy Version**: 2.1.0

## Overview

This document tracks type checking debt across the AITBC codebase. The goal is 100% MyPy compliance with zero `# mypy: ignore-errors` comments.

## Current Status

**✅ MyPy baseline cleared** - All 56 previously baselined errors in the clean apps have been fixed. `make typecheck` now reports 0 known errors on a fresh cache.

Introduced typed protocols for the shared attributes and methods:

- `apps/blockchain-node/src/aitbc_chain/sync_base.SyncBase` — used by `BulkSyncMixin`, `StateSyncMixin`, `BlockImportMixin` (concrete implementation in `ChainSync`).
- `apps/blockchain-node/src/aitbc_chain/cross_chain/bridge_base.BridgeBase` — used by `BridgeTransferMixin`, `BridgeValidatorMixin`, `BridgeFinalityMixin` (concrete implementation in `CrossChainBridge`).

## Remaining Line-Level Ignores

A small number of targeted `# type: ignore[code]` comments remain for SQLModel/SQLAlchemy expression construction, `unreachable` defensive branches, and `hex()`/`first()` return narrowing. They are documented below:

| File | Line | Code | Reason |
|------|------|------|--------|
| `sync_bulk.py` | 123 | `no-any-return` | `data["blocks"]` returns `Any` from `resp.json()`. |
| `sync_block_import.py` | 200, 211 | `attr-defined` | SQLModel column `in_()` not exposed as a typed attribute. |
| `sync_block_import.py` | 354, 361 | `union-attr` | `bytes.hex()` may be called on `None` in fallback paths. |
| `bridge_finality.py` | 32, 79 | `no-any-return` | `session.exec(...).first()` returns `Any`. |
| `bridge_finality.py` | 225 | `method-assign` | Runtime monkey-patch of `MerklePatriciaTrie.get_root` for state-root verification. |
| `bridge_transfer.py` | 270 | `attr-defined` | SQLModel column `in_()` not exposed as a typed attribute. |
| `bridge_validator.py` | 91, 302 | `attr-defined` | SQLModel column `desc()` not exposed as a typed attribute. |

The 2026-09-05 cleanup added a few more SQLAlchemy and `unreachable` ignores in `acceptance_sweeper.py`, `settlement_reconciler.py`, `dashboard.py`, `gpu_market.py`, `exchange_island.py`, and `ai.py`. All are narrow and tied to SQLModel expression methods or defensive runtime branches that mypy cannot prove are safe.

### Previously Fixed Files (v0.4.23)

#### apps/blockchain-node/src/aitbc_chain/rpc/router.py

- **Status**: ✅ Fixed - Removed stale `# mypy: ignore-errors`
- **Action**: File now passes MyPy with 0 errors
- **Date**: 2026-06-16

#### apps/blockchain-node/src/aitbc_chain/rpc/gpu_resources.py

- **Status**: ✅ Clean - Never had ignore comment
- **Action**: Verified clean, no changes needed
- **Date**: 2026-06-16

## MyPy Configuration

Current strict mode settings (pyproject.toml):

```toml
[tool.mypy]
python_version = "3.13"
strict = true
extra_checks = true
warn_return_any = true
warn_unused_configs = true
```

Exclusions:

- Tests and migrations excluded from strict checking
- External libraries (torch, web3, eth_account, sqlalchemy) ignore missing imports

## Type Checking Commands

### Check specific application

```bash
cd /opt/aitbc
find apps/APP_NAME/src -name "*.py" -path "*/src/*" | xargs ./venv/bin/python -m mypy --show-error-codes
```

### Check all applications

```bash
cd /opt/aitbc
# The authoritative clean-app list is the APPS array in
# scripts/ci/mypy-precommit.sh — keep this loop in sync with it.
for app in coordinator-api blockchain-node pool-hub edge wallet agent-coordinator market api-gateway blockchain-event-bridge blockchain-explorer miner zk-circuits; do
  echo "=== $app ==="
  find apps/$app/src -name "*.py" -path "*/src/*" 2>/dev/null | xargs ./venv/bin/python -m mypy --show-error-codes 2>&1 | grep "error:" | wc -l
done
# cli/ and the top-level aitbc/ package are checked too — see the same APPS list.
```

### Check specific file

```bash
./venv/bin/python -m mypy --show-error-codes apps/blockchain-node/src/aitbc_chain/rpc/router.py
```

### Find all files with type ignores

```bash
grep -r "# mypy: ignore-errors" --include="*.py" /opt/aitbc/apps /opt/aitbc/aitbc
```

## Common Type Fix Patterns

### SQLModel/SQLAlchemy Issues

- Use `scalars().all()` instead of `.all()` for query results
- Cast Row results to proper types with `cast(dict[str, Any], result)`
- Add explicit type annotations to dict comprehensions
- Use `col(Model.column)` for Python-typed columns in where clauses

### Cryptography Library

- Use `# type: ignore[union-attr]` for key type variations
- Use `isinstance(key, RSAPublicKey)` narrowing before calling methods
- Use `# type: ignore[arg-type,union-attr,call-arg]` for complex crypto operations

### FastAPI/Decorators

- Use `# type: ignore[untyped-decorator]` for FastAPI decorators
- Add type hints to dependency injection functions

### Redis Type Issues

- Convert bytes/str unions explicitly: `[str(m) for m in results]`
- Use explicit dict comprehensions with type annotations

### External Library Stubs

- Add `# type: ignore[import-not-found]` for missing stubs
- Install stub packages if available (types-*)
- Document justified ignores for unsupported libraries

## CI/CD Integration

### Pre-commit Hook

The `.pre-commit-config.yaml` `mypy-apps` hook (`scripts/ci/mypy-precommit.sh`) checks the clean-app list in its `APPS` array — coordinator-api, blockchain-node, pool-hub, edge, wallet, agent-coordinator, market, api-gateway, blockchain-event-bridge, blockchain-explorer, miner, zk-circuits, plus `cli/` and `aitbc/` — against `scripts/ci/mypy-baseline.txt` (currently empty, so it is a plain gate).

### CI Gate

- MyPy must pass for all applications before merge
- New `# mypy: ignore-errors` comments require documentation in this file
- Type checking debt tracked in release notes

## Guidelines for Developers

### When Adding Type Ignores

1. **Try to fix first**: Add type annotations, refactor, or use proper casts
2. **Document the reason**: Add comment explaining why ignore is necessary
3. **Update this file**: Add entry to "Current Files with Type Ignores" section
4. **Set target date**: When will this be fixed?
5. **Use specific error codes**: Prefer `# type: ignore[error-code]` over blanket ignore

### When Fixing Type Errors

1. **Run MyPy with error codes**: `mypy --show-error-codes file.py`
2. **Identify error category**: Use error code to determine fix strategy
3. **Apply appropriate fix**: Reference "Common Type Fix Patterns" above
4. **Verify fix**: Run MyPy again to confirm error resolved
5. **Update this file**: Remove entry from "Current Files with Type Ignores"

### Type Checking Best Practices

1. **Add type hints to all new functions**: Always specify return types
2. **Use `-> None` for void functions**: Explicit is better than implicit
3. **Avoid `Any` type**: Use specific types or `Unknown` when necessary
4. **Enable strict mode locally**: Use `# type: strict` for critical modules
5. **Run MyPy during development**: Use `mypy --follow-imports=skip <file>`

## References

- [MyPy Documentation](https://mypy.readthedocs.io/)
- [PEP 484 - Type Hints](https://www.python.org/dev/peps/pep-0484/)
- [PEP 561 - Distribution of Type Information](https://www.python.org/dev/peps/pep-0561/)
- [AITBC Release Notes](../releases/README.md) - Current release documentation

---

*Last updated: 2026-06-16*
*Version: 1.0*
*Status: Active tracking*
