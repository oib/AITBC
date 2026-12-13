#!/usr/bin/env python3
"""
Real GPU Miner Client for AITBC - runs on host with actual GPU
Supports both Ollama and vLLM for inference
"""

import logging
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler

import httpx

from aitbc.config.hub import coordinator_service_root

# Configuration
# #1027: credentials and ids come from the environment, not template
# placeholders — a script that ships with "${MINER_API_KEY}" literally
# registers under a placeholder key.
COORDINATOR_URL = os.getenv("COORDINATOR_URL", "http://127.0.0.1:8203")
MINER_ID = os.getenv("MINER_ID", "")
AUTH_TOKEN = os.getenv("MINER_API_KEY", "")
HEARTBEAT_INTERVAL = 15
MAX_RETRIES = 10
RETRY_DELAY = 30
INFERENCE_BACKEND = os.getenv("INFERENCE_BACKEND", "auto")  # auto, ollama, vllm

# Setup logging with explicit configuration.
# This was /home/oib/windsurf/aitbc/logs/, so the makedirs below created a two-level tree
# under a home directory that does not exist here and the miner logged into it. $LOG_PATH is
# what scripts/gpu/README.md and docs/deployment/debian-miner-installation.md already tell
# operators to set; the default now matches the one they document.
LOG_PATH = os.getenv("LOG_PATH", "/var/log/aitbc/host_gpu_miner.log")
os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)


class FlushHandler(logging.StreamHandler):
    def emit(self, record):
        super().emit(record)
        self.flush()


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    # #3911: the FileHandler grew without bound — rotate at 10MB x 5 backups.
    handlers=[
        FlushHandler(sys.stdout),
        RotatingFileHandler(LOG_PATH, maxBytes=10 * 1024 * 1024, backupCount=5),
    ],
)
logger = logging.getLogger(__name__)

# Force stdout to be unbuffered
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)


