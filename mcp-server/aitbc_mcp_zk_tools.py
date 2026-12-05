"""Typed MCP tools for the AITBC coordinator ZK proof service."""

from __future__ import annotations

import json
from typing import Annotated, Any

from mcp.types import ToolAnnotations
from pydantic import Field

from aitbc_mcp_rpc_tools import _read_secret_file
from aitbc_mcp_server import (
    NodeRole,
    _host_for_role,
    _json,
    _run_http,
    mcp,
)


# Mirrors RECEIPT_ONLY_CIRCUITS in the coordinator's zk_proofs router (#4166):
# receipt proofs are refused on /zk/verify because a bare `verified: true`
# there binds nothing to stored job state.
_RECEIPT_ONLY_CIRCUITS = frozenset({"receipt_model", "receipt_public"})


def _call_zk(
    role: str | None,
    host: str | None,
    path: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: int = 60,
    body_stdin: bool = False,
) -> dict[str, Any]:
    """Call a coordinator ZK endpoint using the remote miner API key."""
    target = _host_for_role(role, host)
    return _run_http(
        target,
        "coordinator-api",
        path,
        method,
        None,
        body,
        timeout,
        auth="miner",
        auth_env="/etc/aitbc/aitbc-coordinator-api.env",
        body_stdin=body_stdin,
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_zk_health(
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Check the ZK proof service health and list available circuits."""
    return _json(_call_zk(role, host, "v1/zk/health"))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_zk_info(
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Get ZK circuit information and setup parameters."""
    return _json(_call_zk(role, host, "v1/zk/info"))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False))  # #2791: POST endpoint — not auto-approvable read-only
def generate_zk_proof(
    circuit_name: Annotated[
        str,
        Field(description="Circuit to generate a proof for (e.g. 'receipt_model', 'receipt_public')."),
    ],
    inputs: Annotated[
        dict[str, Any],
        Field(description="Public/known circuit inputs."),
    ],
    private_inputs_file: Annotated[
        str | None,
        Field(
            description=(
                "Path on the MCP host to a JSON file holding the private circuit inputs "
                "(proof witness). Must live under AITBC_MCP_SECRETS_DIR. The witness "
                "never appears as a call argument or on the remote command line."
            )
        ),
    ] = None,
    timeout: Annotated[
        int,
        Field(
            description=(
                "Timeout in seconds; the coordinator aborts proving at "
                "COORDINATOR_ZK_PROVE_TIMEOUT_SECONDS (default 120s) and answers 504 — "
                "keep this at or under that limit."
            ),
            ge=30,
            le=120,
        ),
    ] = 120,
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Generate a Groth16 ZK proof for the given circuit and inputs."""
    body = {
        "circuit_name": circuit_name,
        "inputs": inputs,
    }
    if private_inputs_file:
        content, err = _read_secret_file(private_inputs_file)
        if err is not None:
            return _json({"error": err})
        try:
            parsed = json.loads(content or "")
        except json.JSONDecodeError as exc:
            return _json({"error": f"private_inputs_file is not valid JSON: {exc}"})
        if not isinstance(parsed, dict):
            return _json({"error": "private_inputs_file must contain a JSON object"})
        body["private_inputs"] = parsed
    # #4168: the request body can carry the proof witness — send it over stdin
    # so it never lands on the remote command line.
    return _json(
        _call_zk(
            role,
            host,
            "v1/zk/generate",
            method="POST",
            body=body,
            timeout=timeout,
            body_stdin=True,
        )
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False))  # #2791: POST endpoint — not auto-approvable read-only
def verify_zk_proof(
    proof: Annotated[
        dict[str, Any],
        Field(description="Groth16 proof object (pi_a, pi_b, pi_c, protocol, curve)."),
    ],
    public_signals: Annotated[
        list[str],
        Field(description="Public signals used when generating the proof."),
    ],
    circuit_name: Annotated[
        str,
        Field(
            description=(
                "Non-receipt circuit to verify against (the coordinator picks the "
                "verification key from this name). Receipt circuits are refused — "
                "use verify_zk_job_receipt for those."
            )
        ),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Verify a ZK proof against the coordinator's verification key.

    ``verified: true`` means the proof is cryptographically valid for the
    caller-supplied public signals — it is not evidence that a real job was
    computed correctly. Receipt proofs must go through
    ``verify_zk_job_receipt``, which binds the signals to stored job state;
    the coordinator refuses the receipt circuit names on this route.
    """
    if circuit_name in _RECEIPT_ONLY_CIRCUITS:
        return _json(
            {
                "error": (
                    f"circuit '{circuit_name}' is a receipt circuit — the coordinator "
                    "refuses it on /zk/verify. Use verify_zk_job_receipt, which binds "
                    "the proof to server-derived signals from stored job state."
                )
            }
        )
    body: dict[str, Any] = {
        "proof": proof,
        "public_signals": public_signals,
        "circuit_name": circuit_name,
    }
    return _json(_call_zk(role, host, "v1/zk/verify", method="POST", body=body, timeout=120))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False))  # #2791: POST endpoint — not auto-approvable read-only
def verify_zk_job_receipt(
    job_id: Annotated[
        str,
        Field(description="Completed AI job ID whose stored ZK receipt proof should be verified."),
    ],
    role: Annotated[
        NodeRole | None,
        Field(description="Node role to query."),
    ] = None,
    host: Annotated[
        str | None,
        Field(description="Override the host for this call."),
    ] = None,
) -> str:
    """Verify the ZK receipt proof attached to a completed AI job."""
    return _json(
        _call_zk(
            role,
            host,
            "v1/zk/receipt/verify",
            method="POST",
            body={"job_id": job_id},
            timeout=120,
        )
    )
