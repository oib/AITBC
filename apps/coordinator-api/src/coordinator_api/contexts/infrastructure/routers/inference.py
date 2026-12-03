"""
Inference Router - AI model inference API endpoints

Provides:
- Model inference via Ollama
- Batch inference
- Streaming responses
- Model management
"""

from __future__ import annotations

import logging
import json
import time
from collections.abc import AsyncGenerator
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints

from aitbc.network import SharedHttpClient
from aitbc.rate_limiting import rate_limit

router = APIRouter(prefix="/inference", tags=["inference"])

# Expected failure surface for the Ollama-backed endpoints:
# filesystem/JSON, data-shape, runtime and httpx transport/decoding errors
# from SharedHttpClient. BaseExceptions still propagate; the explicit
# httpx.ConnectError / HTTPStatusError arms ahead of this tuple are
# unchanged.
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
)

# Ollama configuration
OLLAMA_BASE_URL = "http://localhost:11434"


# R12-07: prompts were unbounded (~5MB each) and /batch ran them sequentially
# at timeout=300 — ten prompts could pin a request for ~50 minutes.
_MAX_PROMPT_CHARS = 100_000
_BATCH_DEADLINE_SECONDS = 600.0
_BATCH_CALL_TIMEOUT_SECONDS = 300.0


class InferenceRequest(BaseModel):
    """Request for model inference"""

    model: str = Field(default="llama2", description="Model name to use")
    prompt: str = Field(..., min_length=1, max_length=_MAX_PROMPT_CHARS, description="Input prompt")
    system: str | None = Field(default=None, max_length=_MAX_PROMPT_CHARS, description="System message")
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=2048, ge=1, le=8192)
    stream: bool = Field(default=False, description="Stream response")
    context: list[int] | None = Field(default=None, description="Conversation context")


class BatchInferenceRequest(BaseModel):
    """Request for batch inference"""

    model: str = Field(default="llama2")
    prompts: list[Annotated[str, StringConstraints(max_length=_MAX_PROMPT_CHARS)]] = Field(..., min_length=1, max_length=10)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=2048, ge=1, le=8192)


class ModelInfo(BaseModel):
    """Model information"""

    name: str
    size: str
    parameter_size: str
    quantization: str
    format: str


@router.post("/generate", summary="Generate text")
@rate_limit(rate=20, per=60)
async def generate(request: Request, req: InferenceRequest) -> dict[str, Any]:
    """
    Generate text using an AI model via Ollama.

    Supports models like llama2, mistral, codellama, etc.
    """
    payload = {
        "model": req.model,
        "prompt": req.prompt,
        "stream": False,
        "options": {"temperature": req.temperature, "num_predict": req.max_tokens},
    }
    if req.system:
        payload["system"] = req.system
    if req.context:
        payload["context"] = req.context

    try:
        response = await SharedHttpClient.post(f"{OLLAMA_BASE_URL}/api/generate", json=payload, timeout=120.0)
        response.raise_for_status()
        result = response.json()
        return {
            "success": True,
            "response": result.get("response", ""),
            "model": req.model,
            "context": result.get("context"),
            "total_duration": result.get("total_duration"),
            "eval_count": result.get("eval_count"),
        }
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail="Ollama service not available") from None
    except httpx.HTTPStatusError:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=502, detail="Internal server error") from None
    except _OPS_ERRORS as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


@router.post("/generate/stream", summary="Generate text (streaming)")
@rate_limit(rate=20, per=60)
async def generate_stream(request: Request, req: InferenceRequest):
    """
    Generate text with streaming response.

    Returns Server-Sent Events (SSE) stream of tokens.
    """

    async def stream_generator() -> AsyncGenerator[str]:
        try:
            payload = {
                "model": req.model,
                "prompt": req.prompt,
                "stream": True,
                "options": {"temperature": req.temperature, "num_predict": req.max_tokens},
            }

            if req.system:
                payload["system"] = req.system

            async with SharedHttpClient.stream(
                "POST", f"{OLLAMA_BASE_URL}/api/generate", json=payload, timeout=120.0
            ) as response:
                async for line in response.aiter_lines():
                    if line:
                        try:
                            data = json.loads(line)
                            token = data.get("response", "")
                            if token:
                                yield f"data: {json.dumps({'token': token})}\n\n"

                            if data.get("done"):
                                yield f"data: {json.dumps({'done': True, 'context': data.get('context')})}\n\n"
                                break
                        except json.JSONDecodeError:
                            continue

        except _OPS_ERRORS as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"

    return StreamingResponse(stream_generator(), media_type="text/event-stream")