def _cuda_version():
    """CUDA version from the nvidia-smi header line (#1027)."""
    try:
        result = subprocess.run(["nvidia-smi"], capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            for part in result.stdout.replace("|", " ").split():
                if part.replace(".", "").isdigit() and "." in part:
                    return part
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def build_gpu_capabilities(gpu_info):
    """Registration capabilities probed from the real GPU (#1027)."""
    return {
        "gpu": {
            "model": gpu_info["name"],
            "memory_gb": gpu_info["memory_total"] // 1024,
            "cuda_version": _cuda_version(),
            "platform": "CUDA",
            "supported_tasks": ["inference", "training", "stable-diffusion", "llama", "hermes"],
            "max_concurrent_jobs": 1,
        }
    }


def get_gpu_info():
    """Get real GPU information"""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,utilization.gpu", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            info = result.stdout.strip().split(", ")
            return {"name": info[0], "memory_total": int(info[1]), "memory_used": int(info[2]), "utilization": int(info[3])}
    except (subprocess.SubprocessError, OSError, ValueError, TypeError, IndexError) as e:
        logger.error("Failed to get GPU info: %s", e)
    return None


def check_ollama():
    """Check if Ollama is running and has models"""
    try:
        response = httpx.get("http://localhost:11434/api/tags", timeout=5)
        if response.status_code == 200:
            models = response.json().get("models", [])
            model_names = [m["name"] for m in models]
            logger.info("Ollama running with models: %s", model_names)
            return True, model_names
        else:
            logger.error("Ollama not responding")
            return False, []
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.error("Ollama check failed: %s", e)
        return False, []


def check_vllm():
    """Check if vLLM is available and can load models"""
    try:
        from vllm import LLM  # noqa: F401

        # Test basic vLLM functionality
        logger.info("vLLM is available")
        return True, ["vllm"]
    except ImportError:
        logger.warning("vLLM not installed")
        return False, []
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
        logger.error("vLLM check failed: %s", e)
        return False, []


def detect_inference_backend():
    """Detect available inference backend"""
    if INFERENCE_BACKEND == "ollama":
        available, models = check_ollama()
        return "ollama", models if available else []
    elif INFERENCE_BACKEND == "vllm":
        available, models = check_vllm()
        return "vllm", models if available else []
    else:  # auto
        # Try vLLM first (more optimized)
        vllm_available, vllm_models = check_vllm()
        if vllm_available:
            return "vllm", vllm_models

        # Fall back to Ollama
        ollama_available, ollama_models = check_ollama()
        if ollama_available:
            return "ollama", ollama_models

        logger.error("No inference backend available")
        return None, []


def _is_placeholder(value):
    """A value that was never substituted or was left empty (#1027)."""
    return not value or "${" in value or value.startswith("<")


def credentials_ok():
    """Refuse to run under template placeholders or missing env (#1027)."""
    if _is_placeholder(AUTH_TOKEN):
        logger.error("MINER_API_KEY is unset or a placeholder — refusing to start")
        return False
    if _is_placeholder(MINER_ID):
        logger.error("MINER_ID is unset or a placeholder — refusing to start")
        return False
    return True


def wait_for_coordinator():
    """Wait for coordinator to be available"""
    for i in range(MAX_RETRIES):
        try:
            probe_base = coordinator_service_root(COORDINATOR_URL)
            response = httpx.get(f"{probe_base}/health", timeout=5)
            if response.status_code == 200:
                logger.info("Coordinator is available!")
                return True
        except httpx.RequestError:
            pass

        logger.info("Waiting for coordinator... (%s/%s)", i + 1, MAX_RETRIES)
        time.sleep(RETRY_DELAY)

    logger.error("Coordinator not available after max retries")
    return False


def register_miner(capabilities):
    """Register the miner with the coordinator"""
    register_data = {"capabilities": capabilities, "concurrency": 1, "region": "localhost"}

    headers = {"X-Api-Key": AUTH_TOKEN, "Content-Type": "application/json"}

    try:
        response = httpx.post(
            f"{COORDINATOR_URL}/v1/miners/register?miner_id={MINER_ID}", json=register_data, headers=headers, timeout=10
        )

        if response.status_code == 200:
            data = response.json()
            logger.info("Successfully registered miner: %s", data)
            return data.get("session_token", "demo-token")
        else:
            logger.error("Registration failed: %s - %s", response.status_code, response.text)
            return None

    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError) as e:
        logger.error("Registration error: %s", e)
        return None


def send_heartbeat():
    """Send heartbeat to coordinator with real GPU stats"""
    gpu_info = get_gpu_info()

    if gpu_info:
        heartbeat_data = {
            "status": "active",
            "current_jobs": 0,
            "last_seen": datetime.now(UTC).isoformat(),
            "gpu_utilization": gpu_info["utilization"],
            "memory_used": gpu_info["memory_used"],
            "memory_total": gpu_info["memory_total"],
        }
    else:
        heartbeat_data = {
            "status": "active",
            "current_jobs": 0,
            "last_seen": datetime.now(UTC).isoformat(),
            "gpu_utilization": 0,
            "memory_used": 0,
        }

    headers = {"X-Api-Key": AUTH_TOKEN, "Content-Type": "application/json"}

    try:
        response = httpx.post(
            f"{COORDINATOR_URL}/v1/miners/heartbeat?miner_id={MINER_ID}", json=heartbeat_data, headers=headers, timeout=5
        )

        if response.status_code == 200:
            logger.info("Heartbeat sent (GPU: %s%%)", gpu_info["utilization"] if gpu_info else "N/A")
        else:
            logger.error("Heartbeat failed: %s - %s", response.status_code, response.text)

    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError) as e:
        logger.error("Heartbeat error: %s", e)


