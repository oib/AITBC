"""Mempool abort-requeue dead-letter operator surface — ``/mempool/requeue/*`` (#4884).

The requeue outbox archives exhausted rows to ``mempool_requeue_dead_letter``
instead of dropping them. This router exposes the recovery half: a read-only
inspect of the dead-letter store and a deliberate, confirmed requeue back to
the outbox. A requeued row is admitted ONLY by the normal
``retry_requeue_outbox`` → ``add`` path on the next proposal selection —
nothing here calls ``add`` directly, so recovery can never bypass admission
checks or auto-admit.

Auth: the existing rpc API key (``BLOCKCHAIN_RPC_API_KEY``, ``X-API-Key``)
via ``verify_rpc_api_key`` — the same dependency the escrow/bridge-ledger
routes use. The dead-letter store only exists on the database mempool
backend; an in-memory mempool answers 503.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from aitbc.rate_limiting import rate_limit

from ...config import settings
from ...logger import get_logger
from ..escrow_routes import verify_rpc_api_key

_logger = get_logger(__name__)

router = APIRouter(prefix="/mempool/requeue", tags=["mempool-ops"], dependencies=[Depends(verify_rpc_api_key)])


def _database_mempool() -> Any:
    """Return the configured mempool, or 503 when it has no dead-letter store."""
    from ...mempool import DatabaseMempool, get_mempool

    mempool = get_mempool()
    if not isinstance(mempool, DatabaseMempool):
        raise HTTPException(
            status_code=503,
            detail="Mempool requeue dead-letter requires the database mempool backend",
        )
    return mempool


class RequeueDeadLetterRequest(BaseModel):
    tx_hash: str = Field(..., min_length=1, description="tx hash of the dead-lettered row")
    chain_id: str | None = Field(default=None, description="chain the row was parked on (defaults to this node's chain)")
    confirm: bool = Field(
        default=False,
        description="must be true — dead-letter recovery is a deliberate operator action, never implicit",
    )


@router.get("/dead-letter", summary="List mempool requeue dead-letter rows (read-only)")
@rate_limit(rate=60, per=60)
def list_dead_letter_route(
    request: Request,
    chain_id: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Inspect archived requeue rows: payload, attempts, terminal reason.

    Read-only — listing never mutates the store. Rows are newest-archive
    first; ``limit`` is clamped server-side.
    """
    mempool = _database_mempool()
    chain = chain_id or settings.chain_id
    rows = mempool.list_requeue_dead_letters(chain, limit=limit)
    return {"chain_id": chain, "count": len(rows), "dead_letters": rows}


@router.post("/dead-letter/requeue", summary="Deliberately requeue a dead-lettered tx (confirm required)")
@rate_limit(rate=10, per=60)
def requeue_dead_letter_route(request: Request, body: RequeueDeadLetterRequest) -> dict[str, Any]:
    """Move one dead-lettered tx back to the requeue outbox.

    Requires ``confirm=true`` in the body — the explicit operator
    acknowledgement. The row gets a fresh attempts/TTL clock and is admitted
    only through the normal ``add`` admission path on the next proposal
    selection; an unknown ``tx_hash`` answers 404 and nothing auto-admits.
    """
    if not body.confirm:
        raise HTTPException(
            status_code=400,
            detail="confirm=true is required — dead-letter recovery must be a deliberate operator action",
        )
    mempool = _database_mempool()
    chain = body.chain_id or settings.chain_id
    try:
        result: dict[str, Any] = mempool.requeue_dead_letter(chain, body.tx_hash, confirm=True)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return result
