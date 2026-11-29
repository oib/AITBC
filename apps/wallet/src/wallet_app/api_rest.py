from __future__ import annotations

import asyncio
import base64
import os
import sqlite3
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status

from aitbc.aitbc_logging import get_logger
from aitbc.operations import BeginStatus, OperationLedger, request_hash
from aitbc.rate_limiting import rate_limit
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.utils import format_ait

from aitbc.utils.validation import validate_address
from eth_utils import to_checksum_address

from .deps import get_keystore, get_ledger, get_receipt_service, require_admin_api_key
from .rpc_parse import parse_account_balance
from .settings import settings
from .keystore.persistent_service import (
    InvalidSecretKeyError,
    PasswordPolicyError,
    PersistentKeystoreService,
    WalletExistsError,
)
from .ledger_mock import SQLiteLedgerAdapter

# Temporarily disable multi-chain imports
# from .chain.manager import ChainManager, chain_manager
# from .chain.multichain_ledger import MultiChainLedgerAdapter
# from .chain.chain_aware_wallet_service import ChainAwareWalletService
from .models import (
    ReceiptVerificationListResponse,
    ReceiptVerifyResponse,
    WalletCreateRequest,
    WalletCreateResponse,
    WalletDescriptor,
    WalletListResponse,
    WalletSignRequest,
    WalletSignResponse,
    WalletTransactionRequest,
    WalletTransactionResponse,
    WalletUnlockRequest,
    WalletUnlockResponse,
    from_validation_result,
)
from .receipts.service import (
    ReceiptTrustNotConfigured,
    ReceiptUpstreamError,
    ReceiptValidationResult,
    ReceiptVerifierService,
)

# Temporarily disable multi-chain imports to match deps.py
# from .chain.manager import ChainManager, chain_manager
# from .chain.multichain_ledger import MultiChainLedgerAdapter
# from .chain.chain_aware_wallet_service import ChainAwareWalletService
from .security import wipe_buffer

logger = get_logger(__name__)

# Expected failure surface for the fallbacks below: address canonicalization
# (ValueError/TypeError), blockchain-RPC HTTP I/O (httpx), and sqlite
# operation-ledger errors. RuntimeError covers abort-style raises; genuine
# BaseExceptions still propagate (#1862).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
    sqlite3.Error,
)


_operations_ledger: OperationLedger | None = None


def get_operations_ledger() -> OperationLedger:
    """The wallet's operation ledger — one durable row per Idempotency-Key.

    A broadcast that times out may or may not have landed, so wallet send
    operations run with ``allow_adopt=False`` and terminal failure handling:
    ambiguous outcomes become ``uncertain`` and require operator resolution
    rather than risking a double-send.
    """
    global _operations_ledger
    if _operations_ledger is None:
        db_path = os.getenv("WALLET_OPERATIONS_DB") or str(settings.ledger_db_path.parent / "wallet_operations.db")
        _operations_ledger = OperationLedger(db_path, service="wallet")
    return _operations_ledger


router = APIRouter(tags=["wallets", "receipts"])


def _result_to_response(result: ReceiptValidationResult) -> ReceiptVerifyResponse:
    payload = from_validation_result(result)
    return ReceiptVerifyResponse(result=payload)


@router.get(
    "/receipts/{job_id}",
    response_model=ReceiptVerifyResponse,
    summary="Verify latest receipt for a job",
)
@rate_limit(rate=200, per=60)
def verify_latest_receipt(
    request: Request,
    job_id: str,
    service: Annotated[ReceiptVerifierService, Depends(get_receipt_service)],
) -> ReceiptVerifyResponse:
    try:
        result = service.verify_latest(job_id)
    except ReceiptTrustNotConfigured as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ReceiptUpstreamError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="receipt service unavailable") from exc
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="receipt not found")
    return _result_to_response(result)


@router.get(
    "/receipts/{job_id}/history",
    response_model=ReceiptVerificationListResponse,
    summary="Verify all historical receipts for a job",
)
@rate_limit(rate=200, per=60)
def verify_receipt_history(
    request: Request,
    job_id: str,
    service: Annotated[ReceiptVerifierService, Depends(get_receipt_service)],
) -> ReceiptVerificationListResponse:
    try:
        results = service.verify_history(job_id)
    except ReceiptTrustNotConfigured as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ReceiptUpstreamError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="receipt service unavailable") from exc
    items = [from_validation_result(result) for result in results]
    return ReceiptVerificationListResponse(items=items)


