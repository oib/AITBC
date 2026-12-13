"""
ZK Proofs Router - Zero-knowledge proof generation and verification

Provides REST API endpoints for:
- ZK proof generation for AI job receipts
- ZK proof verification
- Circuit information
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from aitbc.rate_limiting import rate_limit

from ..services import model_registry
from ..services.zk_health import run_computation_correct_health_check
from ..services.zk_proofs import (
    RECEIPT_CIRCUIT,
    ZK_BUSY_DETAIL,
    ZK_RETRY_AFTER_SECONDS,
    ZK_TIMEOUT_DETAIL,
    ZKBusyError,
    ZKTimeoutError,
    zk_proof_service,
)
from coordinator_api.contexts.infrastructure.domain import Job
from coordinator_api.storage import get_session

router = APIRouter(prefix="/zk", tags=["zk-proofs"])

_OPS_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
)

SessionDep = Depends(get_session)


class GenerateProofRequest(BaseModel):
    """Request to generate a ZK proof"""

    circuit_name: str = "receipt_public"
    inputs: dict[str, Any]
    private_inputs: dict[str, Any] | None = None


# Receipt circuits are refused on the generic /verify route: a `verified: true`
# there only means the proof is valid for the caller-supplied signals — nothing
# binds those signals to a real job. Receipt proofs must go through
# /receipt/verify, which re-derives the expected signals server-side.
RECEIPT_ONLY_CIRCUITS = {"receipt_model", "receipt_public"}


class VerifyProofRequest(BaseModel):
    """Request to verify a ZK proof.

    ``verification_key`` used to be a field here, passed straight to the verifier. A caller
    could generate their own Groth16 keypair, prove any statement, and submit proof and key
    together to be told ``verified: true``. The key is now chosen server-side from
    ``circuit_name``; a caller may say *which* circuit to check against, never *what to
    check with*.
    """

    proof: dict[str, Any]
    public_signals: list[str]
    circuit_name: str | None = None


class ProofResponse(BaseModel):
    """Response containing proof data"""

    success: bool
    proof: dict[str, Any]
    proof_id: str
    circuit_type: str
    public_signals: list[Any]


class VerificationResponse(BaseModel):
    """Response containing verification result"""

    verified: bool
    computation_correct: bool
    privacy_preserved: bool
    reason: str
    commitment: str


@router.post("/generate", response_model=ProofResponse, summary="Generate ZK proof")
@rate_limit(rate=20, per=60)
async def generate_proof(request: Request, req: GenerateProofRequest) -> ProofResponse:
    """Generate a proof against a supported circuit; it does not establish job correctness."""
    try:
        zk_service = zk_proof_service

        result = await zk_service.generate_proof(
            circuit_name=req.circuit_name,
            inputs=req.inputs,
            private_inputs=req.private_inputs,
        )

        if result is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Proof generation failed")

        return ProofResponse(
            success=True,
            proof=result["proof"],
            proof_id=result["proof_id"],
            circuit_type=result["circuit_type"],
            public_signals=result["public_signals"],
        )

    except HTTPException:
        raise
    except ZKBusyError as e:
        # CE-002 (#1171): bounded subprocess slots; shed load instead of queueing it.
        logging.getLogger(__name__).warning("/zk/generate refused: %s", e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=ZK_BUSY_DETAIL,
            headers={"Retry-After": ZK_RETRY_AFTER_SECONDS},
        ) from e
    except ZKTimeoutError as e:
        logging.getLogger(__name__).error("/zk/generate timed out: %s", e)
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=ZK_TIMEOUT_DETAIL) from e
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


@router.post("/verify", response_model=VerificationResponse, summary="Verify ZK proof")
@rate_limit(rate=50, per=60)
async def verify_proof(request: Request, req: VerifyProofRequest) -> VerificationResponse:
    """
    Verify a zero-knowledge proof.

    ``verified: true`` means the proof is cryptographically valid for the
    public signals the *caller* supplied — anyone can prove over inputs of
    their choosing. It is not evidence that a real job was computed
    correctly; that requires comparing the signals against server-derived
    ones, which is what ``/receipt/verify`` does for receipt circuits (and
    why they are refused here).

    Checks:
    - Proof structure validity
    - Commitment correctness
    - Pairing equation satisfaction
    - Timestamp freshness
    """
    # Resolve the circuit the service will actually verify against *before*
    # the receipt-circuit guard: an omitted ``circuit_name`` defaults to
    # ``RECEIPT_CIRCUIT`` inside ``verify_proof``, so checking
    # ``req.circuit_name`` alone let a missing name slip past the guard and
    # still verify against the receipt_public key (#4173).
    circuit_name = req.circuit_name if req.circuit_name is not None else RECEIPT_CIRCUIT
    if circuit_name in RECEIPT_ONLY_CIRCUITS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="receipt circuits must be verified via /receipt/verify, "
            "which binds the proof to server-derived signals from stored job state",
        )
    try:
        zk_service = zk_proof_service

        result = await zk_service.verify_proof(
            proof=req.proof,
            public_signals=req.public_signals,
            circuit_name=circuit_name,
        )

        return VerificationResponse(
            verified=result["verified"],
            computation_correct=result.get("computation_correct", False),
            privacy_preserved=result.get("privacy_preserved", False),
            reason=result.get("reason", result.get("error", "Unknown")),
            commitment=result.get("commitment", "unknown"),
        )

    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


@router.get("/info", summary="Get circuit information")
@rate_limit(rate=100, per=60)
def get_circuit_info(request: Request) -> dict[str, Any]:
    """Get information about available ZK circuits and setup parameters"""
    try:
        zk_service = zk_proof_service
        return {
            "enabled": zk_service.is_enabled(),
            "available_circuits": list(zk_service.available_circuits.keys()),
        }
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


class VerifyJobReceiptRequest(BaseModel):
    """Request to verify the stored ZK receipt proof for a completed job."""

    job_id: str


@router.post("/receipt/verify", response_model=VerificationResponse, summary="Verify a job receipt's stored ZK proof")
@rate_limit(rate=50, per=60)
async def verify_job_receipt(
    request: Request,
    req: VerifyJobReceiptRequest,
    session: Session = SessionDep,
) -> VerificationResponse:
    """Verify the ZK receipt proof that was attached to a completed job."""
    try:
        job = await run_in_threadpool(session.get, Job, req.job_id)
        if not job or not job.receipt:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Job or receipt not found",
            )

        receipt = job.receipt if isinstance(job.receipt, dict) else {}
        zk_proof = receipt.get("zk_proof")
        if not zk_proof:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No ZK proof stored for this job",
            )

        zk_service = zk_proof_service
        circuit_name = zk_proof.get("circuit") or zk_proof.get("circuit_name")

        if circuit_name == "receipt_model":
            # Re-derive the expected public signals from the job/result/model and
            # run the same public-signal binding check the coordinator used when
            # it first verified the receipt. verify_proof alone does not have
            # enough context to set computation_correct for receipt_model.
            model_id = model_registry.resolve_model_id(job, job.result)
            if not model_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Job does not specify a supported deterministic model",
                )
            model = model_registry.get_model(model_id)
            if not model:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"No model circuit registered for {model_id}",
                )
            inputs = await run_in_threadpool(model_registry.compute_public_inputs, job, job.result, model)
            expected_public = model_registry.expected_public_signals(inputs["public_inputs"])
            result = await zk_service.verify_model_proof(zk_proof["proof"], zk_proof["public_signals"], expected_public)
        else:
            result = await zk_service.verify_proof(
                proof=zk_proof["proof"],
                public_signals=zk_proof["public_signals"],
                circuit_name=circuit_name,
            )

        return VerificationResponse(
            verified=result["verified"],
            computation_correct=result.get("computation_correct", False),
            privacy_preserved=result.get("privacy_preserved", False),
            reason=result.get("reason", result.get("error", "Unknown")),
            commitment=result.get("commitment", "unknown"),
        )
    except HTTPException:
        raise
    except Exception as e:
        logging.getLogger(__name__).exception("Unhandled exception")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


@router.get("/health", summary="ZK service health check")
def health_check(request: Request) -> dict[str, Any]:
    """Check if ZK proof service is operational"""
    try:
        zk_service = zk_proof_service
        enabled = zk_service.is_enabled()
        prover = zk_service.prover_status()
        # Enabled circuits with no working prover is degraded, not healthy:
        # every proof subprocess fails on the missing runtime (#4613).
        health_status = "disabled" if not enabled else ("healthy" if prover["ready"] else "degraded")
        return {
            "status": health_status,
            "available_circuits": list(zk_service.available_circuits.keys()),
            "prover": prover,
        }
    except _OPS_ERRORS as e:
        return {"status": "unhealthy", "error": str(e)}


@router.get("/health/computation-correct", summary="computation_correct ZK gate health check")
async def computation_correct_health(request: Request) -> dict[str, Any]:
    """Check that the computation_correct ZK gate still accepts good and rejects bad computations."""
    return await run_computation_correct_health_check()
