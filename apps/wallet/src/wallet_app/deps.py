from __future__ import annotations

import threading
from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import Depends, Request

from aitbc.auth import APIKeyAuthenticator

from .keystore.persistent_service import PersistentKeystoreService
from .ledger_mock import SQLiteLedgerAdapter
from .receipts.service import ReceiptVerifierService
from .settings import Settings, settings


def get_settings() -> Settings:
    return settings


async def require_admin_api_key(
    request: Request,
    config: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """Require an API key for admin/minting endpoints.

    In production, set WALLET_API_KEY and pass it as the X-API-Key header.
    The legacy COORDINATOR_API_KEY fallback only survives outside the
    fail-closed gate (production / REQUIRE_WALLET_API_KEY=1 refuses it,
    #1857).
    """
    authenticator = APIKeyAuthenticator(
        expected_key=config.api_key,
        auth_enabled=config.auth_enabled,
        header_name="X-API-Key",
        success_role="admin",
    )
    return await authenticator(request)


def get_receipt_service(
    config: Annotated[Settings, Depends(get_settings)],
) -> Iterator[ReceiptVerifierService]:
    service = ReceiptVerifierService(
        coordinator_url=config.coordinator_base_url,
        api_key=config.coordinator_api_key,
        trusted_key_ids=config.trusted_receipt_key_id_set,
    )
    try:
        yield service
    finally:
        service.close()


# #3308: one keystore/ledger per process, not per request. Per-request
# construction meant the service's threading.Lock serialized nothing across
# requests and _init_database (DDL + chmod) ran on every call.
_keystore_instance: PersistentKeystoreService | None = None
_keystore_lock = threading.Lock()
_ledger_instance: SQLiteLedgerAdapter | None = None
_ledger_lock = threading.Lock()


def get_keystore(config: Annotated[Settings, Depends(get_settings)]) -> PersistentKeystoreService:
    global _keystore_instance
    if _keystore_instance is None:
        with _keystore_lock:
            if _keystore_instance is None:
                _keystore_instance = PersistentKeystoreService(db_path=config.ledger_db_path.parent / "keystore.db")
    return _keystore_instance


def get_ledger(config: Annotated[Settings, Depends(get_settings)]) -> SQLiteLedgerAdapter:
    global _ledger_instance
    if _ledger_instance is None:
        with _ledger_lock:
            if _ledger_instance is None:
                _ledger_instance = SQLiteLedgerAdapter(config.ledger_db_path)
    return _ledger_instance