@router.get("/wallets", response_model=WalletListResponse, summary="List wallets")
@rate_limit(rate=200, per=60)
def list_wallets(
    request: Request,
    keystore: Annotated[PersistentKeystoreService, Depends(get_keystore)],
    ledger: Annotated[SQLiteLedgerAdapter, Depends(get_ledger)],
    _admin: Annotated[None, Depends(require_admin_api_key)],
) -> WalletListResponse:
    descriptors = []
    for record in keystore.list_records():
        ledger_record = ledger.get_wallet(record.wallet_id)
        keystore_meta = record.metadata if isinstance(record.metadata, dict) else {}
        ledger_meta = ledger_record.metadata if (ledger_record and isinstance(ledger_record.metadata, dict)) else {}
        meta = {**ledger_meta, **keystore_meta}
        chain_id = meta.get("chain_id", os.getenv("CHAIN_ID", "")) if isinstance(meta, dict) else os.getenv("CHAIN_ID", "")
        descriptors.append(
            WalletDescriptor(
                wallet_id=record.wallet_id,
                chain_id=chain_id,
                public_key=record.public_key,
                address=None,
                metadata=meta if isinstance(meta, dict) else {},
            )
        )

    return WalletListResponse(items=descriptors)


@router.post("/wallets", response_model=WalletCreateResponse, status_code=status.HTTP_201_CREATED, summary="Create wallet")
@rate_limit(rate=50, per=60)
async def create_wallet(
    request: Request,
    wallet_request: WalletCreateRequest,
    keystore: Annotated[PersistentKeystoreService, Depends(get_keystore)],
    ledger: Annotated[SQLiteLedgerAdapter, Depends(get_ledger)],
    _admin: Annotated[None, Depends(require_admin_api_key)],
) -> WalletCreateResponse:
    try:
        secret = base64.b64decode(wallet_request.secret_key) if wallet_request.secret_key else None
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid base64 secret") from exc

    # Include chain_id in metadata
    metadata = wallet_request.metadata.copy()
    metadata["chain_id"] = wallet_request.chain_id

    try:
        ip_address = request.client.host if request.client else "unknown"
        record = await asyncio.to_thread(
            keystore.create_wallet,
            wallet_id=wallet_request.wallet_id,
            password=wallet_request.password,
            secret=secret,
            metadata=metadata,
            ip_address=ip_address,
        )
    except WalletExistsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"reason": "wallet_exists", "message": str(exc)},
        ) from exc
    except PasswordPolicyError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"reason": "password_too_weak", "message": str(exc)},
        ) from exc
    except InvalidSecretKeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"reason": "invalid_secret_key", "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"reason": "invalid_request", "message": str(exc)},
        ) from exc

    # The keystore's record.metadata is authoritative: it carries the
    # chain-registration outcome (chain_registered/chain_status/
    # chain_error/chain_balance) that caller-supplied metadata must not
    # override (#3298). The JSON-RPC surface already does this.
    record_metadata = record.metadata if isinstance(record.metadata, dict) else metadata
    await asyncio.to_thread(ledger.upsert_wallet, record.wallet_id, record.public_key, record_metadata)
    await asyncio.to_thread(ledger.record_event, record.wallet_id, "created", {"metadata": record_metadata})
    logger.info("Created wallet", extra={"wallet_id": record.wallet_id, "chain_id": wallet_request.chain_id})
    wallet = WalletDescriptor(
        wallet_id=record.wallet_id,
        chain_id=wallet_request.chain_id,
        public_key=record.public_key,
        address=None,
        metadata=record_metadata,
    )
    return WalletCreateResponse(wallet=wallet)


def _fetch_account_balance(address: str, chain_id: str) -> tuple[int, str]:
    """Chain balance for ``address``; raises 502 on any RPC failure so an
    outage never reads as zero (#3295). 404/204 is a genuine zero — the
    account was never created on-chain."""
    import httpx as _httpx

    from .settings import settings as _settings

    try:
        resp = _httpx.get(f"{_settings.blockchain_rpc_url}/rpc/account/{address}", timeout=5)
    except _OPS_ERRORS as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"reason": "chain_rpc_unreachable", "message": str(exc)},
        ) from exc

    if resp.status_code == 200:
        try:
            data = resp.json()
        except _OPS_ERRORS as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"reason": "chain_rpc_malformed", "message": str(exc)},
            ) from exc
        balance = parse_account_balance(data)
        if balance is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"reason": "chain_rpc_malformed", "message": "account response carried no valid balance"},
            )
        return balance, str(data.get("chain_id", chain_id))
    if resp.status_code in (404, 204):
        return 0, chain_id
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail={"reason": "chain_rpc_status", "status": resp.status_code},
    )


