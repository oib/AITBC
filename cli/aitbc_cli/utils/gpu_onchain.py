"""GPU-onchain transaction builders and submission helpers.

Turns `aitbc gpu-onchain register/allocate/deregister` into signed blockchain transactions
so they are broadcast through the mempool, included in blocks, and replicated
across all validators instead of being written to one node's local DB.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from uuid import uuid4

from aitbc.crypto.crypto import sign_transaction_hash
from aitbc.utils import DEFAULT_TX_FEE_UNITS

from .escrow import get_buyer_nonce
from .error_handling import abort
from .http_client import AITBCHTTPClient
from .wallet_loader import load_wallet_for_payment


def _sign_tx(tx: dict[str, Any], private_key: str) -> str:
    """Sign a transaction dict and return the hex signature."""
    has_amount = "amount" in tx
    tx_for_sign = {k: v for k, v in tx.items() if k not in ("signature", "sig") and not (has_amount and k == "value")}
    from eth_utils import keccak

    canonical = json.dumps(tx_for_sign, sort_keys=True, separators=(",", ":")).encode()
    tx_hash = "0x" + keccak(canonical).hex()
    return sign_transaction_hash(tx_hash, private_key)


def _build_gpu_tx(
    ctx: Any,
    rpc_url: str,
    chain_id: str,
    wallet: str,
    password: str | None,
    tx_type: str,
    payload: dict[str, Any],
    fee: int | None = None,
    password_file: str | None = None,
    password_stdin: bool = False,
) -> tuple[dict[str, Any], str]:
    """Build a GPU_REGISTER, GPU_ALLOCATE, GPU_DEREGISTER or GPU_DEALLOCATE transaction and return (tx, private_key)."""
    address, private_key, _ = load_wallet_for_payment(
        ctx,
        wallet_name=wallet,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        require_private_key=True,
    )
    if not private_key:
        abort(ctx, f"Wallet '{wallet}' has no private key for signing")
        raise AssertionError("unreachable after abort")

    nonce = get_buyer_nonce(ctx, rpc_url, address)
    if fee is None:
        fee = DEFAULT_TX_FEE_UNITS

    # The blockchain RPC's TransactionRequest validator copies the top-level
    # "to" and "amount" fields into payload (if absent) before verifying the
    # signature, so the signed message must already contain them.
    payload.setdefault("to", address)
    payload.setdefault("amount", 0)

    tx: dict[str, Any] = {
        "from": address,
        "to": address,
        "amount": 0,
        "fee": fee,
        "nonce": nonce,
        "type": tx_type,
        "chain_id": chain_id,
        "payload": payload,
    }
    return tx, private_key


def _submit_signed_tx(rpc_url: str, tx: dict[str, Any]) -> dict[str, Any]:
    # #4433: ambiguous post-send outcomes abort inside with the precomputed
    # hash — the node may have accepted the tx; a blind retry double-pays.
    from .tx_submit import submit_signed_tx

    client = AITBCHTTPClient(base_url=rpc_url, timeout=30)
    return submit_signed_tx(None, client, tx, endpoint="/rpc/transaction")


def submit_gpu_register(
    ctx: Any,
    rpc_url: str,
    chain_id: str,
    wallet: str,
    password: str | None,
    gpu_id: str,
    miner_id: str,
    model: str,
    memory_gb: int,
    cuda_version: str,
    region: str,
    capabilities: tuple,
    price_per_hour: Decimal,
    fee: int | None = None,
    password_file: str | None = None,
    password_stdin: bool = False,
) -> dict[str, Any]:
    """Build, sign and submit a GPU_REGISTER transaction."""
    payload = {
        "gpu_id": gpu_id,
        "miner_id": miner_id,
        "model": model,
        "memory_gb": memory_gb,
        "cuda_version": cuda_version,
        "region": region,
        "capabilities": list(capabilities),
        "price_per_hour": str(price_per_hour),
    }
    tx, private_key = _build_gpu_tx(
        ctx,
        rpc_url,
        chain_id,
        wallet,
        password,
        "GPU_REGISTER",
        payload,
        fee=fee,
        password_file=password_file,
        password_stdin=password_stdin,
    )
    tx["signature"] = _sign_tx(tx, private_key)
    return _submit_signed_tx(rpc_url, tx)


def submit_gpu_allocate(
    ctx: Any,
    rpc_url: str,
    chain_id: str,
    wallet: str,
    password: str | None,
    gpu_id: str,
    client_id: str,
    duration_hours: float,
    total_cost: Decimal,
    fee: int | None = None,
    password_file: str | None = None,
    password_stdin: bool = False,
) -> dict[str, Any]:
    """Build, sign and submit a GPU_ALLOCATE transaction."""
    allocation_id = f"alloc_{uuid4().hex[:12]}"
    payload = {
        "gpu_id": gpu_id,
        "client_id": client_id,
        "duration_hours": duration_hours,
        "total_cost": str(total_cost),
        "allocation_id": allocation_id,
    }
    tx, private_key = _build_gpu_tx(
        ctx,
        rpc_url,
        chain_id,
        wallet,
        password,
        "GPU_ALLOCATE",
        payload,
        fee=fee,
        password_file=password_file,
        password_stdin=password_stdin,
    )
    tx["signature"] = _sign_tx(tx, private_key)
    result = _submit_signed_tx(rpc_url, tx)
    result.setdefault("allocation_id", allocation_id)
    return result


def submit_gpu_deregister(
    ctx: Any,
    rpc_url: str,
    chain_id: str,
    wallet: str,
    password: str | None,
    gpu_id: str,
    fee: int | None = None,
    password_file: str | None = None,
    password_stdin: bool = False,
) -> dict[str, Any]:
    """Build, sign and submit a GPU_DEREGISTER transaction.

    The wallet must be the GPU's registrant: the chain refuses the transaction
    from anyone else. It deactivates the registration (the row stays, and the
    registrant can reactivate it by registering the same gpu_id again).
    """
    payload = {"gpu_id": gpu_id}
    tx, private_key = _build_gpu_tx(
        ctx,
        rpc_url,
        chain_id,
        wallet,
        password,
        "GPU_DEREGISTER",
        payload,
        fee=fee,
        password_file=password_file,
        password_stdin=password_stdin,
    )
    tx["signature"] = _sign_tx(tx, private_key)
    return _submit_signed_tx(rpc_url, tx)


def submit_gpu_deallocate(
    ctx: Any,
    rpc_url: str,
    chain_id: str,
    wallet: str,
    password: str | None,
    allocation_id: str,
    gpu_id: str | None = None,
    fee: int | None = None,
    password_file: str | None = None,
    password_stdin: bool = False,
) -> dict[str, Any]:
    """Build, sign and submit a GPU_DEALLOCATE transaction (#2403, v28+).

    The wallet must be the allocation's ``allocated_by`` signer or its recorded
    ``client_id`` — the chain refuses the transaction from anyone else. It marks
    the ``gpu_allocation`` row ``completed``; until v28 activates the node
    refuses the type at admission.
    """
    payload: dict[str, Any] = {"allocation_id": allocation_id}
    if gpu_id:
        payload["gpu_id"] = gpu_id
    tx, private_key = _build_gpu_tx(
        ctx,
        rpc_url,
        chain_id,
        wallet,
        password,
        "GPU_DEALLOCATE",
        payload,
        fee=fee,
        password_file=password_file,
        password_stdin=password_stdin,
    )
    tx["signature"] = _sign_tx(tx, private_key)
    result = _submit_signed_tx(rpc_url, tx)
    result.setdefault("allocation_id", allocation_id)
    return result


def wait_for_tx(rpc_url: str, tx_hash: str, timeout: float = 120.0, poll_interval: float = 2.0) -> dict[str, Any] | None:
    """Poll /rpc/transaction/{tx_hash} until the tx reaches a terminal state.

    Returns the transaction dict once it is mined (``block_height`` set) or
    apply-rejected (``status == "rejected"``, carrying ``rejected_reason`` —
    #4829: without the rejection branch the poll ran the full timeout and
    reported "did not seal" for a tx the chain had already refused). Callers
    distinguish the outcomes via ``status``/``block_height``. A live pending
    resubmission of a previously rejected hash answers with the mempool view
    (``state: "pending"``), so the poll correctly keeps waiting for it.

    Uses a plain ``requests`` call rather than :class:`AITBCHTTPClient`: the
    endpoint 404s while the transaction is still in the mempool, and routing
    those expected 404s through the client's retry + circuit-breaker machinery
    opened the circuit after five polls ("Circuit breaker opened after 5
    failures") long before the transaction had time to be mined.
    """
    import time

    import requests

    url = f"{rpc_url.rstrip('/')}/rpc/transaction/{tx_hash}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            response = requests.get(url, timeout=10)
        except requests.RequestException:
            response = None
        if response is not None and response.status_code == 200:
            try:
                result = response.json()
            except ValueError:
                result = None
            if isinstance(result, dict) and (result.get("block_height") is not None or result.get("status") == "rejected"):
                return result
        # 404 = still pending in the mempool; other statuses are transient.
        time.sleep(poll_interval)
    return None


def apply_wait_result(result: dict[str, Any], rpc_url: str, tx_hash: str) -> dict[str, Any]:
    """Fold a ``--wait`` outcome into the submit response (#2404).

    The submit response can carry a ``warning``/``peer_relay`` pair from the
    fan-out relay (#2361) that only describes the *submit-time* relay state.
    Once the transaction reaches a terminal state that warning is stale —
    leaving it next to ``"mined": true`` (or a carried ``rejected_reason``)
    contradicts itself. Drop it on seal or rejection; on timeout keep
    ``mined: false`` and the warning, which is then accurate.
    """
    mined = wait_for_tx(rpc_url, tx_hash)
    if mined and mined.get("block_height") is not None:
        result["mined"] = True
        result["block_height"] = mined.get("block_height")
        result.pop("warning", None)
    elif mined is not None:
        # Terminal rejection — the hash can never seal; carry the chain's
        # reason instead of letting mined:false read as "still pending". The
        # submit-time relay warning is stale for the same reason it is on a
        # seal: the tx's fate is now known.
        result["mined"] = False
        result.pop("warning", None)
        if mined.get("rejected_reason"):
            result["rejected_reason"] = mined["rejected_reason"]
    else:
        result["mined"] = False
    return result
