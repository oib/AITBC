"""
Workflow Router for AITBC Agent Coordinator
Provides API endpoints for workflow management and execution
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from aitbc.aitbc_logging import get_logger

from ..services.agent_auth import AgentPrincipal, authorize_admin_scope, optional_agent
from ..workflow import get_orchestrator

logger = get_logger(__name__)
router = APIRouter(prefix="/api/v1/agent/workflows", tags=["workflows"])


class CreateWorkflowRequest(BaseModel):
    """Request to create a workflow"""

    name: str = Field(..., description="Workflow name")
    description: str = Field(default="", description="Workflow description")
    steps: list[dict[str, Any]] = Field(..., description="Workflow steps")
    created_by: str = Field(default="", description="Creator identifier")
    chain_id: str | None = Field(None, description="Chain ID for workflow execution")  # v0.6.5


class ExecuteWorkflowRequest(BaseModel):
    """Request to execute a workflow"""

    input_parameters: dict[str, Any] = Field(default_factory=dict, description="Input parameters for workflow")
    chain_id: str | None = Field(None, description="Chain ID to execute on")  # v0.6.5


class WorkflowResponse(BaseModel):
    """Workflow response"""

    workflow_id: str
    name: str
    description: str
    steps: list[dict[str, Any]]
    created_at: str
    created_by: str


class ExecutionResponse(BaseModel):
    """Workflow execution response"""

    execution_id: str
    workflow_id: str
    status: str
    current_step_index: int
    results: dict[str, Any]
    error: str | None
    started_at: str
    completed_at: str | None
    steps: list[dict[str, Any]]


async def _require_workflow_admin(request: Request) -> AgentPrincipal | None:
    """Admin/operator gate for the workflow surface (#3003).

    These routes briefly reused the coin-request ``_require_api_key``
    pass-through, which accepts ``FOLLOWER_API_KEY`` — a credential the
    fleet provisions to *every* follower because it is designed to be
    widely distributed. That is safe for ``/register`` + ``/execute``
    coin requests; it is not safe for workflow create/execute/cancel.

    The correct credential is operator-grade, resolved through the shared
    principal machinery: ``COORDINATOR_API_KEY`` (``X-Api-Key`` or Bearer)
    or an admin/operator JWT yields an ``is_admin`` principal;
    ``FOLLOWER_API_KEY``, agent JWTs, and scoped API keys do not. Mode
    semantics match every other admin surface — ``authorize_admin_scope``
    rejects anonymous callers in advisory/enforce and 403s non-admin
    principals in enforce.

    Returns the principal so callers can record authenticated identity
    (#3480).
    """
    principal = await optional_agent(request)
    authorize_admin_scope(principal, "workflow_admin")
    return principal


@router.post("", summary="Create workflow", response_model=WorkflowResponse, dependencies=[Depends(_require_workflow_admin)])
async def create_workflow(request: Request, req: CreateWorkflowRequest) -> dict[str, Any]:
    """Create a new workflow definition"""
    try:
        orchestrator = get_orchestrator()
        # #3480: created_by records the authenticated principal, not
        # caller free text; anonymous advisory callers fall back to the
        # request field. The admin gate already ran as a route dependency;
        # resolve the principal once more for its identity (cheap, and
        # keeps the dependency list uniform across the six routes).
        principal = await optional_agent(request)
        created_by = principal.agent_id if principal else req.created_by
        workflow = await orchestrator.create_workflow(
            name=req.name, steps=req.steps, created_by=created_by, description=req.description
        )
        return workflow.to_dict()
    except ValueError as e:
        # #3480/#3478: bad step names/dependency refs/cycles and invalid
        # step timeout/max_retries are client errors.
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error("Error creating workflow: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post(
    "/{workflow_id}/execute",
    summary="Execute workflow",
    response_model=ExecutionResponse,
    dependencies=[Depends(_require_workflow_admin)],
)
async def execute_workflow(request: Request, workflow_id: str, req: ExecuteWorkflowRequest) -> dict[str, Any]:
    """Execute a workflow"""
    try:
        orchestrator = get_orchestrator()
        execution = await orchestrator.execute_workflow(workflow_id=workflow_id, input_parameters=req.input_parameters)
        return execution.to_dict()
    except ValueError as e:
        logger.error("Workflow not found: %s", e)
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.error("Error executing workflow: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get(
    "/{workflow_id}/status",
    summary="Get workflow status",
    dependencies=[Depends(_require_workflow_admin)],
)
async def get_workflow_status(request: Request, workflow_id: str) -> dict[str, Any]:
    """Get workflow execution status"""
    try:
        orchestrator = get_orchestrator()
        executions = await orchestrator.list_executions(workflow_id=workflow_id)
        if not executions:
            raise HTTPException(status_code=404, detail="No executions found for this workflow")
        latest_execution = max(executions, key=lambda e: e.started_at)
        return latest_execution.to_dict()
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting workflow status: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("", summary="List workflows", dependencies=[Depends(_require_workflow_admin)])
async def list_workflows(request: Request) -> dict[str, Any]:
    """List all workflow definitions"""
    try:
        orchestrator = get_orchestrator()
        workflows = await orchestrator.list_workflows()
        return {"workflows": [wf.to_dict() for wf in workflows], "count": len(workflows)}
    except Exception as e:
        logger.error("Error listing workflows: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/executions", summary="List executions", dependencies=[Depends(_require_workflow_admin)])
async def list_executions(request: Request, workflow_id: str | None = None) -> dict[str, Any]:
    """List workflow executions"""
    try:
        orchestrator = get_orchestrator()
        executions = await orchestrator.list_executions(workflow_id=workflow_id or "")
        return {"executions": [exec.to_dict() for exec in executions], "count": len(executions)}
    except Exception as e:
        logger.error("Error listing executions: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/executions/{execution_id}/cancel", summary="Cancel execution", dependencies=[Depends(_require_workflow_admin)])
async def cancel_execution(request: Request, execution_id: str) -> dict[str, Any]:
    """Cancel a workflow execution"""
    try:
        orchestrator = get_orchestrator()
        success = await orchestrator.cancel_execution(execution_id)
        if not success:
            raise HTTPException(status_code=404, detail="Execution not found")
        return {"status": "cancelled", "execution_id": execution_id}
    except HTTPException:
        raise
    except ValueError as e:
        # #3479: terminal executions refuse cancellation — 409, not a
        # silent rewrite of COMPLETED/FAILED history.
        raise HTTPException(status_code=409, detail=str(e)) from e
    except Exception as e:
        logger.error("Error cancelling execution: %s", e)
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e