@router.get("/wallets/{wallet_id}/balance", summary="Get wallet balance from blockchain")
def get_wallet_balance(
    wallet_id: str,
    keystore: Annotated[PersistentKeystoreService, Depends(get_keystore)],
    _admin: Annotated[None, Depends(require_admin_api_key)],
) -> dict[str, Any]:
    record = keystore.get_wallet(wallet_id)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wallet not found")

    # #3295: the balance must be the key's derived address — the address
    # /send spends from. metadata.address is caller-supplied display data
    # that can disagree with the key (#1453); it is reported, never queried.
    meta = record.metadata if isinstance(record.metadata, dict) else {}
    meta_address = meta.get("address") or meta.get("original_address")
    chain_id = meta.get("chain_id", os.getenv("CHAIN_ID", ""))

    # Canonicalise legacy ait1/aitbc1 prefixes, then convert 0x addresses to
    # EIP-55 checksum form so ``validate_address`` accepts lowercase 0x inputs.
    try:
        address = to_checksum_address(canonical_address(record.public_key))
    except _OPS_ERRORS as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"reason": "no_derived_address", "message": f"wallet public key is not a chain address: {exc}"},
        ) from exc

    if not validate_address(address):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"reason": "no_derived_address", "message": "wallet public key is not a valid chain address"},
        )

    # An RPC outage must not read as a zero balance — the CLI and the
    # coordinator portfolio sum this field (#3295).
    balance, chain_id = _fetch_account_balance(address, chain_id)

    result: dict[str, Any] = {
        "wallet_id": wallet_id,
        "address": address,
        "balance": balance,
        "balance_ait": format_ait(balance),
        "chain_id": chain_id,
    }
    if meta_address:
        result["metadata_address"] = str(meta_address)
        try:
            meta_canonical = to_checksum_address(canonical_address(str(meta_address)))
        except _OPS_ERRORS:
            meta_canonical = None
        if meta_canonical != address:
            result["address_mismatch"] = True
    return result


@router.post("/wallets/{wallet_id}/unlock", response_model=WalletUnlockResponse, summary="Unlock wallet")
@rate_limit(rate=50, per=60)
def unlock_wallet(
    request: Request,
    wallet_id: str,
    unlock_request: WalletUnlockRequest,
    keystore: Annotated[PersistentKeystoreService, Depends(get_keystore)],
    ledger: Annotated[SQLiteLedgerAdapter, Depends(get_ledger)],
    _admin: Annotated[None, Depends(require_admin_api_key)],
) -> WalletUnlockResponse:
    try:
        ip_address = request.client.host if request.client else "unknown"
        # unlock_wallet returns a mutable buffer — wipe it directly instead of
        # copying into a second bytearray and leaving the first plaintext live.
        secret = keystore.unlock_wallet(wallet_id, unlock_request.password, ip_address)
        ledger.record_event(wallet_id, "unlocked", {"success": True, "ip_address": ip_address})
        logger.info("Unlocked wallet", extra={"wallet_id": wallet_id})
    except (KeyError, ValueError):
        ip_address = request.client.host if request.client else "unknown"
        ledger.record_event(wallet_id, "unlocked", {"success": False, "ip_address": ip_address})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials") from None
    finally:
        if "secret" in locals():
            wipe_buffer(secret)
    # Get chain_id from ledger; no literal default — omit when not recorded.
    chain_id = os.getenv("CHAIN_ID", "")
    if ledger_record := ledger.get_wallet(wallet_id):
        chain_id = ledger_record.metadata.get("chain_id", chain_id) if isinstance(ledger_record.metadata, dict) else chain_id
    # We don't expose the secret in response
    return WalletUnlockResponse(wallet_id=wallet_id, chain_id=chain_id, unlocked=True)


