# AITBC developer tasks.
#
# These wrap the commands in CONTRIBUTING.md so there is one place to look
# and one spelling to keep working.

# Detect the active project virtual environment. Poetry creates .venv by default; the
# deployment scripts create ./venv. Either works. Override with `make PYTHON=...`.
PYTHON ?= $(shell \
	if [ -x ./.venv/bin/python ]; then echo ./.venv/bin/python; \
	elif [ -x ./venv/bin/python ]; then echo ./venv/bin/python; \
	else command -v python3; fi)

.PHONY: help lint lint-strict lint-report c901-ratchet except-ratchet coverage-ratchet critical-path-tests module-size-ratchet no-float-money noqa-comments bandit typecheck test test-smoke test-shell test-integration test-e2e test-apps test-cli test-governance test-migrations-slow test-required test-nightly test-suite-parity test-collection live-dry-run readiness openapi openapi-check version-check ci

help:
	@echo "make lint            ruff over the repo, fail on any finding (the CI lint gate)"
	@echo "make lint-report     ruff over the repo, report findings without failing (local convenience)"
	@echo "make c901-ratchet    fail if cyclomatic complexity grows vs scripts/ci/c901-baseline.txt"
	@echo "make except-ratchet   fail if BLE001/S110 counts grow vs scripts/ci/except-baseline.txt"
	@echo "make coverage-ratchet fail if coverage drops below scripts/ci/coverage-baseline.txt on money/consensus paths"
	@echo "make module-size-ratchet  fail if a new .py file exceeds 2000 lines vs scripts/ci/module-size-baseline.txt"
	@echo "make critical-path-tests  fail if critical-path modules lose test coverage vs scripts/ci/critical-paths.txt"
	@echo "make typecheck       mypy over all clean apps (the CI type gate)"
	@echo "make test            unit tests (fast, no external services)"
	@echo "make test-smoke      smoke tests (import production modules, no services)"
	@echo "make test-shell      sandboxed shell regression tests (no services)"
	@echo "make test-integration integration tests (requires coordinator/blockchain services)"
	@echo "make test-e2e        end-to-end workflow tests (requires a running environment)"
	@echo "make test-apps       coordinator and blockchain-node app tests"
	@echo "make test-cli        CLI tests"
	@echo "make no-float-money  check for float money violations"
	@echo "make noqa-comments   fail on noqa directives carrying rationale text (#4054)"
	@echo "make live-dry-run    live scenario dry-run"
	@echo "make test-governance just the governance suite (a bare pytest also covers it)"
	@echo "make test-required   the required PR gate: every fast-classified suite, one pytest run"
	@echo "make test-nightly    the scheduled sweep: fast + nightly suites, manual dirs excluded"
	@echo "make test-suite-parity  fail if a testpaths entry is classified for no gate"
	@echo "make test-collection  collect-only pass over the required gate from the repo root"
	@echo "make test-migrations-slow  the ~15 min whole-chain alembic downgrade/upgrade sweep"
	@echo "make openapi         regenerate docs/api/*-openapi.json from the running apps"
	@echo "make openapi-check   fail if the committed specs differ from what the apps produce"
	@echo "make version-check   verify all version references match aitbc/_version.py"
	@echo "make ci              run the lint/type/test/drift/version gates"

lint: lint-strict

lint-strict:
	$(PYTHON) -m ruff check .

lint-report:
	$(PYTHON) -m ruff check . --exit-zero

c901-ratchet:
	PYTHON=$(PYTHON) bash scripts/ci/check-c901-ratchet.sh

except-ratchet:
	PYTHON=$(PYTHON) bash scripts/ci/check-except-ratchet.sh

module-size-ratchet:
	$(PYTHON) scripts/ci/check-module-size.py

coverage-ratchet:
	PYTHON=$(PYTHON) bash scripts/ci/check-coverage-ratchet.sh
critical-path-tests:
	bash scripts/ci/check-critical-path-tests.sh

bandit:
	PYTHON=$(PYTHON) bash scripts/ci/check-bandit.sh

no-float-money:
	$(PYTHON) scripts/lint/no_float_money.py

noqa-comments:
	$(PYTHON) scripts/ci/check-noqa-comments.py --all

typecheck:
	PYTHON=$(PYTHON) bash scripts/ci/mypy-precommit.sh

test:
	bash scripts/ci/pytest-gate.sh $(PYTHON) -m pytest tests/unit mcp-server/tests -q

# Smoke tests import production modules in fresh subprocesses to catch import-time failures.
test-smoke:
	$(PYTHON) -m pytest tests/smoke -q

# Integration tests exercise multiple services; they expect a reachable coordinator API,
# blockchain RPC, and (for some tests) Redis/PostgreSQL as configured in the environment.
test-integration:
	$(PYTHON) -m pytest tests/integration -q

# E2E tests run full workflows against a running AITBC environment.
test-e2e:
	$(PYTHON) -m pytest tests/e2e -q

test-apps:
	PYTHONPATH=apps/blockchain-node/src $(PYTHON) -m pytest -q \
		--deselect=apps/coordinator-api/tests/test_phase8_integration.py \
		--deselect=apps/coordinator-api/tests/test_zk_receipt.py \
		apps/coordinator-api/tests/test_*.py \
		apps/coordinator-api/tests/integration \
		apps/blockchain-node/tests

