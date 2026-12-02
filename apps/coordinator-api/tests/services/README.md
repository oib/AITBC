# Service Tests README

## Test Structure

This directory contains tests for the modularized service components:

### Certification Tests (`test_certification/`)
- `test_certification_system.py` - Tests for CertificationSystem
- `test_partnership_manager.py` - Tests for PartnershipManager
- `test_badge_system.py` - Tests for BadgeSystem

**Requirements:**
- Full AITBC environment with domain models
- aitbc package for logging
- pytest-asyncio for async tests

## Running Tests

### Prerequisites
Ensure you have the full AITBC environment set up with all dependencies:
```bash
cd /opt/aitbc
source venv/bin/activate  # or use your preferred environment
```

### Run tests with proper PYTHONPATH
```bash
cd /opt/aitbc/apps/coordinator-api
PYTHONPATH=/opt/aitbc/apps/coordinator-api/src:/opt/aitbc python3 -m pytest tests/services/ -v
```

### Run specific test suites
```bash
# Certification tests
PYTHONPATH=/opt/aitbc/apps/coordinator-api/src:/opt/aitbc python3 -m pytest tests/services/test_certification/ -v
```

## Test Coverage

These tests were created as part of the service modularization effort (Phase 2-3 of the refactoring plan). They provide:

- Integration tests for certification, partnership, and badge systems
- Coverage of key methods and initialization logic

The tests use mocking where appropriate to isolate components and test individual functionality.

## Current Status

- ✅ Test files created for all modularized components
- ✅ Test structure follows pytest best practices
- ⚠️ Tests require full AITBC environment to run (expected for integration tests)

## Removed in #3845

The `test_advanced_rl/` and `test_multi_modal_fusion/` suites were deleted
together with the dead `contexts/advanced_rl` and `contexts/multimodal`
services/domain/storage code they covered — nothing in production imported
those modules (the mounted `multi_modal_rl` router proxies to the AI
service over HTTP and never touched the fusion engine).

## Future Improvements

- Add CI/CD integration for automated test running
- Increase test coverage to 100% as per Phase 3 goals
- Add property-based tests where applicable