@router.post("/wallets/{wallet_id}/sign", response_model=WalletSignResponse, summary="Sign payload")
@rate_limit(rate=50, per=60)
def sign_payload(
    request: Request,
    wallet_id: str,
    sign_request: WalletSignRequest,
    keystore: Annotated[PersistentKeystoreService, Depends(get_keystore)],
    ledger: Annotated[SQLiteLedgerAdapter, Depends(get_ledger)],
    _admin: Annotated[None, Depends(require_admin_api_key)],
) -> WalletSignResponse:
    try:
        message = base64.b64decode(sign_request.message_base64)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid base64 message") from exc

    try:
        ip_address = request.client.host if request.client else "unknown"
        signature = keystore.sign_message(wallet_id, sign_request.password, message, ip_address)
        ledger.record_event(wallet_id, "sign", {"success": True, "ip_address": ip_address})
        logger.debug("Signed payload", extra={"wallet_id": wallet_id})
    except (KeyError, ValueError):
        ip_address = request.client.host if request.client else "unknown"
        ledger.record_event(wallet_id, "sign", {"success": False, "ip_address": ip_address})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials") from None

    signature_b64 = base64.b64encode(signature).decode()
    chain_id = os.getenv("CHAIN_ID", "")
    if ledger_record := ledger.get_wallet(wallet_id):
        chain_id = ledger_record.metadata.get("chain_id", chain_id) if isinstance(ledger_record.metadata, dict) else chain_id
    return WalletSignResponse(wallet_id=wallet_id, chain_id=chain_id, signature_base64=signature_b64)


def _begin_send_operation(
    idempotency_key: str, wallet_id: str, tx_request: WalletTransactionRequest
) -> tuple[int, WalletTransactionResponse | None]:
    """Begin an idempotent send_transaction operation.

    Returns ``(attempt, replay_response)`` — ``replay_response`` is set only
    for a REPLAY begin (caller returns it directly); CONFLICT/UNCERTAIN/
    IN_PROGRESS raise HTTPException 409 exactly as before.
    """
    if not idempotency_key:
        return 0, None
    begin = get_operations_ledger().begin(
        idempotency_key,
        "send_transaction",
        request_hash({"wallet_id": wallet_id, "body": tx_request.model_dump()}),
        allow_adopt=False,
    )
    if begin.status is BeginStatus.REPLAY:
        return 0, WalletTransactionResponse(**(begin.result or {}))
    if begin.status is BeginStatus.CONFLICT:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key was already used with a different request",
        )
    if begin.status is BeginStatus.UNCERTAIN:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "A previous attempt with this Idempotency-Key did not complete and its "
                "outcome is unknown; check wallet history or resolve it before retrying"
            ),
        )
    if begin.status is BeginStatus.IN_PROGRESS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A request with this Idempotency-Key is already in progress",
        )
    return begin.attempt, None


def _fail_send_operation(idempotency_key: str, operation_attempt: int, error_msg: str, *, terminal: bool) -> None:
    """Record a failed send_transaction attempt when one is in flight."""
    if idempotency_key and operation_attempt:
        get_operations_ledger().fail(idempotency_key, operation_attempt, error_msg, terminal=terminal)