def execute_job_with_ollama(job_id, prompt, model):
    """Execute job using Ollama"""
    logger.info("Running inference with Ollama model: %s", model)
    start_time = time.time()

    ollama_response = httpx.post(
        "http://localhost:11434/api/generate", json={"model": model, "prompt": prompt, "stream": False}, timeout=60
    )

    if ollama_response.status_code == 200:
        result = ollama_response.json()
        output = result.get("response", "")
        execution_time = time.time() - start_time
        return {
            "output": output,
            "model": model,
            "tokens_processed": result.get("eval_count", 0),
            "execution_time": execution_time,
        }
    else:
        raise Exception(f"Ollama error: {ollama_response.status_code}")


def execute_job_with_vllm(job_id, prompt, model):
    """Execute job using vLLM"""
    logger.info("Running inference with vLLM model: %s", model)
    start_time = time.time()

    try:
        from vllm import LLM

        # Initialize vLLM with the model
        # Note: vLLM uses HuggingFace model names
        llm = LLM(model=model, trust_remote_code=True)

        # Generate response
        outputs = llm.generate([prompt])

        output = outputs[0].outputs[0].text
        execution_time = time.time() - start_time

        return {
            "output": output,
            "model": model,
            "tokens_processed": len(outputs[0].outputs[0].token_ids),
            "execution_time": execution_time,
        }
    # vLLM inference surface is untyped; any failure is re-raised as a vLLM error
    except Exception as e:  # noqa: BLE001
        raise Exception(f"vLLM error: {e}") from e


def execute_job(job, available_models, backend):
    """Execute a job using real GPU resources"""
    job_id = job.get("job_id")
    payload = job.get("payload", {})

    logger.info("Executing job %s with backend: %s", job_id, backend)

    try:
        if payload.get("type") == "inference":
            # Get the prompt and model
            prompt = payload.get("prompt", "")
            model = payload.get("model", "llama3.2:latest")

            # Convert Ollama model name to vLLM format if needed
            if backend == "vllm":
                # vLLM uses HuggingFace model names
                # Map common Ollama models to vLLM equivalents
                model_mapping = {
                    "llama2:7b": "meta-llama/Llama-2-7b-hf",
                    "llama3.2:latest": "meta-llama/Llama-3.2-3B-Instruct",
                    "llama3.2:3b": "meta-llama/Llama-3.2-3B-Instruct",
                    "qwen3:8b": "Qwen/Qwen2.5-7B-Instruct",
                }
                model = model_mapping.get(model, model)

            # Execute with appropriate backend
            if backend == "ollama":
                result = execute_job_with_ollama(job_id, prompt, model)
            elif backend == "vllm":
                result = execute_job_with_vllm(job_id, prompt, model)
            else:
                raise Exception(f"Unknown backend: {backend}")

            # Get GPU stats after execution
            gpu_after = get_gpu_info()

            # Submit result back to coordinator
            submit_result(
                job_id,
                {
                    "result": {
                        "status": "completed",
                        "output": result["output"],
                        "model": result["model"],
                        "tokens_processed": result["tokens_processed"],
                        "execution_time": result["execution_time"],
                        "gpu_used": True,
                        "backend": backend,
                    },
                    "metrics": {
                        "gpu_utilization": gpu_after["utilization"] if gpu_after else 0,
                        "memory_used": gpu_after["memory_used"] if gpu_after else 0,
                        "memory_peak": max(gpu_after["memory_used"] if gpu_after else 0, 2048),
                    },
                },
            )

            logger.info("Job %s completed in %.2fs", job_id, result["execution_time"])
            return True
        else:
            # Unsupported job type
            logger.error("Unsupported job type: %s", payload.get("type"))
            submit_result(job_id, {"result": {"status": "failed", "error": f"Unsupported job type: {payload.get('type')}"}})
            return False
    # inference helpers signal failure with plain Exception; every job failure must be reported via submit_result

    except Exception as e:  # noqa: BLE001
        logger.error("Job execution error: %s", e)
        submit_result(job_id, {"result": {"status": "failed", "error": str(e)}})
        return False