test-cli:
	$(PYTHON) -m pytest -q cli/tests tests/cli tests/test_cli_docs_sync.py tests/test_syspath_hygiene.py

live-dry-run:
	WALLET_URL=http://127.0.0.1:1 BLOCKCHAIN_RPC_URL=http://127.0.0.1:1 bash scripts/ci/live-scenario-dry-run.sh

# Host readiness gate — role-aware service check + env-placeholder scan
# (#1050). Was run by nothing; only a unit test imported it.
readiness:
	$(PYTHON) scripts/check-production-readiness.py

# A convenience for running one suite, not a workaround any more. This used to be the only
# way governance ran: it and apps/coordinator-api mapped governance_profiles, proposals,
# votes, dao_treasury and transparency_reports onto SQLModel's process-global metadata with
# different columns on each side, importing both raised InvalidRequestError, and the suite
# stayed out of `testpaths` because of it. Fixed in V23-72 and V23-73; `apps/governance/tests`
# has been in `testpaths` since, so a bare `pytest` covers it. (`make test` does not -- that
# target runs tests/unit only.)
test-governance:
	$(PYTHON) -m pytest apps/governance/tests -q

# The whole-chain alembic downgrade/upgrade sweep (plus any future slow-marked
# coordinator migration test) takes ~15 min and sits behind the slow marker so
# the default gates stay fast; this is the only way it runs.
test-migrations-slow:
	$(PYTHON) -m pytest apps/coordinator-api/tests/integration/test_migrations.py -m slow -q

# Sandboxed shell regression tests (link-systemd, update.sh, memory-monitor,
# energy rate refresher). They build their fixtures in scratch dirs and need
# no services; without a caller a later regression would go unseen (#1001).
test-shell:
	bash scripts/testing/test_disabled_services_guard.sh
	bash scripts/testing/test_link_systemd_preserve.sh
	bash scripts/testing/test_coldstart_backup_race.sh
	bash scripts/testing/test_pytest_gate_names_collection_errors.sh

# The required PR gate — one pytest run over every suite classified `fast`
# in scripts/ci/test_suites.py, plus the repo-root hygiene modules and the
# live-service deselects the same file emits. This used to be a hardcoded
# list (`test-critical`) that silently skipped seven classified-fast suites
# (the app smoke tests) for a release cycle; deriving the args from the
# classification makes that drift impossible. The granular targets above
# (test / test-apps / test-cli / test-governance) stay for local runs.
# PYTHONPATH reaches aitbc_chain for blockchain-node tests;
# API_KEY_STORAGE_PATH keeps the auth-module imports off /var/lib/aitbc.
# The dead-endpoint URLs for CLI tests live in those suites' conftests —
# a global override would break coordinator/payment tests that expect the
# conftest defaults.
test-required:
	API_KEY_STORAGE_PATH=$${TMPDIR:-/tmp}/aitbc-test-api-keys.json \
	PYTHONPATH=apps/blockchain-node/src \
	bash scripts/ci/pytest-gate.sh $(PYTHON) -m pytest -q $(shell $(PYTHON) scripts/ci/test_suites.py fast)

# The scheduled sweep: every offline-safe suite (fast + nightly classes), with
# manual-only dirs — live fleet, load, browser UI — excluded via --ignore.
# The dir list comes from the same classification the parity guard checks.
test-nightly:
	bash scripts/ci/pytest-gate.sh $(PYTHON) -m pytest -q $(shell $(PYTHON) scripts/ci/test_suites.py nightly)

# Fails when a testpaths entry is classified for no gate — or a classified
# path disappears without the classification being updated.
test-suite-parity:
	$(PYTHON) scripts/ci/check_test_suite_parity.py

# Collect-only pass over the required gate's args from the repo root —
# catches rootdir-dependent imports (``from tests.x import``) that run fine
# from an app directory but error under ``make test-required`` (#4237).
test-collection:
	$(PYTHON) scripts/ci/check_test_collection.py

# docs/api/ is generated, not written. Regenerate rather than editing a spec by hand.
openapi:
	$(PYTHON) scripts/extract_openapi_specs.py

# The drift guard. docs/api/ and docs/openapi/ used to hold two sets of specs for the same
# services with nothing saying which was current -- the coordinator ones had diverged to
# the point of sharing a single path out of 354. Regenerating and diffing means a spec
# cannot silently fall behind the app again.
#
# The check lives in a script rather than here because a pre-commit hook now runs it too
# (V23-82), and because it no longer works by regenerating in place and asking git what
# changed -- that made asking the question rewrite the answer.
openapi-check:
	@PYTHON="$(PYTHON)" bash scripts/ci/check-openapi-drift.sh

version-check:
	$(PYTHON) scripts/ci/check-version-consistency.py

ci: lint-strict c901-ratchet except-ratchet coverage-ratchet critical-path-tests module-size-ratchet no-float-money noqa-comments bandit typecheck test-required test-shell test-suite-parity test-collection live-dry-run openapi-check version-check
ci: lint-strict c901-ratchet except-ratchet critical-path-tests no-float-money noqa-comments bandit typecheck test-required test-suite-parity test-collection live-dry-run openapi-check version-check