@router.post("/wallets/{wallet_id}/send", response_model=WalletTransactionResponse, summary="Send transaction")
@rate_limit(rate=20, per=60)
def send_transaction(
    request: Request,
    wallet_id: str,
    tx_request: WalletTransactionRequest,
    keystore: Annotated[PersistentKeystoreService, Depends(get_keystore)],
    ledger: Annotated[SQLiteLedgerAdapter, Depends(get_ledger)],
    _admin: Annotated[None, Depends(require_admin_api_key)],
) -> WalletTransactionResponse:
    """
    Sign and submit a transaction to the blockchain.

    This endpoint creates, signs, and broadcasts a real transaction
    using the wallet's private key.
    """
    idempotency_key = (request.headers.get("Idempotency-Key") or "").strip()
    if not idempotency_key:
        # #2930: an unkeyed send has no dedup backstop — a retry after an
        # ambiguous broadcast signs a NEW transaction at the advanced nonce
        # and double-pays. Require the key so every send is replay-safe.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key header is required for POST /wallets/{id}/send",
        )
    operation_attempt = 0
    try:
        operation_attempt, replay = _begin_send_operation(idempotency_key, wallet_id, tx_request)
        if replay is not None:
            return replay

        ip_address = request.client.host if request.client else "unknown"

        # Call the keystore to sign and submit
        result = keystore.sign_and_submit_transaction(
            wallet_id=wallet_id,
            password=tx_request.password,
            recipient=tx_request.recipient,
            amount=tx_request.amount,
            fee=tx_request.fee,
            nonce=tx_request.nonce,
            chain_id=tx_request.chain_id,
            payload=tx_request.payload,
            ip_address=ip_address,
        )

        if not result.get("success"):
            error_msg = result.get("error", "Transaction failed")
            logger.warning("Transaction submission failed", extra={"wallet_id": wallet_id, "error": error_msg})
            # #1859: only a *definite* rejection (node refused before
            # mempool admission — bad nonce, insufficient funds, invalid
            # sig) is safely retryable. Anything else — timeout,
            # connection drop, 5xx, or an unclassified failure — may have
            # broadcast, so it stays terminal/uncertain for operator
            # resolution rather than risking a double-send.
            _fail_send_operation(idempotency_key, operation_attempt, error_msg, terminal=not bool(result.get("definite")))
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)

        logger.info(
            "Transaction submitted successfully",
            extra={"wallet_id": wallet_id, "tx_hash": result.get("tx_hash"), "recipient": result.get("recipient")},
        )

        response = WalletTransactionResponse(
            success=True,
            tx_hash=result.get("tx_hash", ""),
            status=result.get("status", "pending"),
            sender=result.get("sender", ""),
            recipient=result.get("recipient", ""),
            amount=result.get("amount", 0),
            fee=result.get("fee", 0),
            nonce=result.get("nonce", 0),
        )
        if idempotency_key and operation_attempt:
            get_operations_ledger().complete(idempotency_key, operation_attempt, response.model_dump())
        return response

    except HTTPException:
        raise
    except ValueError as exc:
        error_msg = str(exc)
        logger.warning("Transaction rejected", extra={"wallet_id": wallet_id, "error": error_msg})
        _fail_send_operation(idempotency_key, operation_attempt, error_msg, terminal=False)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg) from exc
    except Exception as exc:
        logger.error("Unexpected error in transaction submission", extra={"wallet_id": wallet_id, "error": str(exc)})
        # An exception here means the submit outcome is unknown — the tx
        # may have broadcast. Terminal so a retry cannot double-send.
        try:
            _fail_send_operation(idempotency_key, operation_attempt, type(exc).__name__, terminal=True)
        except _OPS_ERRORS:
            logger.error("Failed to record operation failure", extra={"wallet_id": wallet_id})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error - see server logs"
        ) from exc


# Multi-Chain Endpoints - Temporarily disabled due to missing chain manager dependencies
# Uncomment these when multi-chain functionality is re-enabled

# @router.get("/chains", response_model=ChainListResponse, summary="List all chains")
# @rate_limit(rate=200, per=60)
# def list_chains(
#     request: Request,
#     chain_manager: ChainManager = Depends(get_chain_manager),
#     multichain_ledger: MultiChainLedgerAdapter = Depends(get_multichain_ledger)
# ) -> ChainListResponse:
#     """List all blockchain chains with their statistics"""
#     chains = []
#     active_chains = chain_manager.get_active_chains()
#
#     for chain in chain_manager.list_chains():
#         stats = multichain_ledger.get_chain_stats(chain.chain_id)
#
#         chain_info = ChainInfo(
#             chain_id=chain.chain_id,
#             name=chain.name,
#             status=chain.status.value,
#             coordinator_url=chain.coordinator_url,
#             created_at=chain.created_at.isoformat(),
#             updated_at=chain.updated_at.isoformat(),
#             wallet_count=stats.get("wallet_count", 0),
#             recent_activity=stats.get("recent_activity", 0)
#         )
#         chains.append(chain_info)
#
#     return ChainListResponse(
#         chains=chains,
#         total_chains=len(chains),
#         active_chains=len(active_chains)
#     )


