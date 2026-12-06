# Contributing to AITBC

Thanks for your interest in contributing. AITBC is a Python 3.13 monorepo of FastAPI microservices, a CLI, and shared libraries for a decentralized AI-compute market.

## Quick setup

```bash
# 1. Clone
git clone https://github.com/oib/aitbc.git /opt/aitbc
cd /opt/aitbc

# 2. Install dependencies (Poetry)
pip install poetry
poetry install

# 3. Activate the project venv
source .venv/bin/activate || true
```

## Branch and commit conventions

Create a feature branch from `main`:

```bash
git checkout -b AITBC-<number>-<short-description>
```

Use [Conventional Commits](https://www.conventionalcommits.org/) with the ledger issue reference inline when the change tracks one:

```text
type(scope): #<issue> short description
```

Example: `fix(wallet): #4230 probe pending mints via /rpc/mempool?nonce_view=true`

Commits that land on `main` carry `Refs #<issue>` in the body so the issue ledger links the change (#4277 removed the dead `.github/scripts/check-commit-format.sh`, which enforced a `[ABS-XXX]` SAFe format no commit has ever used).

Keep the commit history linear. Rebase onto `main` before pushing:

```bash
git fetch origin
git rebase origin/main
git push --force-with-lease
```

## Validation before pushing

Run the relevant checks for the code or docs you touched:

```bash
# Python lint and type check
./venv/bin/python -m ruff check .
./venv/bin/python -m mypy --show-error-codes aitbc/

# Unit tests
./venv/bin/python -m pytest tests/unit -q

# The governance suite needs its own process -- it and coordinator-api map the same
# table names onto SQLModel's global metadata, so the two cannot be imported together.
make test-governance

# The whole-chain migration downgrade/upgrade sweep is slow-marked and takes ~15 min
make test-migrations-slow

# Docs link check (required for any docs change)
bash scripts/validate_docs.sh

# The published API specs still match the apps. A pre-commit hook runs this whenever a
# commit touches code the specs are built from, so it is rarely needed by hand -- but
# `docs/api/*-openapi.json` is generated, and `make openapi` is the only way to change it.
make openapi-check

# Markdown lint for touched files
npx -y markdownlint-cli <file-or-dir>
```

## Code guidelines

- **Python**: target 3.13, line length 127, use `ruff` for linting.
- **Money**: use `Decimal` everywhere in wallet, market, trading, and pool-hub code. Never `float`.
- **Dependencies**: do not add new dependencies without a clear justification and approval.
- **Security**: do not commit secrets, API keys, or `.env` files.
- **Tests**: non-trivial logic should include a test. Trivial one-liners do not.

## Pull requests

1. Use the PR template in `.github/pull_request_template.md`.
2. Ensure the branch is up to date with `main` and CI is green.
3. Merge via "Rebase and merge" only.

## Documentation

- For the current port and service reference, see [`reference/SERVICE_PORTS.md`](reference/SERVICE_PORTS.md).
- For CLI usage, see [`cli/README.md`](cli/README.md).
- For setup and node roles, see [`getting-started/README.md`](getting-started/README.md).
