"""Pins for #3289 — trading transactions-router stub routes and filter answers.

Five routes answered 200 with fabricated "not found"/empty payloads for any
input: ``/v1/blocks/{id}``, ``/v1/transactions/{hash}``,
``/v1/explorer/transactions/{hash}``, ``/v1/receipts``,
``/v1/explorer/receipts``. ``GET /v1/transactions`` answered 200 ``[]`` to an
invalid ``status``/``transaction_type``/``action``. The stubs are removed
(framework 404) and bad filters now answer 422.
"""

from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ROUTER = REPO / "apps" / "trading" / "src" / "trading_service" / "routers" / "transactions.py"
SPEC = REPO / "docs" / "api" / "trading-openapi.json"

REMOVED_PATHS = [
    "/v1/blocks/{block_id}",
    "/v1/transactions/{tx_hash}",
    "/v1/explorer/transactions/{tx_hash}",
    "/v1/receipts",
    "/v1/explorer/receipts",
]


def test_stub_handlers_gone_from_router_source() -> None:
    text = ROUTER.read_text()
    for fn in ("get_block(", "get_receipts(", "get_receipts_v1(", "get_transaction(", "get_transaction_explorer("):
        assert f"def {fn}" not in text, f"stub handler {fn} still defined"
    for path in REMOVED_PATHS:
        assert f'"{path}"' not in text and f"'{path}'" not in text


def test_stub_paths_absent_from_openapi_spec() -> None:
    spec = json.loads(SPEC.read_text())
    for path in REMOVED_PATHS:
        assert path not in spec["paths"], f"{path} still in trading-openapi.json"
    # the real block-list routes stay
    assert "/v1/blocks" in spec["paths"]
    assert "/v1/explorer/blocks" in spec["paths"]


def test_get_transactions_source_validates_filters() -> None:
    text = ROUTER.read_text()
    assert "status_code=422" in text
    # the old silent-empty path must be gone
    assert "except ValueError:\n        return []" not in text


def test_no_fabricated_not_found_payloads() -> None:
    text = ROUTER.read_text()
    assert '"Block not found"' not in text
    assert '"Transaction not found"' not in text
    assert '"receipts": []' not in text
