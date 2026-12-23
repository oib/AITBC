"""Catalog, plugin, IPFS-rental, knowledge-graph, rating, transaction,
governance-parameter, and edge-node routes for the market service.

Extracted verbatim from ``main.py`` — route paths, methods, dependencies,
and handler bodies are unchanged; only the registration target moved from
``app`` to an ``APIRouter`` included by ``main``. Routes keep their
original relative order.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.market.job_request_signature import verify_jobs_request_signature
from aitbc.network.url_safety import validate_fleet_outbound_url
from aitbc.utils.chain_id import resolve_chain_id

from ..config import settings
from ..deps import get_market_service, get_session_dep, require_market_api_key, require_market_operator_key
from ..gates import (
    _canonical_or_none,
    _is_operator,
    _party_signature_precheck,
    _warn_secret_query_transport,
    rating_signature_error,
)
from ..services.market_service import (
    AmbiguousOfferIdError,
    MarketService,
    OfferIdConflictError,
    max_page_size,
)
from ..storage import get_session

# Keep the historic logger name: caplog filters and log-schema checks key on
# "market_service.main".
logger = get_logger("market_service.main")

router = APIRouter()


@router.get("/v1/market/plugins")
async def get_plugins(
    svc: Annotated[MarketService, Depends(get_market_service)],
    plugin_type: str | None = None,
    status: str = "approved",
) -> Any:
    """Get market plugins.

    Reads the ``plugin`` table written by ``POST /v1/market/plugins`` —
    the previous hardcoded demo list meant registered plugins were never
    listed and the endpoint served fabricated download counts (#1505).
    """
    try:
        logger.info("GET /v1/market/plugins called with type=%s, status=%s", plugin_type, status)
        plugins = await svc.list_plugins(plugin_type=plugin_type, status=status)
        return {"plugins": plugins, "total": len(plugins)}
    except Exception as e:
        logger.error("Error in GET /v1/market/plugins: %s: %s", type(e).__name__, str(e))
        raise


# Fields a caller may set on POST /v1/market/plugins (#2613). An allow-list,
# not a block-list: ``status``, ``author``, ``download_count`` and ``rating``
# are server-owned — a user-tier caller could previously publish an already
# "approved" plugin under any author with fabricated reputation.
_PLUGIN_WRITABLE_FIELDS = {"id", "name", "description", "type", "version", "ipfs_cid", "plugin_metadata"}
_PLUGIN_STATUSES = {"pending", "approved", "rejected"}


@router.post("/v1/market/plugins", dependencies=[Depends(require_market_api_key)])
async def register_plugin(
    plugin_data: dict[str, Any], request: Request, svc: Annotated[MarketService, Depends(get_market_service)]
) -> Any:
    """Register a new plugin.

    #2613: non-operator callers sign the request (jobs-request proof over
    ``/v1/market/plugins``); the recovered signer becomes ``author`` and the
    row always lands ``pending`` — approval, reputation counters and author
    identity are not caller-writable. The operator credential keeps full
    control including ``status``.
    """
    try:
        logger.info("POST /v1/market/plugins called with data keys: %s", plugin_data.keys())
        is_operator, signer, gate_error = await _party_signature_precheck(
            request, plugin_data, "/v1/market/plugins", action="plugin registration"
        )
        if gate_error is not None:
            return gate_error
        clean = {key: value for key, value in plugin_data.items() if key in _PLUGIN_WRITABLE_FIELDS}
        if is_operator:
            status = str(plugin_data.get("status") or "pending")
            if status not in _PLUGIN_STATUSES:
                return JSONResponse(status_code=400, content={"error": f"status must be one of {sorted(_PLUGIN_STATUSES)}"})
            clean["status"] = status
            if plugin_data.get("author"):
                clean["author"] = str(plugin_data["author"])
        else:
            clean["author"] = signer or ""
        result = await svc.register_plugin(clean)
        logger.info("POST /v1/market/plugins registered plugin with id: %s", result["id"])
        return result
    except Exception as e:
        logger.error("Error in POST /v1/market/plugins: %s: %s", type(e).__name__, str(e))
        raise


@router.get("/v1/market/offer")
async def list_software_offers(
    svc: Annotated[MarketService, Depends(get_market_service)],
    service_type: str | None = None,
    status: str | None = None,
    provider: str | None = None,
) -> Any:
    """List market offers (hardware+software bundles).

    Without ``status``, on-chain GPU registrations their registrant deactivated
    are left out; pass ``status=deactivated`` to list them. ``provider``
    restricts the merged catalog to offers published by that node/miner id
    (#2553) — applied before the page cap so a provider's own offers cannot be
    pushed out by unrelated rows.
    """
    try:
        logger.info(
            "GET /v1/market/offer called with filters: service_type=%s, status=%s, provider=%s",
            service_type,
            status,
            provider,
        )
        result = await svc.list_software_services(service_type=service_type, status=status, provider=provider)
        logger.info("GET /v1/market/offer returned %s offers", len(result))
        return {"offers": result, "total": len(result)}
    except Exception as e:
        logger.error("Error in GET /v1/market/offer: %s: %s", type(e).__name__, str(e))
        raise


@router.get("/v1/market/offer/{plugin_id}")
async def get_software_offer(plugin_id: str, svc: Annotated[MarketService, Depends(get_market_service)]) -> Any:
    """Get a specific market offer"""
    try:
        logger.info("GET /v1/market/offer/%s called", plugin_id)
        result = await svc.get_software_service(plugin_id)
        if not result:
            return JSONResponse(status_code=404, content={"error": "Offer not found"})
        logger.info("GET /v1/market/offer/%s returned offer", plugin_id)
        return result
    except Exception as e:
        logger.error("Error in GET /v1/market/offer/%s: %s: %s", plugin_id, type(e).__name__, str(e))
        raise


@router.post("/v1/market/offer", dependencies=[Depends(require_market_api_key)])
async def register_offer(service_data: dict[str, Any], svc: Annotated[MarketService, Depends(get_market_service)]) -> Any:
    """Register or update a market offer"""
    try:
        logger.info("POST /v1/market/offer called with data keys: %s", service_data.keys())
        result = await svc.register_software_service(service_data)
        logger.info("POST /v1/market/offer registered offer: %s", result["plugin_id"])
        return result
    except OfferIdConflictError as e:
        # #2610: offer_id already held by another service row.
        logger.info("POST /v1/market/offer rejected: %s", e)
        raise HTTPException(status_code=409, detail=str(e)) from e
    except PermissionError as e:
        # Rejected provider signature — 403, not a server error.
        logger.info("POST /v1/market/offer rejected: %s", e)
        raise HTTPException(status_code=403, detail=str(e)) from e
    except ValueError as e:
        # Malformed registration (e.g. missing plugin_id) — the caller's.
        logger.info("POST /v1/market/offer rejected: %s", e)
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error("Error in POST /v1/market/offer: %s: %s", type(e).__name__, str(e))
        raise


@router.delete("/v1/market/offer/{plugin_id}", dependencies=[Depends(require_market_api_key)])
async def unregister_offer(
    plugin_id: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
    provider_address: str | None = None,
    chain_id: str | None = None,
    issued_at: int | None = None,
    signature: str | None = None,
) -> Any:
    """Unregister a market offer (provider-signed: the signer must be the offer's provider)"""
    try:
        logger.info("DELETE /v1/market/offer/%s called", plugin_id)
        result = await svc.unregister_software_service(
            plugin_id,
            {"provider_address": provider_address, "chain_id": chain_id, "issued_at": issued_at, "signature": signature},
        )
        logger.info("DELETE /v1/market/offer/%s completed", plugin_id)
        return result
    except PermissionError as e:
        # Missing or rejected provider proof, or a signer who is not the offer's provider.
        logger.info("DELETE /v1/market/offer/%s rejected: %s", plugin_id, e)
        raise HTTPException(status_code=403, detail=str(e)) from e
    except ValueError as e:
        # The service signals "not found" with ValueError; without this it surfaced as a 500.
        logger.info("DELETE /v1/market/offer/%s not found: %s", plugin_id, e)
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.error("Error in DELETE /v1/market/offer/%s: %s: %s", plugin_id, type(e).__name__, str(e))
        raise


@router.post("/v1/market/ipfs/rental-token", dependencies=[Depends(require_market_api_key)])
async def register_ipfs_rental_token(
    token_data: dict[str, Any], svc: Annotated[MarketService, Depends(get_market_service)]
) -> Any:
    """Register an access token for a paid IPFS rental."""
    try:
        logger.info("POST /v1/ipfs/rental-token called with data keys: %s", token_data.keys())
        result = await svc.register_ipfs_rental_token(token_data)
        logger.debug("POST /v1/ipfs/rental-token registered token: %s", result.get("access_key"))
        return result
    except ValueError as e:
        logger.info("Rejecting IPFS rental token registration: %s", e)
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/ipfs/rental-token: %s: %s", type(e).__name__, str(e))
        raise


@router.get("/v1/market/ipfs/rental/{access_key}")
async def get_ipfs_rental_token(
    access_key: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
    access_secret: str | None = None,
    x_access_secret: Annotated[str | None, Header()] = None,
) -> Any:
    """Validate an IPFS rental token and return its details.

    Same credential transport rule as ``/v1/market/access/{key}``: the secret
    may arrive as the ``access_secret`` query parameter (legacy callers) or
    the ``X-Access-Secret`` header, which keeps it out of URLs and access
    logs (#1448). Header wins when both are sent.
    """
    secret = x_access_secret if x_access_secret is not None else access_secret
    _warn_secret_query_transport(access_key, access_secret, x_access_secret)
    if not secret:
        return JSONResponse(status_code=401, content={"error": "access_secret is required (X-Access-Secret header preferred)"})
    try:
        logger.info("GET /v1/ipfs/rental/%s called", access_key)
        result = await svc.get_ipfs_rental_token(access_key, secret)
        if not result:
            return JSONResponse(status_code=404, content={"error": "Invalid, expired, or unknown IPFS rental token"})
        logger.info("GET /v1/ipfs/rental/%s returned token", access_key)
        return result
    except Exception as e:
        logger.error("Error in GET /v1/ipfs/rental/%s: %s: %s", access_key, type(e).__name__, str(e))
        raise


@router.get("/v1/market/offer/{plugin_id}/health")
async def get_software_offer_health(plugin_id: str, svc: Annotated[MarketService, Depends(get_market_service)]) -> Any:
    """Check the health of a software offer."""
    try:
        logger.info("GET /v1/market/offer/%s/health called", plugin_id)
        return await svc.check_software_offer_health(plugin_id)
    except ValueError as e:
        return JSONResponse(status_code=404, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in GET /v1/market/offer/%s/health: %s: %s", plugin_id, type(e).__name__, str(e))
        raise


# #2622: writable fields for knowledge-graph writes — an allow-list so a
# caller cannot smuggle ``id``/``owner``/timestamps into the model splat.
_GRAPH_WRITABLE_FIELDS = {"name", "description", "status"}
_NODE_WRITABLE_FIELDS = {"node_type", "label", "properties"}
_EDGE_WRITABLE_FIELDS = {"source_node_id", "target_node_id", "edge_type", "properties", "weight"}


async def _graph_write_gate(
    svc: MarketService,
    graph_id: str,
    is_operator: bool,
    signer: str | None,
) -> JSONResponse | None:
    """#2622: node/edge writes need an existing graph owned by the signer.

    Returns a ready error response, or None when the write may proceed.
    Runs after ``_party_signature_precheck`` so the signer is already a
    verified address (or the caller is the operator).
    """
    graph = await svc.get_knowledge_graph(graph_id)
    if graph is None:
        return JSONResponse(status_code=404, content={"error": f"Knowledge graph not found: {graph_id}"})
    if is_operator:
        return None
    owner = _canonical_or_none(getattr(graph, "owner", None))
    if owner is None or signer != owner:
        return JSONResponse(status_code=403, content={"error": "signer is not this graph's owner"})
    return None


@router.post("/v1/knowledge-graph", dependencies=[Depends(require_market_api_key)])
async def create_graph(
    graph_data: dict[str, Any],
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
) -> Any:
    """Create a new knowledge graph"""
    try:
        logger.info("POST /v1/knowledge-graph called with data keys: %s", graph_data.keys())
        # #2622: a graph is owned state — creation needs a party signature
        # (or the operator credential), and ``owner`` is server-derived:
        # the recovered signer for callers, an operator-supplied value
        # otherwise. Caller-supplied ``owner``/``id`` never reach the row.
        is_operator, signer, gate_error = await _party_signature_precheck(
            request, graph_data, "/v1/knowledge-graph", action="knowledge graph creation"
        )
        if gate_error is not None:
            return gate_error
        clean = {k: v for k, v in graph_data.items() if k in _GRAPH_WRITABLE_FIELDS}
        clean["owner"] = signer if signer else str(graph_data.get("owner") or "")
        result = await svc.create_graph(clean)
        logger.info("POST /v1/knowledge-graph created graph with id: %s", result["id"])
        return result
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/knowledge-graph: %s: %s", type(e).__name__, str(e))
        raise


@router.post("/v1/knowledge-graph/{graph_id}/nodes", dependencies=[Depends(require_market_api_key)])
async def add_node(
    graph_id: str,
    node_data: dict[str, Any],
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
) -> Any:
    """Add a node to a knowledge graph"""
    try:
        is_operator, signer, gate_error = await _party_signature_precheck(
            request, node_data, f"/v1/knowledge-graph/{graph_id}/nodes", action="knowledge graph node write"
        )
        if gate_error is not None:
            return gate_error
        owner_gate = await _graph_write_gate(svc, graph_id, is_operator, signer)
        if owner_gate is not None:
            return owner_gate
        clean = {k: v for k, v in node_data.items() if k in _NODE_WRITABLE_FIELDS}
        clean["graph_id"] = graph_id
        logger.info("POST /v1/knowledge-graph/%s/nodes called", graph_id)
        result = await svc.add_node(clean)
        logger.info("Added node with id: %s", result["id"])
        return result
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/knowledge-graph/%s/nodes: %s: %s", graph_id, type(e).__name__, str(e))
        raise


async def _validate_edge_payload(svc: MarketService, clean: dict[str, Any], graph_id: str) -> None:
    """#2622: edge weight must be finite; endpoints must be nodes in THIS
    graph — a foreign or dangling reference would corrupt the graph."""
    weight = clean.get("weight")
    if weight is not None:
        try:
            weight_f = float(weight)
        except (TypeError, ValueError) as exc:
            raise ValueError("edge weight must be a finite number") from exc
        if not (weight_f == weight_f and abs(weight_f) != float("inf")):
            raise ValueError("edge weight must be a finite number")
        clean["weight"] = weight_f
    for field in ("source_node_id", "target_node_id"):
        node_id = clean.get(field)
        if not node_id:
            raise ValueError(f"edge requires {field}")
        node = await svc.get_graph_node(str(node_id))
        if node is None or node.graph_id != graph_id:
            raise ValueError(f"{field} does not reference a node in this graph")


@router.post("/v1/knowledge-graph/{graph_id}/edges", dependencies=[Depends(require_market_api_key)])
async def add_edge(
    graph_id: str,
    edge_data: dict[str, Any],
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
) -> Any:
    """Add an edge to a knowledge graph"""
    try:
        is_operator, signer, gate_error = await _party_signature_precheck(
            request, edge_data, f"/v1/knowledge-graph/{graph_id}/edges", action="knowledge graph edge write"
        )
        if gate_error is not None:
            return gate_error
        owner_gate = await _graph_write_gate(svc, graph_id, is_operator, signer)
        if owner_gate is not None:
            return owner_gate
        clean = {k: v for k, v in edge_data.items() if k in _EDGE_WRITABLE_FIELDS}
        await _validate_edge_payload(svc, clean, graph_id)
        clean["graph_id"] = graph_id
        logger.info("POST /v1/knowledge-graph/%s/edges called", graph_id)
        result = await svc.add_edge(clean)
        logger.info("Added edge with id: %s", result["id"])
        return result
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/knowledge-graph/%s/edges: %s: %s", graph_id, type(e).__name__, str(e))
        raise


@router.get("/v1/knowledge-graph/{graph_id}")
async def query_graph(graph_id: str, svc: Annotated[MarketService, Depends(get_market_service)]) -> Any:
    """Query a knowledge graph"""
    try:
        logger.info("GET /v1/knowledge-graph/%s called", graph_id)
        result = await svc.query_graph(graph_id)
        return result
    except Exception as e:
        logger.error("Error in GET /v1/knowledge-graph/%s: %s: %s", graph_id, type(e).__name__, str(e))
        raise


class RatingRequest(BaseModel):
    """Request model for service rating"""

    rating: float
    reviewer_id: str
    comment: str = ""
    # #2508: wallet-signature proof — the recovered signer must equal
    # reviewer_id (same jobs-request scheme as the signed job routes).
    signer_address: str | None = None
    chain_id: str | None = None
    issued_at: int | None = None
    signature: str | None = None


@router.post("/v1/market/offer/{service_id}/rate", dependencies=[Depends(require_market_api_key)])
async def rate_service(
    service_id: str, rating_data: RatingRequest, svc: Annotated[MarketService, Depends(get_market_service)]
) -> Any:
    """Rate a market service offer"""
    try:
        logger.info("POST /v1/market/offer/%s/rate called with rating=%s", service_id, rating_data.rating)
        # #2508: reviewer_id is self-declared unless proven — require the
        # reviewer's wallet signature before touching service state so an
        # unsigned caller cannot probe existence or forge a rating.
        sig_error = rating_signature_error(
            service_id=service_id,
            rating=rating_data.rating,
            reviewer_id=rating_data.reviewer_id,
            comment=rating_data.comment or "",
            signer_address=rating_data.signer_address,
            chain_id=rating_data.chain_id,
            issued_at=rating_data.issued_at,
            signature=rating_data.signature,
        )
        if sig_error is not None:
            return sig_error
        # `add_service_rating` never checked that the service exists, and the aggregate it
        # then updates is guarded by `if service:` -- so rating a service that is not there
        # answered 200 and wrote an orphan row that no aggregate would ever count (V23-81).
        # A service id resolves either way round, the same two lookups `get_service_ratings`
        # does below.
        try:
            service = await svc.get_software_service(service_id) or await svc.get_service_by_offer_id(service_id)
        except AmbiguousOfferIdError as e:
            # #2610: duplicate offer_id rows — 409, not a 500.
            return JSONResponse(status_code=409, content={"error": str(e)})
        if not service:
            return JSONResponse(status_code=404, content={"error": "Service not found"})
        rating = await svc.add_service_rating(
            service_id=service_id,
            rating=rating_data.rating,
            reviewer_id=rating_data.reviewer_id,
            comment=rating_data.comment,
            service=service,
        )
        return {
            "status": "success",
            "rating": {
                "id": rating.id,
                "service_id": rating.service_id,
                "rating": rating.rating,
                "reviewer_id": rating.reviewer_id,
                "comment": rating.comment,
                "created_at": rating.created_at.isoformat() if rating.created_at else None,
            },
        }
    except ValueError as e:
        logger.error("Validation error in rate_service: %s", str(e))
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception as e:
        logger.error("Error in POST /v1/market/offer/%s/rate: %s: %s", service_id, type(e).__name__, str(e))
        raise


@router.get("/v1/market/offer/{service_id}/ratings")
async def get_service_ratings(
    service_id: str,
    svc: Annotated[MarketService, Depends(get_market_service)],
    # Paging that could not be omitted: both were required, so "give me the first page" was
    # spelled `?limit=50&offset=0` or it was a 422. The service's own `limit: int = 50,
    # offset: int = 0` say what the first page should be; these now say the same thing.
    limit: int = 50,
    offset: int = 0,
) -> Any:
    """Get ratings for a market service offer"""
    try:
        logger.info("GET /v1/market/offer/%s/ratings called", service_id)
        limit = min(max(limit, 1), max_page_size())
        offset = max(offset, 0)
        ratings = await svc.get_service_ratings(service_id, limit, offset)
        try:
            service = await svc.get_software_service(service_id)
            if not service:
                service = await svc.get_service_by_offer_id(service_id)
        except AmbiguousOfferIdError as e:
            # #2610: duplicate offer_id rows — 409, not a 500.
            return JSONResponse(status_code=409, content={"error": str(e)})
        # The handler already resolved the service and already knew it was absent; it just
        # never said so, answering 200 with a zeroed `service_info` and an empty list that a
        # client cannot tell from a real service nobody has rated yet (V23-81).
        if not service:
            return JSONResponse(status_code=404, content={"error": "Service not found"})
        service_info = {
            "avg_rating": service.get("avg_rating", 0.0),
            "rating_count": service.get("rating_count", 0),
        }
        return {
            "service_id": service_id,
            "service_info": service_info,
            "ratings": ratings,
            "count": len(ratings),
            "limit": limit,
            "offset": offset,
        }
    except Exception as e:
        logger.error("Error in GET /v1/market/offer/%s/ratings: %s: %s", service_id, type(e).__name__, str(e))
        raise


@router.get("/v1/market/offer-by-id/{offer_id}")
async def get_offer_by_id(offer_id: str, svc: Annotated[MarketService, Depends(get_market_service)]) -> Any:
    """Get a market service offer by offer_id (blockchain offer ID)"""
    try:
        logger.info("GET /v1/market/offer-by-id/%s called", offer_id)
        try:
            service = await svc.get_service_by_offer_id(offer_id)
        except AmbiguousOfferIdError as e:
            # #2610: duplicate offer_id rows — 409, not a 500.
            return JSONResponse(status_code=409, content={"error": str(e)})
        if not service:
            return JSONResponse(status_code=404, content={"error": "Service not found"})
        return service
    except Exception as e:
        logger.error("Error in GET /v1/market/offer-by-id/%s: %s: %s", offer_id, type(e).__name__, str(e))
        raise


@router.get("/v1/market/ratings/unsynced")
async def get_unsynced_ratings(
    svc: Annotated[MarketService, Depends(get_market_service)],
    # Same accident, same shape: the service declares `limit: int = 100`.
    limit: int = 100,
) -> Any:
    """Get ratings that haven't been synced to remote nodes"""
    try:
        logger.info("GET /v1/market/ratings/unsynced called")
        limit = min(max(limit, 1), max_page_size())
        ratings = await svc.get_unsynced_ratings(limit)
        return {"ratings": ratings, "count": len(ratings)}
    except Exception as e:
        logger.error("Error in GET /v1/market/ratings/unsynced: %s: %s", type(e).__name__, str(e))
        raise


@router.post("/v1/market/ratings/sync", dependencies=[Depends(require_market_operator_key)])
async def sync_ratings(ratings: list[dict[str, Any]], svc: Annotated[MarketService, Depends(get_market_service)]) -> Any:
    """Sync ratings from remote node.

    #2519: synced rows carry a caller-supplied ``reviewer_id`` with no
    # signature to check — the local ``/rate`` path's #2508 proof and #1584
    # job binding cannot be re-verified here, so inserts are restricted to
    # the operator credential. ``MARKET_API_KEY`` is distributed to users
    # and must not mint rating rows under arbitrary reviewer ids.
    """
    try:
        logger.info("POST /v1/market/ratings/sync called with %s ratings", len(ratings))
        result = await svc.sync_ratings_from_remote(ratings)
        return {"status": "success", **result}
    except Exception as e:
        logger.error("Error in POST /v1/market/ratings/sync: %s: %s", type(e).__name__, str(e))
        raise


@router.post("/v1/market/ratings/mark-synced", dependencies=[Depends(require_market_operator_key)])
async def mark_ratings_synced(rating_ids: list[str], svc: Annotated[MarketService, Depends(get_market_service)]) -> Any:
    """Mark ratings as synced to remote nodes.

    #2614: same tier as ``ratings/sync`` (#2519) — the user-tier key is
    distributed to CLI users, so it must not be able to stop arbitrary
    ratings from syncing.
    """
    try:
        logger.info("POST /v1/market/ratings/mark-synced called with %s IDs", len(rating_ids))
        count = await svc.mark_ratings_synced(rating_ids)
        return {"status": "success", "marked_synced": count}
    except Exception as e:
        logger.error("Error in POST /v1/market/ratings/mark-synced: %s: %s", type(e).__name__, str(e))
        raise


async def _transactions_offer_gate(
    request: Request, transaction_data: dict[str, Any], svc: MarketService
) -> JSONResponse | None:
    """#2847/AUDIT-MONEY-36: run the ``/v1/market/offers`` provider gate on the
    transactions offer body.

    The signature binds the offer body, not the ``type``/``action`` envelope —
    strip the wrapper so the same proof artifact verifies on both routes (the
    gate's route binding stays "/v1/market/offers" for both). Provider aliases
    resolve on the body itself, same order as ``/v1/market/offers``, so the
    gate and ``create_offer`` see the same provider; ephemeral proof fields are
    then stripped (``chain_id`` stays — it is a real ``MarketOffer`` field and
    doubles as the signature chain), the same strip the offers route applies.
    """
    from .offers import _offer_create_gate

    if "provider" not in transaction_data:
        if "wallet" in transaction_data:
            transaction_data["provider"] = transaction_data["wallet"]
        elif "metadata" in transaction_data and "provider" in transaction_data.get("metadata", {}):
            transaction_data["provider"] = transaction_data["metadata"]["provider"]
    offer_body = {k: v for k, v in transaction_data.items() if k not in ("type", "action")}
    offer_gate = await _offer_create_gate(request, offer_body, svc)
    if offer_gate is not None:
        return offer_gate
    for ephemeral in ("signer_address", "issued_at", "signature"):
        transaction_data.pop(ephemeral, None)
    return None


@router.post("/v1/transactions", dependencies=[Depends(require_market_api_key)])
async def submit_transaction(
    transaction_data: dict[str, Any],
    request: Request,
    svc: Annotated[MarketService, Depends(get_market_service)],
    session: Annotated[AsyncSession, Depends(get_session_dep)],
) -> Any:
    """Submit market transaction.

    #2616: the offer path goes through ``MarketService.create_offer`` — the
    same status/money/expires_at validation and caller-id replay the
    ``/v1/market/offers`` route gets — instead of splatting the body into
    the model unchecked.

    #2847/AUDIT-MONEY-36: the offer action also runs ``_offer_create_gate`` —
    the same provider wallet-signature proof ``/v1/market/offers`` requires.
    ``MARKET_API_KEY`` is user-tier; without the gate any key holder could
    mint offers naming an arbitrary provider that later reach escrow.
    """
    from aitbc_shared import MarketOffer

    transaction_type = transaction_data.get("type")
    action = transaction_data.get("action")
    if transaction_type != "market":
        return JSONResponse(status_code=400, content={"error": "Invalid transaction type for market service"})
    try:
        if action == "offer":
            offer_gate = await _transactions_offer_gate(request, transaction_data, svc)
            if offer_gate is not None:
                return offer_gate
            # #1553: a caller-supplied offer id is the natural idempotency
            # key — a retry replays success instead of dying on the PK. The
            # gate above already refused ids owned by a different provider.
            offer_id = transaction_data.get("id")
            if offer_id:
                existing = await session.get(MarketOffer, str(offer_id))
                if existing is not None:
                    return {"status": "success", "deduplicated": True, "offer_id": str(offer_id)}
            await svc.create_offer(transaction_data)
        else:
            return JSONResponse(
                status_code=400, content={"error": f"Invalid action: {action}. Only 'offer' is currently supported"}
            )
        return {"status": "success"}
    except ValueError as exc:
        # Caller-supplied field failed validation (e.g. malformed expires_at).
        return JSONResponse(status_code=400, content={"error": str(exc)})
    except Exception:
        logger.exception("Transaction submission error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@router.get("/v1/transactions")
async def get_transactions(
    session: Annotated[AsyncSession, Depends(get_session_dep)],
    # Four filters that the body below already treats as optional -- it branches on
    # `not action` and guards `if status:` and `if island_id:` -- but which FastAPI made
    # required, so an unfiltered "list the transactions" answered 422. Listing everything is
    # what no filter means, and now says so.
    action: str | None = None,
    status: str | None = None,
    island_id: str | None = None,
    # Accepted and ignored. Nothing in this handler reads it, and the rows it returns are all
    # `"action": "offer"`, so there is no field for it to select on. Kept rather than removed
    # so a caller already sending it is not met with a changed contract; wiring it up or
    # dropping it is a separate decision, recorded in the release log.
    transaction_type: str | None = None,
) -> Any:
    """Query market transactions"""
    from sqlalchemy import select

    from aitbc_shared import MarketOffer

    try:
        transactions = []
        if action == "offer" or not action:
            result = await session.execute(select(MarketOffer).limit(max_page_size()))
            offers = result.scalars().all()
            transactions.extend(
                [
                    {
                        "id": o.id,
                        "action": "offer",
                        "provider": o.provider,
                        "capacity": o.capacity,
                        "price": o.price,
                        "status": o.status,
                        "gpu_model": o.gpu_model,
                        "gpu_memory_gb": o.gpu_memory_gb,
                        "gpu_count": o.gpu_count,
                        "price_per_hour": o.price_per_hour,
                        "region": o.region,
                        "created_at": o.created_at.isoformat() if o.created_at else None,
                    }
                    for o in offers
                ]
            )
        if status:
            transactions = [t for t in transactions if t.get("status") == status]
        if island_id:
            transactions = [t for t in transactions if t.get("provider") == island_id]
        return transactions
    except Exception:
        logger.exception("Transaction query error")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


# ============================================================================
# v0.7.4 §B4: Governance-triggered parameter change API
# ============================================================================


class ParameterChangeRequest(BaseModel):
    """Request body for applying a governance-approved parameter change."""

    proposal_id: str = Field(..., description="Governance proposal ID that approved this change")
    target_service: str = Field(default="market", description="Service type (must be 'market')")
    parameter_name: str = Field(..., description="Name of the parameter to change")
    old_value: Any = Field(default=None, description="Expected old value (for validation)")
    new_value: Any = Field(..., description="New value to apply")
    description: str = Field(default="", description="Human-readable description of the change")


# Allowed parameters that governance can change on the market service.
# Only settings that are actually read may be on this list (#5124) —
# `matching_algorithm` was accepted here without being a setting at all,
# so such a proposal reported "applied" and did nothing.
_MARKET_GOVERNANCE_PARAMETERS: dict[str, type] = {
    "default_chain_id": str,
    "agent_coordinator_url": str,
}


async def _persist_governance_parameter(parameter_name: str, value: Any, proposal_id: str) -> None:
    """Write-through durability for governance-applied settings (#5124)."""
    from datetime import UTC, datetime

    from sqlmodel import select

    from ..domain.market import MarketGovernanceParameter
    from ..storage import get_session_context

    async with get_session_context() as session:
        row = (
            (
                await session.execute(
                    select(MarketGovernanceParameter).where(MarketGovernanceParameter.parameter_name == parameter_name)
                )
            )
            .scalars()
            .first()
        )
        if row is None:
            row = MarketGovernanceParameter(parameter_name=parameter_name, value=value, proposal_id=proposal_id)
            session.add(row)
        else:
            row.value = value
            row.proposal_id = proposal_id
            row.applied_at = datetime.now(UTC).replace(tzinfo=None)
        await session.commit()


async def load_governance_parameter_overrides() -> int:
    """Re-apply persisted governance overrides onto the freshly env-loaded
    settings at startup (#5124). Returns the number applied. Rows for names
    no longer on the allowlist are left in place but not applied — a value
    governance cannot re-apply must not silently take effect either.
    """
    from sqlmodel import select

    from ..domain.market import MarketGovernanceParameter
    from ..storage import get_session_context

    applied = 0
    async with get_session_context() as session:
        rows = (await session.execute(select(MarketGovernanceParameter))).scalars().all()
    for row in rows:
        param_type = _MARKET_GOVERNANCE_PARAMETERS.get(row.parameter_name)
        if param_type is None:
            logger.warning(
                "Ignoring persisted governance override for unknown parameter %s (proposal=%s)",
                row.parameter_name,
                row.proposal_id,
            )
            continue
        setattr(settings, row.parameter_name, param_type(row.value))
        applied += 1
        logger.info(
            "Re-applied governance parameter override at startup: %s = %s (proposal=%s)",
            row.parameter_name,
            row.value,
            row.proposal_id,
        )
    return applied


@router.post("/v1/market/parameters/apply", dependencies=[Depends(require_market_operator_key)])
async def apply_market_parameter(
    request: ParameterChangeRequest,
    authenticated: Annotated[dict[str, Any], Depends(require_market_operator_key)],
) -> dict[str, Any]:
    """Apply a governance-approved parameter change to the market service (v0.7.4 §B4).

    #2605: this rewrites live service config (``default_chain_id``,
    ``agent_coordinator_url``) — the distributed user-tier key must not
    reach it. Operator tier only; the governance executor carries
    ``MARKET_OPERATOR_API_KEY`` for this call.

    Validates that the parameter is known and the old_value matches the
    current config, then applies the new value to the running settings.
    """
    if request.target_service != "market":
        return JSONResponse(  # type: ignore[return-value]
            status_code=400, content={"error": f"target_service must be 'market', got '{request.target_service}'"}
        )

    param_type = _MARKET_GOVERNANCE_PARAMETERS.get(request.parameter_name)
    if param_type is None:
        return JSONResponse(  # type: ignore[return-value]
            status_code=400,
            content={
                "error": f"Unknown parameter: {request.parameter_name}",
                "allowed": sorted(_MARKET_GOVERNANCE_PARAMETERS),
            },
        )

    current_value = getattr(settings, request.parameter_name, None)
    if request.old_value is not None and str(current_value) != str(request.old_value):
        return JSONResponse(  # type: ignore[return-value]
            status_code=409,
            content={
                "error": f"old_value mismatch: expected {request.old_value} but current is {current_value}",
            },
        )

    # SSRF-AUDIT-1 (#1523): agent_coordinator_url is POSTed to on every
    # match->task submit — reject loopback/link-local/metadata targets
    # (private fleet LAN allowed). Loopback deployments must allowlist the
    # target via AITBC_OUTBOUND_URL_ALLOWED_TARGETS.
    if request.parameter_name == "agent_coordinator_url":
        try:
            validate_fleet_outbound_url(str(request.new_value))
        except ValueError as e:
            return JSONResponse(status_code=400, content={"error": f"invalid agent_coordinator_url: {e}"})  # type: ignore[return-value]

    # Apply the change — durable write FIRST, then the running process
    # (#5124): the value persisted without the in-memory effect is a
    # one-restart delay; the reverse order loses it at the next restart
    # while the proposal reads executed.
    try:
        await _persist_governance_parameter(request.parameter_name, param_type(request.new_value), request.proposal_id)
        setattr(settings, request.parameter_name, param_type(request.new_value))
        logger.info(
            "Applied governance parameter change: %s = %s (proposal=%s)",
            request.parameter_name,
            request.new_value,
            request.proposal_id,
        )
        from datetime import UTC, datetime

        return {
            "proposal_id": request.proposal_id,
            "applied": True,
            "parameter_name": request.parameter_name,
            "old_value": current_value,
            "new_value": request.new_value,
            "applied_at": datetime.now(UTC).isoformat(),
            "message": f"Parameter {request.parameter_name} updated successfully",
        }
    except Exception:
        logger.exception("Failed to apply parameter change")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})  # type: ignore[return-value]


# ============================================================================
# v0.6.6: Edge node advertisement & health endpoints
# ============================================================================


class EdgeAdvertiseRequest(BaseModel):
    """Request body for edge node advertisement (POST /v1/market/edge-advertise)."""

    node_id: str = Field(..., description="Unique edge node identifier")
    endpoint: str = Field(default="", description="Edge service endpoint URL")
    node_type: str = Field(default="edge")
    service: str = Field(default="aitbc-edge")
    gpu_models: list[str] = Field(default_factory=list)
    gpu_count: int = Field(default=0)
    total_vram: int = Field(default=0)
    region: str = Field(default="")
    capabilities: list[str] = Field(default_factory=list)
    gpus: list[dict[str, Any]] = Field(default_factory=list, description="Raw GPU profiles from edge service")
    # #2621: wallet-signature fields — a non-operator caller must prove the
    # node identity it advertises; ``owner_address`` is operator-only and
    # pre-binds the advertisement's owner.
    signer_address: str | None = None
    chain_id: str | None = None
    issued_at: int | None = None
    signature: str | None = None
    owner_address: str = Field(default="")


def _edge_advertise_identity(
    http_request: Request, request: EdgeAdvertiseRequest
) -> tuple[bool, str | None, JSONResponse | None]:
    """#2621: resolve the advertiser identity — the operator credential, or
    the wallet signer recovered from a route-bound signature over
    ``{node_id, endpoint}``. Returns ``(is_operator, signer, error)``; the
    caller returns ``error`` when it is not None."""
    if _is_operator(http_request):
        return True, None, None
    if not any(
        (
            request.signer_address,
            request.chain_id,
            request.issued_at is not None,
            request.signature,
        )
    ):
        return (
            False,
            None,
            JSONResponse(
                status_code=403,
                content={"error": "edge advertisement requires a node wallet signature or the operator credential"},
            ),
        )
    error, recovered = verify_jobs_request_signature(
        signer_address=request.signer_address,
        chain_id=request.chain_id,
        issued_at=request.issued_at,
        route="/v1/market/edge-advertise",
        signature=request.signature,
        expected_chain_id=settings.default_chain_id or resolve_chain_id(),
        binding={"node_id": request.node_id, "endpoint": request.endpoint},
    )
    if error or not recovered:
        return False, None, JSONResponse(status_code=403, content={"error": error or "invalid edge advertisement signature"})
    return False, canonical_address(recovered), None


@router.post("/v1/market/edge-advertise", dependencies=[Depends(require_market_api_key)])
async def edge_advertise(
    request: EdgeAdvertiseRequest,
    http_request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Any:
    """Register or update an edge node's GPU capabilities in the market (v0.6.6).

    Edge nodes call this endpoint on startup to advertise their available
    GPU resources. If the node_id already exists, the record is updated —
    but only by the identity that owns it (#2621).
    """
    from datetime import UTC, datetime
    from sqlalchemy import select

    from ..domain.market import EdgeNodeAdvertisement

    # #2621: the endpoint is stored and later fetched by peers — apply the
    # same outbound-URL validation as the parameter route.
    if request.endpoint:
        try:
            validate_fleet_outbound_url(request.endpoint)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": f"endpoint: {exc}"})

    # #2621: the advertisement is bound to a node identity — a wallet
    # signature over the route-bound {node_id, endpoint} (or the operator
    # credential). The recovered signer owns the row: first write binds it,
    # later writes must come from the same address.
    is_operator, signer, identity_error = _edge_advertise_identity(http_request, request)
    if identity_error is not None:
        return identity_error

    # Extract gpu_models from gpus list if not provided directly
    gpu_models = request.gpu_models
    if not gpu_models and request.gpus:
        gpu_models = [g.get("model", "Unknown") for g in request.gpus]
    gpu_count = request.gpu_count or len(request.gpus)
    total_vram = request.total_vram or sum(g.get("memory_gb", 0) for g in request.gpus)
    capabilities = request.capabilities
    if not capabilities and request.gpus:
        capabilities = list(set(c for g in request.gpus for c in g.get("capabilities", [])))

    stmt = select(EdgeNodeAdvertisement).where(EdgeNodeAdvertisement.node_id == request.node_id)  # type: ignore[arg-type]
    result = await session.execute(stmt)
    existing = result.scalars().first()

    now = datetime.now(UTC).replace(tzinfo=None)
    if existing:
        if not is_operator:
            existing_owner = _canonical_or_none(existing.owner_address)
            if existing_owner is not None and existing_owner != signer:
                return JSONResponse(
                    status_code=403,
                    content={"error": "edge advertisement belongs to a different node identity"},
                )
            # First signed write on a legacy unowned row binds the signer.
            existing.owner_address = signer or ""
        existing.endpoint = request.endpoint
        existing.gpu_models = gpu_models
        existing.gpu_count = gpu_count
        existing.total_vram = total_vram
        existing.region = request.region
        existing.capabilities = capabilities
        existing.updated_at = now
        await session.commit()
        logger.info("Updated edge node advertisement: %s", request.node_id)
        return {"status": "updated", "node_id": request.node_id, "gpu_count": gpu_count}
    else:
        owner = ""
        if is_operator:
            owner = _canonical_or_none(request.owner_address) or ""
        else:
            owner = signer or ""
        adv = EdgeNodeAdvertisement(
            node_id=request.node_id,
            owner_address=owner,
            endpoint=request.endpoint,
            node_type=request.node_type,
            service=request.service,
            gpu_models=gpu_models,
            gpu_count=gpu_count,
            total_vram=total_vram,
            region=request.region,
            capabilities=capabilities,
            created_at=now,
            updated_at=now,
        )
        session.add(adv)
        await session.commit()
        logger.info("Registered new edge node advertisement: %s", request.node_id)
        return {"status": "registered", "node_id": request.node_id, "gpu_count": gpu_count}


@router.get("/v1/market/edge-advertise")
async def list_edge_nodes(session: Annotated[AsyncSession, Depends(get_session)], region: str | None = None) -> dict[str, Any]:
    """List all registered edge nodes (v0.6.6)."""
    from sqlalchemy import select

    from ..domain.market import EdgeNodeAdvertisement

    stmt = select(EdgeNodeAdvertisement).where(EdgeNodeAdvertisement.status == "active")  # type: ignore[arg-type]
    if region:
        stmt = stmt.where(EdgeNodeAdvertisement.region == region)  # type: ignore[arg-type]
    # Same ceiling as every other public list path — this route was the one
    # unbounded read left (#1507).
    stmt = stmt.limit(max_page_size())
    result = await session.execute(stmt)
    nodes = result.scalars().all()
    return {
        "nodes": [
            {
                "node_id": n.node_id,
                "endpoint": n.endpoint,
                "gpu_models": n.gpu_models,
                "gpu_count": n.gpu_count,
                "total_vram": n.total_vram,
                "region": n.region,
                "capabilities": n.capabilities,
                "health_score": n.health_score,
                "status": n.status,
            }
            for n in nodes
        ],
        "total": len(nodes),
    }


@router.get("/v1/market/edge/{node_id}/health")
async def get_edge_health(node_id: str, session: Annotated[AsyncSession, Depends(get_session)]) -> dict[str, Any]:
    """Get health status for a specific edge node (v0.6.6).

    Returns the edge node's health score, last health check time, and
    basic capability info from the market database.
    """
    from sqlalchemy import select

    from ..domain.market import EdgeNodeAdvertisement

    stmt = select(EdgeNodeAdvertisement).where(EdgeNodeAdvertisement.node_id == node_id)  # type: ignore[arg-type]
    result = await session.execute(stmt)
    node = result.scalars().first()
    if not node:
        return JSONResponse(status_code=404, content={"error": f"Edge node {node_id} not found"})  # type: ignore[return-value]
    return {
        "node_id": node.node_id,
        "health_score": node.health_score,
        "last_health_check": node.last_health_check,
        "status": node.status,
        "gpu_count": node.gpu_count,
        "endpoint": node.endpoint,
        "region": node.region,
    }