# @router.post("/chains", response_model=ChainCreateResponse, status_code=status.HTTP_201_CREATED, summary="Create a new chain")
# @rate_limit(rate=50, per=60)
# def create_chain(
#     request: Request,
#     chain_request: ChainCreateRequest,
#     chain_manager: ChainManager = Depends(get_chain_manager)
# ) -> ChainCreateResponse:
#     """Create a new blockchain chain configuration"""
#     from .chain.manager import ChainConfig
#
#     chain_config = ChainConfig(
#         chain_id=chain_request.chain_id,
#         name=chain_request.name,
#         coordinator_url=chain_request.coordinator_url,
#         coordinator_api_key=chain_request.coordinator_api_key,
#         metadata=chain_request.metadata
#     )
#
#     success = chain_manager.add_chain(chain_config)
#     if not success:
#         raise HTTPException(
#             status_code=status.HTTP_400_BAD_REQUEST,
#             detail=f"Chain {chain_request.chain_id} already exists"
#         )
#
#     chain_info = ChainInfo(
#         chain_id=chain_config.chain_id,
#         name=chain_config.name,
#         status=chain_config.status.value,
#         coordinator_url=chain_config.coordinator_url,
#         created_at=chain_config.created_at.isoformat(),
#         updated_at=chain_config.updated_at.isoformat(),
#         wallet_count=0,
#         recent_activity=0
#     )
#     return ChainCreateResponse(chain=chain_info)


# @router.get("/chains/{chain_id}/wallets", response_model=WalletListResponse, summary="List wallets in a specific chain")
# @rate_limit(rate=200, per=60)
# def list_chain_wallets(
#     request: Request,
#     chain_id: str,
#     wallet_service: ChainAwareWalletService = Depends(get_chain_aware_wallet_service)
# ) -> WalletListResponse:
#     """List wallets in a specific blockchain chain"""
#     wallets = wallet_service.list_wallets(chain_id)
#
#     descriptors = []
#     for wallet in wallets:
#         descriptor = WalletDescriptor(
#             wallet_id=wallet.wallet_id,
#             chain_id=wallet.chain_id,
#             public_key=wallet.public_key,
#             address=wallet.address,
#             metadata=wallet.metadata
#         )
#         descriptors.append(descriptor)
#
#     return WalletListResponse(
#         chain_id=chain_id,
#         wallets=descriptors,
#         total_wallets=len(descriptors)
#     )


# @router.post("/chains/{chain_id}/wallets", response_model=WalletCreateResponse, status_code=status.HTTP_201_CREATED, summary="Create wallet in a specific chain")
# @rate_limit(rate=50, per=60)
# def create_chain_wallet(
#     request: Request,
#     chain_id: str,
#     wallet_request: WalletCreateRequest,
#     wallet_service: ChainAwareWalletService = Depends(get_chain_aware_wallet_service)
# ) -> WalletCreateResponse:
#     """Create a wallet in a specific blockchain chain"""
#     # Validate chain_id to prevent path traversal
#     import re
#     CHAIN_ID_PATTERN = re.compile(r'^[a-zA-Z0-9_-]{3,30}$')
#
#     if not CHAIN_ID_PATTERN.match(chain_id):
#         raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid chain_id format")
#
#     try:
#         secret = base64.b64decode(wallet_request.secret_key) if wallet_request.secret_key else None
#     except Exception as exc:
#         raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid base64 secret") from exc
#
#     wallet_metadata = wallet_service.create_wallet(
#         chain_id=chain_id,
#         wallet_id=wallet_request.wallet_id,
#         password=wallet_request.password,
#         secret_key=secret,
#         metadata=wallet_request.metadata
#     )
#
#     if not wallet_metadata:
#         raise HTTPException(
#             status_code=status.HTTP_400_BAD_REQUEST,
#             detail="Failed to create wallet in chain"
#         )
#
#     wallet = WalletDescriptor(
#         wallet_id=wallet_metadata.wallet_id,
#         chain_id=wallet_metadata.chain_id,
#         public_key=wallet_metadata.public_key,
#         address=wallet_metadata.address,
#         metadata=wallet_metadata.metadata
#     )
#
#     return WalletCreateResponse(wallet=wallet)


# @router.post("/chains/{chain_id}/wallets/{wallet_id}/unlock", response_model=WalletUnlockResponse, summary="Unlock wallet in a specific chain")
# @rate_limit(rate=50, per=60)
# def unlock_chain_wallet(
#     request: Request,
#     chain_id: str,
#     wallet_id: str,
#     unlock_request: WalletUnlockRequest,
#     wallet_service: ChainAwareWalletService = Depends(get_chain_aware_wallet_service)
# ) -> WalletUnlockResponse:
#     """Unlock a wallet in a specific blockchain chain"""
#     # Validate chain_id to prevent path traversal
#     import re
#     CHAIN_ID_PATTERN = re.compile(r'^[a-zA-Z0-9_-]{3,30}$')
#
#     if not CHAIN_ID_PATTERN.match(chain_id):
#         raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid chain_id format")
#
#     success = wallet_service.unlock_wallet(chain_id, wallet_id, unlock_request.password)
#     if not success:
#         raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials")
#
#     return WalletUnlockResponse(wallet_id=wallet_id, chain_id=chain_id, unlocked=True)


