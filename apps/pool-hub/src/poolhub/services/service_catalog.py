"""Pool-hub-local service catalogue.

The validation surface and the services UI used to read service definitions
from ``{coordinator_billing_url}/v1/registry`` — a coordinator-api route that
does not exist (#3228).  Pool-hub now owns the catalogue for the service
types it actually configures, so validation and the UI answer from local
definitions instead of an HTTP dependency that can only fail.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

_SERVICE_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "whisper",
        "name": "Whisper Speech-to-Text",
        "description": "Transcribe and translate audio with OpenAI Whisper models.",
        "icon": "🎙️",
        "category": "ai_ml",
        "requirements": [
            {"component": "vram", "min_value": 2, "recommended": 4, "unit": "GB"},
            {"component": "cpu", "min_value": 4, "recommended": 8, "unit": "cores"},
            {"component": "ram", "min_value": 8, "recommended": 16, "unit": "GB"},
        ],
        "input_parameters": [
            {
                "name": "models",
                "type": "array",
                "required": False,
                "default": ["base"],
                "options": ["tiny", "base", "small", "medium", "large"],
            },
            {
                "name": "default_model",
                "type": "string",
                "required": False,
                "default": "base",
                "options": ["tiny", "base", "small", "medium", "large"],
            },
            {
                "name": "max_file_size_mb",
                "type": "integer",
                "required": False,
                "default": 500,
                "min_value": 1,
                "max_value": 5000,
            },
            {
                "name": "supported_formats",
                "type": "array",
                "required": False,
                "default": ["mp3", "wav", "m4a", "flac"],
                "options": ["mp3", "wav", "m4a", "flac"],
            },
        ],
        "pricing": {"per_minute": "0.001", "min_charge": "0.01"},
        "capabilities": ["transcribe", "translate"],
        "template": {
            "config": {
                "models": ["tiny", "base", "small", "medium", "large"],
                "default_model": "base",
                "max_file_size_mb": 500,
                "supported_formats": ["mp3", "wav", "m4a", "flac"],
            },
            "pricing": {"per_minute": "0.001", "min_charge": "0.01"},
            "capabilities": ["transcribe", "translate"],
            "max_concurrent": 2,
        },
    },
    {
        "id": "stable_diffusion",
        "name": "Stable Diffusion Image Generation",
        "description": "Generate images from text prompts with Stable Diffusion models.",
        "icon": "🎨",
        "category": "ai_ml",
        "requirements": [
            {"component": "gpu", "min_value": 1, "unit": ""},
            {"component": "vram", "min_value": 8, "recommended": 16, "unit": "GB"},
            {"component": "cpu", "min_value": 8, "recommended": 16, "unit": "cores"},
            {"component": "ram", "min_value": 16, "recommended": 32, "unit": "GB"},
        ],
        "input_parameters": [
            {
                "name": "models",
                "type": "array",
                "required": False,
                "default": ["stable-diffusion-1.5"],
                "options": ["stable-diffusion-1.5", "stable-diffusion-2.1", "sdxl"],
            },
            {
                "name": "default_model",
                "type": "string",
                "required": False,
                "default": "stable-diffusion-1.5",
                "options": ["stable-diffusion-1.5", "stable-diffusion-2.1", "sdxl"],
            },
            {
                "name": "max_resolution",
                "type": "string",
                "required": False,
                "default": "1024x1024",
                "options": ["512x512", "768x768", "1024x1024", "4K"],
            },
            {
                "name": "max_images_per_request",
                "type": "integer",
                "required": False,
                "default": 4,
                "min_value": 1,
                "max_value": 10,
            },
        ],
        "pricing": {"per_image": "0.01", "per_step": "0.001"},
        "capabilities": ["txt2img", "img2img"],
        "template": {
            "config": {
                "models": ["stable-diffusion-1.5", "stable-diffusion-2.1", "sdxl"],
                "default_model": "stable-diffusion-1.5",
                "max_resolution": "1024x1024",
                "max_images_per_request": 4,
            },
            "pricing": {"per_image": "0.01", "per_step": "0.001"},
            "capabilities": ["txt2img", "img2img"],
            "max_concurrent": 1,
        },
    },
    {
        "id": "llm_inference",
        "name": "LLM Inference",
        "description": "Run large language model inference for generation and streaming workloads.",
        "icon": "🤖",
        "category": "ai_ml",
        "requirements": [
            {"component": "gpu", "min_value": 1, "unit": ""},
            {"component": "vram", "min_value": 8, "recommended": 16, "unit": "GB"},
            {"component": "cpu", "min_value": 8, "recommended": 16, "unit": "cores"},
            {"component": "ram", "min_value": 16, "recommended": 32, "unit": "GB"},
        ],
        "input_parameters": [
            {
                "name": "models",
                "type": "array",
                "required": False,
                "default": ["llama-7b"],
                "options": ["llama-7b", "llama-13b", "mistral-7b", "mixtral-8x7b"],
            },
            {
                "name": "default_model",
                "type": "string",
                "required": False,
                "default": "llama-7b",
                "options": ["llama-7b", "llama-13b", "mistral-7b", "mixtral-8x7b"],
            },
            {
                "name": "max_tokens",
                "type": "integer",
                "required": False,
                "default": 4096,
                "min_value": 1,
                "max_value": 32768,
            },
            {
                "name": "context_length",
                "type": "integer",
                "required": False,
                "default": 4096,
                "min_value": 1,
                "max_value": 32768,
            },
        ],
        "pricing": {"per_1k_tokens": "0.001", "min_charge": "0.01"},
        "capabilities": ["generate", "stream"],
        "template": {
            "config": {
                "models": ["llama-7b", "llama-13b", "mistral-7b", "mixtral-8x7b"],
                "default_model": "llama-7b",
                "max_tokens": 4096,
                "context_length": 4096,
            },
            "pricing": {"per_1k_tokens": "0.001", "min_charge": "0.01"},
            "capabilities": ["generate", "stream"],
            "max_concurrent": 2,
        },
    },
    {
        "id": "ffmpeg",
        "name": "FFmpeg Media Processing",
        "description": "Transcode, resize, and compress video and audio workloads.",
        "icon": "🎬",
        "category": "media_processing",
        "requirements": [
            {"component": "cpu", "min_value": 4, "recommended": 8, "unit": "cores"},
            {"component": "ram", "min_value": 8, "recommended": 16, "unit": "GB"},
        ],
        "input_parameters": [
            {
                "name": "supported_codecs",
                "type": "array",
                "required": False,
                "default": ["h264", "h265", "vp9"],
                "options": ["h264", "h265", "vp9"],
            },
            {
                "name": "max_resolution",
                "type": "string",
                "required": False,
                "default": "1080p",
                "options": ["1080p", "4K"],
            },
            {
                "name": "max_file_size_gb",
                "type": "integer",
                "required": False,
                "default": 10,
                "min_value": 1,
                "max_value": 100,
            },
            {"name": "gpu_acceleration", "type": "boolean", "required": False, "default": True},
        ],
        "pricing": {"per_minute": "0.005", "per_gb": "0.01"},
        "capabilities": ["transcode", "resize", "compress"],
        "template": {
            "config": {
                "supported_codecs": ["h264", "h265", "vp9"],
                "max_resolution": "4K",
                "max_file_size_gb": 10,
                "gpu_acceleration": True,
            },
            "pricing": {"per_minute": "0.005", "per_gb": "0.01"},
            "capabilities": ["transcode", "resize", "compress"],
            "max_concurrent": 1,
        },
    },
    {
        "id": "blender",
        "name": "Blender Rendering",
        "description": "Render stills and animations with Blender render engines.",
        "icon": "🧊",
        "category": "scientific_computing",
        "requirements": [
            {"component": "gpu", "min_value": 1, "unit": ""},
            {"component": "vram", "min_value": 4, "recommended": 8, "unit": "GB"},
            {"component": "cpu", "min_value": 8, "recommended": 16, "unit": "cores"},
            {"component": "ram", "min_value": 16, "recommended": 32, "unit": "GB"},
        ],
        "input_parameters": [
            {
                "name": "engines",
                "type": "array",
                "required": False,
                "default": ["cycles", "eevee"],
                "options": ["cycles", "eevee"],
            },
            {
                "name": "default_engine",
                "type": "string",
                "required": False,
                "default": "cycles",
                "options": ["cycles", "eevee"],
            },
            {
                "name": "max_samples",
                "type": "integer",
                "required": False,
                "default": 4096,
                "min_value": 1,
                "max_value": 100000,
            },
            {
                "name": "max_resolution",
                "type": "string",
                "required": False,
                "default": "1080p",
                "options": ["1080p", "4K"],
            },
        ],
        "pricing": {"per_frame": "0.01", "per_hour": "0.5"},
        "capabilities": ["render", "animation"],
        "template": {
            "config": {
                "engines": ["cycles", "eevee"],
                "default_engine": "cycles",
                "max_samples": 4096,
                "max_resolution": "4K",
            },
            "pricing": {"per_frame": "0.01", "per_hour": "0.5"},
            "capabilities": ["render", "animation"],
            "max_concurrent": 1,
        },
    },
)


def list_services() -> list[dict[str, Any]]:
    """Return a deep copy of the service catalogue."""
    return deepcopy(list(_SERVICE_CATALOG))


def get_service(service_id: str) -> dict[str, Any] | None:
    """Return one service definition, or ``None`` when unknown."""
    for service in _SERVICE_CATALOG:
        if service.get("id") == service_id:
            return deepcopy(service)
    return None
