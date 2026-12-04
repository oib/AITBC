# AITBC Test Suite

The repo-wide pytest suite: unit, integration, e2e, security, load, and
property tests for the `aitbc` platform. Per-app suites live next to their
code under `apps/<app>/tests/` and are collected by the same pytest run.

## Layout

```
tests/
├── conftest.py / conftest_sqlite.py / conftest_testcontainers.py
├── unit/            # fast isolated unit tests
├── integration/     # cross-component tests (services may be required)
├── e2e/             # end-to-end flows
├── security/        # auth, rate-limit, and security-control tests
├── load/            # Locust load tests (test_api_load.py is canonical)
├── smoke/           # fresh-subprocess import smoke tests
├── core/            # core library tests
├── property_tests/  # hypothesis property tests
├── cli/             # CLI command tests
├── coordinator/ services/ contract_tests/ cross_phase/
│                   # domain-grouped suites
├── agent/ api/ escrow_e2e/ ops/ shop_gate/ ui-accessibility/ harness/
└── fixtures/        # shared fixture modules (not test files)
```

`apps/<app>/tests/` mirrors this for each deployable app; `cli/tests/`
covers the `aitbc` CLI. The authoritative collection list is
`testpaths` in `pyproject.toml` — a suite is only collected if its
directory is listed there.

## Configuration

Pytest is configured in `pyproject.toml` under
`[tool.pytest.ini_options]` — there is no `pytest.ini`. Notable settings:

- `asyncio_mode = "auto"` — async tests need no marker
- `addopts` includes `--strict-markers --strict-config --import-mode=importlib`
- `timeout = 60` per test
- `pythonpath` puts the repo root and every `apps/*/src` on `sys.path`

Registered markers include `unit`, `integration`, `e2e`, `security`,
`contract`, `slow`, `smoke`, `external`, `blockchain`, `postgres`,
`redis`, `requires_redis`, `requires_postgres`, `requires_genesis`, and
`flaky(reruns, ...)`.

## Setup

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt -r requirements-test.txt
```

Some suites need live services and self-skip without them
(`requires_redis`, `requires_postgres`, `requires_genesis`).

## Running

```bash
pytest                        # everything in testpaths
pytest tests/unit             # one directory
pytest -m unit                # by marker
pytest -m "not slow"          # skip slow tests
pytest -n auto                # parallel (pytest-xdist)
pytest --lf                   # last-failed rerun

# Coverage (config lives in pyproject [tool.coverage.*])
pytest --cov=aitbc --cov=apps --cov=packages --cov-report=term-missing

# Load tests — canonical entry is tests/load/test_api_load.py
scripts/testing/run_load_tests.sh
```

## CI

The Gitea Actions workflows under `.gitea/workflows/` run the relevant
slices; the full suite is the pre-merge gate. For docs on the test
infrastructure see `docs/testing/`.