# @router.post("/chains/{chain_id}/wallets/{wallet_id}/sign", response_model=WalletSignResponse, summary="Sign payload with wallet in a specific chain")
# @rate_limit(rate=50, per=60)
# def sign_chain_payload(
#     request: Request,
#     chain_id: str,
#     wallet_id: str,
#     sign_request: WalletSignRequest,
#     wallet_service: ChainAwareWalletService = Depends(get_chain_aware_wallet_service)
# ) -> WalletSignResponse:
#     """Sign a payload with a wallet in a specific blockchain chain"""
#     # Validate chain_id to prevent path traversal
#     import re
#     CHAIN_ID_PATTERN = re.compile(r'^[a-zA-Z0-9_-]{3,30}$')
#
#     if not CHAIN_ID_PATTERN.match(chain_id):
#         raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid chain_id format")
#
#     try:
#         message = base64.b64decode(sign_request.message_base64)
#     except Exception as exc:
#         raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid base64 message") from exc
#
#     ip_address = request.client.host if request.client else "unknown"
#     signature = wallet_service.sign_message(chain_id, wallet_id, sign_request.password, message, ip_address)
#
#     if not signature:
#         raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials")
#
#     return WalletSignResponse(
#         wallet_id=wallet_id,
#         chain_id=chain_id,
#         signature_base64=base64.b64encode(signature).decode()
#     )


# @router.post("/wallets/migrate", response_model=WalletMigrationResponse, summary="Migrate wallet between chains")
# @rate_limit(rate=50, per=60)
# def migrate_wallet(
#     request: Request,
#     migration_request: WalletMigrationRequest,
#     wallet_service: ChainAwareWalletService = Depends(get_chain_aware_wallet_service)
# ) -> WalletMigrationResponse:
#     """Migrate a wallet from one chain to another"""
#     # Validate chain_ids to prevent path traversal
#     import re
#     CHAIN_ID_PATTERN = re.compile(r'^[a-zA-Z0-9_-]{3,30}$')
#
#     if not CHAIN_ID_PATTERN.match(migration_request.source_chain_id) or not CHAIN_ID_PATTERN.match(migration_request.target_chain_id):
#         raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid chain_id format")
#
#     success = wallet_service.migrate_wallet_between_chains(
#         source_chain_id=migration_request.source_chain_id,
#         target_chain_id=migration_request.target_chain_id,
#         wallet_id=migration_request.wallet_id,
#         password=migration_request.password,
#         new_password=migration_request.new_password
#     )
#
#     if not success:
#         raise HTTPException(
#             status_code=status.HTTP_400_BAD_REQUEST,
#             detail="Failed to migrate wallet"
#         )
#
#     # Get both wallet descriptors
#     source_wallet = wallet_service.get_wallet(migration_request.source_chain_id, migration_request.wallet_id)
#     target_wallet = wallet_service.get_wallet(migration_request.target_chain_id, migration_request.wallet_id)
#
#     if not source_wallet or not target_wallet:
#         raise HTTPException(
#             status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
#             detail="Migration completed but wallet retrieval failed"
#         )
#
#     source_descriptor = WalletDescriptor(
#         wallet_id=source_wallet.wallet_id,
#         chain_id=source_wallet.chain_id,
#         public_key=source_wallet.public_key,
#         address=source_wallet.address,
#         metadata=source_wallet.metadata
#     )
#
#     target_descriptor = WalletDescriptor(
#         wallet_id=target_wallet.wallet_id,
#         chain_id=target_wallet.chain_id,
#         public_key=target_wallet.public_key,
#         address=target_wallet.address,
#         metadata=target_wallet.metadata
#     )
#
#     return WalletMigrationResponse(
#         success=True,
#         source_wallet=source_descriptor,
#         target_wallet=target_descriptor,
#         migration_timestamp=datetime.now().isoformat()
#     )