def submit_result(job_id, result, retries=3, delay=10):
    """Submit job result to coordinator, retrying transient failures.

    #1027: a submit that kept failing used to vanish silently — now it
    retries and ends with an explicit "result lost" report.
    """
    headers = {"X-Api-Key": AUTH_TOKEN, "Content-Type": "application/json"}

    for attempt in range(retries):
        try:
            response = httpx.post(f"{COORDINATOR_URL}/v1/miners/{job_id}/result", json=result, headers=headers, timeout=10)
            if response.status_code == 200:
                logger.info("Result submitted for job %s", job_id)
                return True
            logger.error(
                "Result submission failed (attempt %s/%s): %s - %s",
                attempt + 1,
                retries,
                response.status_code,
                response.text,
            )
        except httpx.RequestError as e:
            logger.error("Result submission error (attempt %s/%s): %s", attempt + 1, retries, e)
        if attempt + 1 < retries:
            time.sleep(delay)

    logger.error("RESULT LOST for job %s after %s attempts — coordinator never accepted it", job_id, retries)
    return False


def poll_for_jobs():
    """Poll for available jobs"""
    poll_data = {"max_wait_seconds": 5}

    headers = {"X-Api-Key": AUTH_TOKEN, "Content-Type": "application/json"}

    try:
        response = httpx.post(f"{COORDINATOR_URL}/v1/miners/poll", json=poll_data, headers=headers, timeout=10)

        if response.status_code == 200:
            job = response.json()
            logger.info("Received job: %s", job)
            return job
        elif response.status_code == 204:
            return None
        else:
            logger.error("Poll failed: %s - %s", response.status_code, response.text)
            return None

    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError) as e:
        logger.error("Error polling for jobs: %s", e)
        return None


def _startup() -> tuple[list[str], str]:
    """Credential/GPU/backend/coordinator/registration gate. Returns (models, backend)."""
    # #1027: refuse placeholder credentials before anything else
    if not credentials_ok():
        sys.exit(1)

    # Check GPU availability
    gpu_info = get_gpu_info()
    if not gpu_info:
        logger.error("GPU not available, exiting")
        sys.exit(1)

    logger.info("GPU detected: %s (%sMB)", gpu_info["name"], gpu_info["memory_total"])
    capabilities = build_gpu_capabilities(gpu_info)

    # Detect inference backend
    backend, models = detect_inference_backend()
    if not backend:
        logger.error("No inference backend available - please install Ollama or vLLM")
        sys.exit(1)

    logger.info("Using inference backend: %s", backend)
    logger.info("Available models: %s", ", ".join(models))

    # Wait for coordinator
    if not wait_for_coordinator():
        sys.exit(1)

    # Register with coordinator
    session_token = register_miner(capabilities)
    if not session_token:
        logger.error("Failed to register, exiting")
        sys.exit(1)

    logger.info("Miner registered successfully, starting main loop...")
    return models, backend


def _run_loop(models: list[str], backend: str) -> None:
    """Heartbeat + poll + execute loop until interrupted."""
    last_heartbeat = 0
    last_poll = 0

    try:
        while True:
            current_time = time.time()

            # Send heartbeat
            if current_time - last_heartbeat >= HEARTBEAT_INTERVAL:
                send_heartbeat()
                last_heartbeat = current_time

            # Poll for jobs
            if current_time - last_poll >= 3:
                job = poll_for_jobs()
                if job:
                    # Execute the job with real GPU
                    execute_job(job, models, backend)
                last_poll = current_time

            time.sleep(1)

    except KeyboardInterrupt:
        logger.info("Shutting down miner...")
    # top-level miner loop boundary: log and exit non-zero on any fatal error
    except Exception as e:  # noqa: BLE001
        logger.error("Error in main loop: %s", e)
        sys.exit(1)


def main():
    """Main miner loop"""
    logger.info("Starting Real GPU Miner Client on Host...")
    models, backend = _startup()
    _run_loop(models, backend)


if __name__ == "__main__":
    main()
