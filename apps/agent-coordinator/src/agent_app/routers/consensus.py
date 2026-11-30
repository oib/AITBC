from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from aitbc.aitbc_logging import get_logger
from aitbc.rate_limiting import rate_limit

from ..ai.advanced_ai import ai_integration
from ..ai.realtime_learning import learning_system
from ..config import settings
from ..consensus.distributed_consensus import distributed_consensus
from ..services.agent_auth import (
    AgentPrincipal,
    authorize_admin_scope,
    authorize_any_principal,
    optional_agent,
)

logger = get_logger(__name__)
router = APIRouter()

# Resolves the caller's principal if credentials are present, ``None``
# otherwise — the mode-gated gates decide what ``None`` means per endpoint.
OptionalAgent = Annotated[AgentPrincipal | None, Depends(optional_agent)]


def _consensus_result(result: dict[str, Any]) -> dict[str, Any]:
    """Map service-level ``{"status": "error"}`` results to HTTP errors (#3462).

    Business failures (unknown proposal/node, closed vote, bad algorithm)
    used to return HTTP 200 with an error body — callers could not
    distinguish them from success without parsing the payload.
    """
    if result.get("status") == "error":
        message = str(result.get("message", "consensus error"))
        raise HTTPException(status_code=404 if "not found" in message.lower() else 400, detail=message)
    return result


@router.post("/consensus/node/register")
@rate_limit(rate=50, per=60)
def register_consensus_node(request: Request, node_data: dict[str, Any], principal: OptionalAgent) -> dict[str, Any]:
    """Register a node in the consensus network.

    Phase C admin/operator-only: consensus membership changes are
    operator-grade, same gate class as ``tasks/queues/*/clear``.
    """
    authorize_admin_scope(principal, "consensus_node_register")
    try:
        return _consensus_result(distributed_consensus.register_node(node_data))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error registering consensus node: %s", e)
        raise HTTPException(status_code=500, detail="Failed to register consensus node") from e


@router.post("/consensus/proposal/create")
@rate_limit(rate=50, per=60)
def create_consensus_proposal(request: Request, proposal_data: dict[str, Any], principal: OptionalAgent) -> dict[str, Any]:
    """Create a new consensus proposal (Phase C admin/operator-only)."""
    authorize_admin_scope(principal, "consensus_proposal_create")
    try:
        return _consensus_result(distributed_consensus.create_proposal(proposal_data))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error creating consensus proposal: %s", e)
        raise HTTPException(status_code=500, detail="Failed to create consensus proposal") from e


@router.post("/consensus/proposal/{proposal_id}/vote")
@rate_limit(rate=50, per=60)
def cast_consensus_vote(
    request: Request, proposal_id: str, node_id: str, vote: bool, principal: OptionalAgent
) -> dict[str, Any]:
    """Cast a vote for a proposal (Phase C admin/operator-only — the
    coordinator consensus is an operator tool, not agent voting)."""
    authorize_admin_scope(principal, "consensus_vote")
    try:
        return _consensus_result(distributed_consensus.cast_vote(proposal_id, node_id, vote))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error casting consensus vote: %s", e)
        raise HTTPException(status_code=500, detail="Failed to cast consensus vote") from e


@router.get("/consensus/proposal/{proposal_id}")
@rate_limit(rate=200, per=60)
def get_proposal_status(request: Request, proposal_id: str, principal: OptionalAgent) -> dict[str, Any]:
    """Get proposal status (Phase C: any resolved principal)."""
    authorize_any_principal(principal, "consensus_proposal_status")
    try:
        return _consensus_result(distributed_consensus.get_proposal_status(proposal_id))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting proposal status: %s", e)
        raise HTTPException(status_code=500, detail="Failed to get proposal status") from e


@router.put("/consensus/algorithm")
@rate_limit(rate=50, per=60)
def set_consensus_algorithm(
    request: Request,
    principal: OptionalAgent,
    algorithm: str = Query(..., description="Consensus algorithm"),
) -> dict[str, Any]:
    """Set the consensus algorithm (Phase C admin/operator-only)."""
    authorize_admin_scope(principal, "consensus_algorithm_set")
    try:
        return _consensus_result(distributed_consensus.set_consensus_algorithm(algorithm))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error setting consensus algorithm: %s", e)
        raise HTTPException(status_code=500, detail="Failed to set consensus algorithm") from e


@router.get("/consensus/statistics")
@rate_limit(rate=200, per=60)
def get_consensus_statistics(request: Request, principal: OptionalAgent) -> dict[str, Any]:
    """Get consensus statistics (Phase C: any resolved principal — leaks
    internal consensus state to anonymous callers otherwise)."""
    authorize_any_principal(principal, "consensus_statistics")
    try:
        return _consensus_result(distributed_consensus.get_consensus_statistics())
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting consensus statistics: %s", e)
        raise HTTPException(status_code=500, detail="Failed to get consensus statistics") from e


@router.put("/consensus/node/{node_id}/status")
@rate_limit(rate=50, per=60)
def update_node_status(request: Request, node_id: str, is_active: bool, principal: OptionalAgent) -> dict[str, Any]:
    """Update node status (Phase C admin/operator-only)."""
    authorize_admin_scope(principal, "consensus_node_status")
    try:
        return _consensus_result(distributed_consensus.update_node_status(node_id, is_active))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error updating node status: %s", e)
        raise HTTPException(status_code=500, detail="Failed to update node status") from e


@router.get("/advanced-features/status")
@rate_limit(rate=200, per=60)
def get_advanced_features_status(request: Request, principal: OptionalAgent) -> dict[str, Any]:
    """Get status of all advanced features"""
    authorize_any_principal(principal, "advanced_features_status")
    try:
        consensus_stats = distributed_consensus.get_consensus_statistics()
        # #3487: the ai/ modules are simulated and default-off — report them
        # disabled instead of echoing fabricated stats as "active".
        ai_features: dict[str, Any]
        if settings.agent_ai_routes_enabled:
            learning_stats = learning_system.get_learning_statistics()
            ai_stats = ai_integration.get_ai_statistics()
            ai_features = {
                "realtime_learning": {
                    "status": "active",
                    "experiences": learning_stats.get("total_experiences", 0),
                    "learning_rate": learning_stats.get("learning_rate", 0.01),
                    "models": learning_stats.get("models_count", 0),
                },
                "advanced_ai": {
                    "status": "active",
                    "models": ai_stats.get("total_models", 0),
                    "neural_networks": ai_stats.get("total_neural_networks", 0),
                    "predictions": ai_stats.get("total_predictions", 0),
                },
            }
        else:
            ai_features = {
                "realtime_learning": {"status": "disabled"},
                "advanced_ai": {"status": "disabled"},
            }
        return {
            "status": "success",
            "timestamp": datetime.now(UTC).isoformat(),
            "features": {
                **ai_features,
                # #3462: the coordinator consensus is simulated — nodes
                # self-register via the API and no real network consumes the
                # outcomes. Report it honestly instead of hard-coding active.
                "distributed_consensus": {
                    "status": "simulated",
                    "nodes": consensus_stats.get("active_nodes", 0),
                    "proposals": consensus_stats.get("total_proposals", 0),
                    "success_rate": consensus_stats.get("success_rate", 0.0),
                    "algorithm": consensus_stats.get("current_algorithm", "majority_vote"),
                },
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting advanced features status: %s", e)
        raise HTTPException(status_code=500, detail="Failed to get advanced features status") from e
