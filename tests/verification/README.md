# Testing Scripts

**Last Updated**: 2026-12-22

Legacy integration helpers and one-off probes for blockchain import, payments, and client
registration. Most modules are **production-host gated** — see `conftest.py` (skipped unless
`AITBC_VERIFICATION_OPT_IN=1`).

## Running (dev node)

Full pytest suites belong on **node2** (`ssh node2`, checkout `/opt/aitbc`). Use the fleet
venv and explicit module invocation:

```bash
export TMPDIR=/nvme-tmp/ptmp   # inside the node2 container — keeps tmpfs pressure down
/opt/aitbc/venv/bin/python -m pytest tests/verification/ -q
```

For repo-wide verification before push, coders use the staging wrapper
`tasks/_source/verify-node2.sh` from the IDE host (archives the tree on node2, runs pytest +
optional mutation). The IDE host itself is read-only for heavy test tiers — do not run large
suites locally.

## Test Scripts

### Block Import Tests
- **test_block_import.py** - Main block import endpoint test
- **test_block_import_complete.py** - Comprehensive block import test suite
- **test_simple_import.py** - Simple block import test
- **test_tx_import.py** - Transaction import test
- **test_tx_model.py** - Transaction model validation test
- **test_minimal.py** - Minimal test case
- **test_model_validation.py** - Model validation test

### Payment Tests
- **test_payment_integration.py** - Payment integration test suite
- **test_payment_local.py** - Local payment testing

### Test Runners
- **run_test_suite.py** - Main test suite runner
- **run_tests.py** - Simple test runner
- **register_test_clients.py** - Register test clients for testing

## Usage

Prefer pytest collection over ad-hoc `python3 test_*.py` unless a script documents its own env:

```bash
/opt/aitbc/venv/bin/python -m pytest tests/verification/test_minimal.py -q
```

Some scripts require specific environment setup or configuration.