@router.post("/batch", summary="Batch inference")
@rate_limit(rate=20, per=60)
async def batch_generate(request: Request, req: BatchInferenceRequest) -> dict[str, Any]:
    """
    Run inference on multiple prompts in batch.
    """
    results = []
    errors = []
    deadline = time.monotonic() + _BATCH_DEADLINE_SECONDS

    try:
        for i, prompt in enumerate(req.prompts):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                errors.append(
                    {
                        "index": i,
                        "error": f"batch deadline of {_BATCH_DEADLINE_SECONDS}s exceeded; "
                        f"{len(req.prompts) - i} prompt(s) skipped",
                    }
                )
                break
            try:
                payload = {
                    "model": req.model,
                    "prompt": prompt,
                    "stream": False,
                    "options": {"temperature": req.temperature, "num_predict": req.max_tokens},
                }

                response = await SharedHttpClient.post(
                    f"{OLLAMA_BASE_URL}/api/generate",
                    json=payload,
                    timeout=min(_BATCH_CALL_TIMEOUT_SECONDS, remaining),
                )

                if response.status_code == 200:
                    result = response.json()
                    results.append(
                        {
                            "index": i,
                            "prompt": prompt[:100] + "..." if len(prompt) > 100 else prompt,
                            "response": result.get("response", ""),
                            "success": True,
                        }
                    )
                else:
                    errors.append({"index": i, "error": f"HTTP {response.status_code}"})

            except _OPS_ERRORS as e:
                errors.append({"index": i, "error": str(e)})

        return {
            "success": True,
            "model": req.model,
            "total": len(req.prompts),
            "completed": len(results),
            "failed": len(errors),
            "results": results,
            "errors": errors,
        }

    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail="Ollama service not available") from None
    except _OPS_ERRORS as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


@router.get("/models", summary="List available models")
async def list_models(request: Request) -> dict[str, Any]:
    """List all available AI models in Ollama"""
    try:
        response = await SharedHttpClient.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=30.0)
        response.raise_for_status()
        data = response.json()
        models = data.get("models", [])
        return {
            "models": [
                {
                    "name": m.get("name"),
                    "size": m.get("size"),
                    "parameter_size": m.get("details", {}).get("parameter_size"),
                    "quantization": m.get("details", {}).get("quantization_level"),
                    "format": m.get("details", {}).get("format"),
                }
                for m in models
            ],
            "count": len(models),
        }
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail="Ollama service not available") from None
    except _OPS_ERRORS:
        return {"models": [], "count": 0}


@router.post("/models/{model_name}/pull", summary="Pull model")
@rate_limit(rate=10, per=60)
async def pull_model(request: Request, model_name: str) -> dict[str, Any]:
    """Pull a model from Ollama registry"""
    try:
        # /api/pull answers NDJSON progress lines, not one JSON document —
        # response.json() on the concatenated body raises JSONDecodeError
        # ("Extra data") against a live Ollama. Consume the stream like
        # generate_stream does and keep the final status object.
        last: dict[str, Any] = {}
        async with SharedHttpClient.stream(
            "POST", f"{OLLAMA_BASE_URL}/api/pull", json={"name": model_name}, timeout=300.0
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                line = line.strip()
                if not line:
                    continue
                try:
                    last = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if last.get("error"):
                    raise HTTPException(status_code=502, detail="Ollama pull failed") from None
        return {
            "model_name": model_name,
            "status": last.get("status", "pulled"),
            "completed": last.get("status") == "success",
        }
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail="Ollama service not available") from None
    except httpx.HTTPStatusError:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=502, detail="Internal server error") from None
    except _OPS_ERRORS as e:
        logging.getLogger(__name__).exception("Unhandled exception")

        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


@router.get("/health", summary="Health check")
async def inference_health(request: Request) -> dict[str, Any]:
    """Check inference service health"""
    try:
        response = await SharedHttpClient.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=5.0)
        ollama_available = response.status_code == 200
    except _OPS_ERRORS:
        ollama_available = False
    # Ollama is the only backend this router serves; reporting "healthy"
    # while it is down told every probe the inference surface was fine.
    return {
        "status": "healthy" if ollama_available else "degraded",
        "ollama_available": ollama_available,
        "service": "inference",
    }
