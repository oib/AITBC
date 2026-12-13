"""
AITBC Hermes Agent software offer service.

Exposes a FastAPI HTTP wrapper around the `hermes` CLI one-shot mode.
The shop node provides the Hermes binary, configuration, and API keys.
Buyers pay per minute of wall-clock execution time.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import signal
import shutil
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager
from typing import Annotated, Any

import uvicorn  # noqa: E402
from fastapi import Depends, FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from aitbc.aitbc_logging import configure_logging, get_logger  # noqa: E402
from aitbc.health_checks import create_simple_health_response  # noqa: E402
from aitbc.middleware import register_request_validation_error_handler  # noqa: E402
from aitbc.shop_gate import (  # noqa: E402
    MARKET_VERIFY_URL,
    billing_signing_ready,
    report_request_billing,
    require_job_access,
    service_types_allowlist,
)
from aitbc.utils.env import subprocess_env  # noqa: E402

configure_logging(level="INFO", service_name="hermes-agent", to_file=True)
logger = get_logger(__name__)

_HERMES_PATH: str | None = None
_HERMES_PYTHON: str | None = None
_HERMES_VERSION: str | None = None

# Shop-controlled defaults and allowlists.  These are read from the systemd
# EnvironmentFile /etc/aitbc/hermes.env or the node.env file, never from the
# buyer's request.
_HERMES_DEFAULT_MODEL = os.getenv("HERMES_DEFAULT_MODEL", "")
_HERMES_DEFAULT_PROVIDER = os.getenv("HERMES_DEFAULT_PROVIDER", "")
_HERMES_DEFAULT_REASONING = os.getenv("HERMES_DEFAULT_REASONING", "medium")
_HERMES_DEFAULT_TOOLSETS = os.getenv("HERMES_DEFAULT_TOOLSETS", "")
_HERMES_ALLOWED_MODELS = [m.strip() for m in os.getenv("HERMES_ALLOWED_MODELS", "").split(",") if m.strip()]
_HERMES_ALLOWED_PROVIDERS = [p.strip() for p in os.getenv("HERMES_ALLOWED_PROVIDERS", "").split(",") if p.strip()]
_HERMES_ALLOWED_TOOLSETS = [t.strip() for t in os.getenv("HERMES_ALLOWED_TOOLSETS", "").split(",") if t.strip()]
_HERMES_MAX_TIME_DEFAULT = int(os.getenv("HERMES_MAX_TIME_DEFAULT", "300"))
_HERMES_MAX_TIME_LIMIT = int(os.getenv("HERMES_MAX_TIME_LIMIT", "3600"))
# #4610: startup discovery probes are subprocess calls with second-scale
# timeouts — under cold-boot IO contention they can all fail at once and the
# service then reports ready:false until restarted. The retry loop re-runs
# discovery until the binary AND its python are found.
_DISCOVERY_RETRY_SECONDS = float(os.getenv("HERMES_DISCOVERY_RETRY_SECONDS", "30"))
# HERMES-RUN-SERVICE-HARDENING-1 (#808): /run answers with no credential today; when
# HERMES_RUN_API_KEY is set every /run request must carry it in X-API-Key, the toolset
# fallthrough below stops leaking the full profile, and a semaphore caps parallel runs.
_HERMES_RUN_API_KEY = os.getenv("HERMES_RUN_API_KEY", "")
_HERMES_RUN_MAX_CONCURRENT = int(os.getenv("HERMES_RUN_MAX_CONCURRENT", "4"))
# AUDIT-HE-OVER-CAP-RUNS-QUEUE-UNBOUNDED-1 (#3776): an unbounded acquire let
# unlimited requests pile up as semaphore waiters — each holding a parsed
# request — long after every paid slot was taken. Waiters now get a bounded
# queue and a 503 + Retry-After instead.
_HERMES_RUN_QUEUE_TIMEOUT = float(os.getenv("HERMES_RUN_QUEUE_TIMEOUT", "30"))
_run_semaphore = asyncio.Semaphore(_HERMES_RUN_MAX_CONCURRENT)
# AUDIT-HE-SAME-TOKEN-SECOND-RUN-SETTLES-FIRST-1 (#3774): the semaphore caps
# total parallelism but nothing stopped one paid job from running several
# prompts at once — whichever finished first posted the final billing
# report and settled the escrow at that run's minutes while the longer
# runs still delivered their output unbilled. One run per job_id at a
# time, as ollama_gate does: a second /run for a job with a run in flight
# (including one still queued on the semaphore) gets an immediate 429.
_inflight_jobs: set[str] = set()
_CONSERVATIVE_TOOLSETS = "web,memory,todo"
# Post-kill drain bound (#1473): after the process group is SIGKILLed, a
# descendant that escaped the group (setsid / double-fork) can keep the
# stdout/stderr pipes open and stretch communicate() — and the enforced
# max_time bound — arbitrarily. The 504 path discards the output anyway, so
# the drain only needs to last long enough to collect whatever the kill
# flushed.
_POST_KILL_DRAIN_SECONDS = float(os.getenv("HERMES_KILL_DRAIN_SECONDS", "10"))
# HERMES-OUT-1 (#1666) / HERMES-RESIDUAL-1 (#1683): stdout/stderr are drained
# continuously (so the child never blocks on a full pipe) but only the first
# _HERMES_MAX_OUTPUT_BYTES of each stream are retained; the rest is counted
# and flagged as truncated. Without a cap, communicate() buffers the child's
# entire output in RAM and _HERMES_RUN_MAX_CONCURRENT parallel runs turn a
# runaway hermes into a memory-exhaustion path.
_HERMES_MAX_OUTPUT_BYTES = int(os.getenv("HERMES_MAX_OUTPUT_BYTES", str(4 * 1024 * 1024)))
# usage-file passthrough guard (#1666): hermes writes this file, but cap what
# we are willing to slurp into memory before json.load.
_USAGE_FILE_MAX_BYTES = 256 * 1024

# AUDIT-EDGE-HERMES-ENV-INHERIT (#2903): the hermes child IS the workload —
# it legitimately needs the shop's provider keys — but it must not inherit
# the rest of the service environment (PROPOSER_KEY, VALIDATOR_KEYS,
# JWT_SECRET, market credentials), which a prompt-driven agent could print
# to stdout and return to the paying caller. The child env is built
# explicitly: the subprocess_env() base plus provider-key names, proxy
# vars, HERMES_HOME, and any names the operator adds via
# HERMES_CHILD_ENV_ALLOWLIST. Everything else in os.environ stays out.
_HERMES_CHILD_ENV_NAMES = (
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "DEEPSEEK_API_KEY",
    "MISTRAL_API_KEY",
    "XAI_API_KEY",
    "GROQ_API_KEY",
    "TOGETHER_API_KEY",
    "COHERE_API_KEY",
    "PERPLEXITY_API_KEY",
    "HUGGINGFACE_API_KEY",
    "HF_TOKEN",
    "HERMES_HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
)


def _hermes_child_env() -> dict[str, str]:
    """Minimal environment for the hermes workload child.

    ``subprocess_env()`` covers PATH/HOME/TMPDIR/locale; provider keys and
    proxy vars are added by explicit name; ``HERMES_CHILD_ENV_ALLOWLIST``
    (comma-separated) is the operator escape hatch for provider-specific
    variables. Service secrets are never copied.
    """
    env = subprocess_env()
    for key in _HERMES_CHILD_ENV_NAMES:
        if key in os.environ:
            env[key] = os.environ[key]
    extra = os.getenv("HERMES_CHILD_ENV_ALLOWLIST", "")
    for key in (k.strip() for k in extra.split(",") if k.strip()):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


async def _require_run_credential(request: Request) -> None:
    """Reject /run without the shared secret when one is configured (constant-time compare)."""
    if not _HERMES_RUN_API_KEY:
        return
    token = request.headers.get("x-api-key", "")
    if not hmac.compare_digest(token, _HERMES_RUN_API_KEY):
        raise HTTPException(status_code=401, detail="invalid or missing run credential")


_HERMES_HOME = os.getenv("HERMES_HOME", "/var/lib/aitbc/hermes")

# AUDIT-HE-SHARED-HOME-MEMORY-CROSSES-BUYERS-1 (#3773): every paid run used to
# share the service HERMES_HOME, so hermes loaded MEMORY.md/USER.md into each
# run's system prompt — what one buyer made the agent remember reached every
# later buyer, and every transcript accumulated in one state.db. Each run now
# gets a throwaway HERMES_HOME inside its tempdir containing ONLY the
# shop-controlled configuration a run needs to call the provider; memories/,
# sessions/, state.db and every other per-tenant state path stay absent and
# are discarded with the tempdir.
#   _RUN_HOME_COPIES — small credential/config files copied per run (copy2
#     keeps their restrictive modes; the tempdir itself is 0700).
#   _RUN_HOME_LINKS — large read-only shop content symlinked in place; hermes
#     treats skills/ as static SKILL.md definitions, never writes them.
_RUN_HOME_COPIES = ("config.yaml", "auth.json", ".env", "SOUL.md")
_RUN_HOME_LINKS = ("skills",)


def _prepare_run_home(run_home: str) -> None:
    """Populate ``run_home`` with the shop config a hermes run needs.

    Anything not in the allowlists above — memories/, sessions/, state.db,
    caches, logs, history — is simply absent, so nothing one buyer's run
    wrote can be read by the next.
    """
    os.mkdir(run_home, 0o700)
    for name in _RUN_HOME_COPIES:
        src = os.path.join(_HERMES_HOME, name)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(run_home, name))
    for name in _RUN_HOME_LINKS:
        src = os.path.join(_HERMES_HOME, name)
        if os.path.isdir(src):
            os.symlink(src, os.path.join(run_home, name))


_REASONING_LEVELS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}

# AUDIT-EDGE-HERMES-PROMPT-ARGV (#3779): the buyer's prompt must never appear
# in the child's argv — /proc/<pid>/cmdline is world-readable for the whole
# run. The prompt travels via a 0600 file in the run tmpdir and
# hermes_prompt_file.py (run under the hermes venv interpreter) injects it
# into the child's own sys.argv. File transport also lifts the MAX_ARG_STRLEN
# byte cap that #2807 had to enforce for argv.
_LAUNCHER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hermes_prompt_file.py")


def _find_hermes() -> str | None:
    """Return the absolute path to the hermes binary."""
    path = shutil.which(os.getenv("HERMES_BIN", "hermes"))
    if path and os.access(path, os.X_OK):
        return path
    # Common installation locations for Nous Hermes Agent
    for candidate in ("/usr/local/bin/hermes", "/opt/aitbc/venv/bin/hermes", os.path.expanduser("~/.local/bin/hermes")):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


async def _discover_version() -> str | None:
    """Try to discover the hermes version once at startup."""
    if not _HERMES_PATH:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            _HERMES_PATH,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=subprocess_env(),
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=10)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        stdout = out_b.decode(errors="replace")
        stderr = err_b.decode(errors="replace")
        # The first line contains the version, e.g. "Hermes Agent v0.20.4 ..."
        first = stdout.strip().splitlines()[0] if stdout.strip() else ""
        if first:
            return first
        if stderr.strip():
            return stderr.strip().splitlines()[0]
    except (OSError, subprocess.SubprocessError, TimeoutError, ValueError, TypeError) as e:
        logger.warning("Could not determine hermes version: %s", e)
    return None


def _hermes_python_candidates() -> list[str]:
    """Interpreter candidates that can import ``hermes_cli`` (#3779).

    Order: explicit ``HERMES_PYTHON`` override, the sibling python of the
    resolved hermes binary (venv console-script layout), then the stock
    Nous install path. Each candidate is probe-verified before use — a
    system python that happens to sit next to a wrapper script does not
    have ``hermes_cli`` importable and is skipped.
    """
    candidates: list[str] = []
    explicit = os.getenv("HERMES_PYTHON", "").strip()
    if explicit:
        candidates.append(explicit)
    if _HERMES_PATH:
        parent = os.path.dirname(_HERMES_PATH)
        candidates.extend(os.path.join(parent, name) for name in ("python3", "python"))
    candidates.extend(
        (
            "/usr/local/lib/hermes-agent/venv/bin/python3",
            "/usr/local/lib/hermes-agent/venv/bin/python",
        )
    )
    seen: set[str] = set()
    return [c for c in candidates if not (c in seen or seen.add(c))]


async def _probe_hermes_python(candidate: str) -> bool:
    """True when ``candidate`` can import the hermes CLI entry point."""
    try:
        proc = await asyncio.create_subprocess_exec(
            candidate,
            "-c",
            "from hermes_cli.main import main",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=subprocess_env(),
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=15)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return False
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


async def _discover_python() -> str | None:
    """First probe-verified interpreter that can run the prompt-file launcher."""
    for candidate in _hermes_python_candidates():
        if not (os.path.isfile(candidate) and os.access(candidate, os.X_OK)):
            continue
        if await _probe_hermes_python(candidate):
            return candidate
    return None


async def _rediscover_hermes() -> None:
    """Retry startup discovery while any piece is missing (#4610).

    Runs as a lifespan task: returns as soon as ``_HERMES_PATH`` and
    ``_HERMES_PYTHON`` are both set, otherwise sleeps and re-probes. This is
    what lets a cold-boot probe timeout self-heal instead of pinning
    ``ready:false`` until the next restart.
    """
    global _HERMES_PATH, _HERMES_PYTHON, _HERMES_VERSION
    while _HERMES_PATH is None or _HERMES_PYTHON is None:
        await asyncio.sleep(_DISCOVERY_RETRY_SECONDS)
        if _HERMES_PATH is None:
            _HERMES_PATH = _find_hermes()
        if _HERMES_PATH is None:
            continue
        if _HERMES_VERSION is None:
            _HERMES_VERSION = await _discover_version()
        if _HERMES_PYTHON is None:
            _HERMES_PYTHON = await _discover_python()
        if _HERMES_PATH and _HERMES_PYTHON:
            logger.info("Hermes agent service ready: %s", _HERMES_VERSION or _HERMES_PATH)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan: locate hermes and pre-discover version if possible."""
    global _HERMES_PATH, _HERMES_PYTHON, _HERMES_VERSION
    _HERMES_PATH = _find_hermes()
    if _HERMES_PATH:
        _HERMES_VERSION = await _discover_version()
        _HERMES_PYTHON = await _discover_python()
        logger.info("Hermes agent service ready: %s", _HERMES_VERSION or _HERMES_PATH)
        if not _HERMES_PYTHON:
            logger.error("no python interpreter with hermes_cli found — /run will refuse")
    else:
        logger.error("hermes binary not found in PATH")
    discovery_task = asyncio.create_task(_rediscover_hermes())
    _sweep_stale_run_cgroups()
    yield
    discovery_task.cancel()
    try:
        await discovery_task
    except asyncio.CancelledError:
        pass
    _HERMES_PATH = None
    _HERMES_PYTHON = None
    _HERMES_VERSION = None


app = FastAPI(title="AITBC Hermes Agent Service", version="1.0.0", lifespan=lifespan)
# #4303: literal NaN/Infinity in a JSON body must 422, not 500.
register_request_validation_error_handler(app)

# AUDIT-HE-ANON-BODY-PARSED-BEFORE-GATE-1 (#3780): the longest valid prompt
# is 100,000 chars; worst-case JSON escaping (~6 bytes/char for control
# characters) puts the largest legitimate body near 600 KiB. Anything
# bigger is rejected here — before routing, dependencies, or body parsing —
# so an anonymous POST cannot make the service buffer and parse tens of MB.
_MAX_REQUEST_BODY_BYTES = 768 * 1024


@app.middleware("http")
async def _reject_oversized_bodies(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH"):
        if request.headers.getlist("transfer-encoding"):
            return JSONResponse(
                status_code=411, content={"detail": "Content-Length required; transfer encoding is not accepted"}
            )
        lengths = request.headers.getlist("content-length")
        if not lengths:
            return JSONResponse(status_code=411, content={"detail": "Content-Length required"})
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length"})
        length = lengths[0].lstrip("0") or "0"
        cap = str(_MAX_REQUEST_BODY_BYTES)
        # Compare decimal text instead of int(): an attacker-controlled giant
        # value must not allocate an arbitrary-size integer.
        if (len(length), length) > (len(cap), cap):
            return JSONResponse(status_code=413, content={"detail": "request body too large"})
    return await call_next(request)


class HermesRunRequest(BaseModel):
    """One-shot Hermes execution request."""

    prompt: str = Field(..., min_length=1, max_length=100000, description="Prompt to send to Hermes")
    max_time: int = Field(
        default=_HERMES_MAX_TIME_DEFAULT,
        ge=1,
        le=_HERMES_MAX_TIME_LIMIT,
        description="Maximum wall-clock execution time in seconds",
    )
    model: str | None = Field(default=None, description="Optional model override")
    provider: str | None = Field(default=None, description="Optional provider override")
    reasoning: str | None = Field(default=None, description="Optional reasoning effort level")
    toolsets: str | None = Field(default=None, description="Optional comma-separated toolsets")


def _paid_run_config_failures() -> list[str]:
    """Configuration checks a paid /run performs before it can succeed (#3777).

    Mirrors the 503 gates inside ``_build_command`` — resolved model and
    provider allowlists, resolved toolsets, the hermes binary and its python interpreter — plus the
    run credential: market buyers authenticate with the per-job
    ``X-Access-Key``/``X-Access-Secret``/``X-Job-Id`` triple and never see a
    shop-local key, so a set ``HERMES_RUN_API_KEY`` makes every paid run
    answer 401. Returns the names of the failed checks.
    """
    failures: list[str] = []
    if not _HERMES_PATH:
        failures.append("hermes_binary")
    if not _HERMES_PYTHON:
        failures.append("hermes_python")
    allowed_models = _HERMES_ALLOWED_MODELS or ([_HERMES_DEFAULT_MODEL] if _HERMES_DEFAULT_MODEL else [])
    if not allowed_models:
        failures.append("models")
    allowed_providers = _HERMES_ALLOWED_PROVIDERS or ([_HERMES_DEFAULT_PROVIDER] if _HERMES_DEFAULT_PROVIDER else [])
    if not allowed_providers:
        failures.append("providers")
    allowed_toolsets = _HERMES_ALLOWED_TOOLSETS or [t.strip() for t in _HERMES_DEFAULT_TOOLSETS.split(",") if t.strip()]
    if not allowed_toolsets:
        failures.append("toolsets")
    if _HERMES_RUN_API_KEY:
        failures.append("run_api_key")
    # #4415: empty SHOP_GATE_SERVICE_TYPES 403s every gated call — a paid
    # run can never succeed, so readiness must name it.
    if not service_types_allowlist():
        failures.append("service_types_allowlist")
    # #4416: the unit runs as aitbc-hermes, which cannot read the provider
    # wallet dir — it can neither sign billing reports (#2365) nor pass the
    # #4384 provider binding. Same coarse check ollama-gate's /health uses.
    if not billing_signing_ready():
        failures.append("billing_signing")
    return failures


@app.get("/health")
async def health():
    """Health check: liveness plus whether any paid run can currently succeed."""
    return create_simple_health_response(
        "hermes_agent",
        status="ok" if _HERMES_PATH else "error",
        ready=not _paid_run_config_failures(),
        version=_HERMES_VERSION,
        default_model=_HERMES_DEFAULT_MODEL or "unset",
        default_provider=_HERMES_DEFAULT_PROVIDER or "unset",
        default_reasoning=_HERMES_DEFAULT_REASONING,
        default_toolsets=_HERMES_DEFAULT_TOOLSETS or "unset",
        max_time_default=_HERMES_MAX_TIME_DEFAULT,
        max_time_limit=_HERMES_MAX_TIME_LIMIT,
        # Effective paid-job verify target (#2318).
        market_verify_url=MARKET_VERIFY_URL,
    )


@app.get("/ready")
async def ready():
    """Readiness probe: 503 when no paid /run can succeed on this config (#3777).

    /health stays a liveness check; probes that gate traffic on paid-job
    capability should use this endpoint. The failed check names are safe to
    return — they are fixed config labels, never exception text.
    """
    failures = _paid_run_config_failures()
    if failures:
        return JSONResponse(
            status_code=503,
            content={
                "status": "not_ready",
                "service": "hermes_agent",
                "failed_checks": failures,
            },
        )
    return {"status": "ready", "service": "hermes_agent"}


@app.get("/capabilities")
async def capabilities():
    """Return safe, non-secret configuration for buyers."""
    return {
        "service": "hermes",
        "version": _HERMES_VERSION,
        "default_model": _HERMES_DEFAULT_MODEL or None,
        "default_provider": _HERMES_DEFAULT_PROVIDER or None,
        "default_reasoning": _HERMES_DEFAULT_REASONING,
        "default_toolsets": _HERMES_DEFAULT_TOOLSETS or None,
        "allowed_models": _HERMES_ALLOWED_MODELS or None,
        "allowed_providers": _HERMES_ALLOWED_PROVIDERS or None,
        "allowed_toolsets": _HERMES_ALLOWED_TOOLSETS or None,
        "max_time_default": _HERMES_MAX_TIME_DEFAULT,
        "max_time_limit": _HERMES_MAX_TIME_LIMIT,
    }


async def _communicate_bounded(proc: asyncio.subprocess.Process, limit: int) -> tuple[bytes, bytes, bool, bool]:
    """Drain stdout+stderr concurrently, retaining at most ``limit`` bytes each.

    Returns ``(stdout, stderr, stdout_truncated, stderr_truncated)``. Unlike
    ``proc.communicate()`` the retained memory is bounded by ``limit`` per
    stream regardless of how much the child writes.
    """

    out_stream = proc.stdout
    err_stream = proc.stderr
    if out_stream is None or err_stream is None:
        raise RuntimeError("hermes subprocess pipes missing")

    async def _drain(stream: asyncio.StreamReader) -> tuple[bytes, bool]:
        kept = bytearray()
        total = 0
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            remaining = limit - len(kept)
            if remaining > 0:
                kept += chunk[:remaining]
        return bytes(kept), total > limit

    # Drain both pipes concurrently: a sequential read can deadlock when the
    # child fills the unread pipe's buffer while we wait on the other.
    (out_b, out_trunc), (err_b, err_trunc) = await asyncio.gather(_drain(out_stream), _drain(err_stream))
    return out_b, err_b, out_trunc, err_trunc


async def _watch_client_disconnect(request: Any, proc: asyncio.subprocess.Process, state: dict[str, bool]) -> None:
    """AUDIT-HE-GONE-CALLER-STILL-RUNS-AND-BILLS-1 (#3775): a client disconnect
    does NOT cancel the handler task — without a watcher the paid run would
    continue to completion and still bill. Poll is_disconnected() and kill
    the process group on disconnect; ``state["disconnected"]`` tells the
    caller to answer 499 and skip billing."""
    if request is None:
        return
    while True:
        try:
            gone = await request.is_disconnected()
        # request doubles without the method just never disconnect
        except Exception:  # noqa: BLE001
            return
        if gone:
            state["disconnected"] = True
            _kill_process_group(proc)
            return
        await asyncio.sleep(1.0)


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the child's whole process group (it is a session leader)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()  # Process.kill() is synchronous
        except ProcessLookupError:
            pass


async def _reap_after_kill(proc: asyncio.subprocess.Process) -> None:
    """Bounded wait for the killed child to be reaped.

    ``proc.wait()`` only waits on the direct child — a descendant that
    escaped the process group (setsid/double-fork) keeps the pipes open but
    cannot stretch this wait. Any cancellation delivered while reaping is
    swallowed: the caller is already on a kill path and the child watcher
    reaps the child even if we stop awaiting it.
    """
    try:
        await asyncio.wait_for(proc.wait(), timeout=_POST_KILL_DRAIN_SECONDS)
    # TimeoutError and re-delivered CancelledError both fine here
    except BaseException:  # noqa: BLE001
        logger.warning("post-kill reap timed out or was cancelled for pid %s", proc.pid)


# AUDIT-HE-SETSID-ESCAPEE-RESIDUAL-UNREGISTERED-1 (#3778): killpg cannot reach
# a descendant that calls setsid — it leaves the process group but stays in
# the same cgroup. Each run therefore gets its own cgroup under the unit's
# delegated subtree (Delegate=yes in aitbc-hermes-agent.service): the child
# self-moves before exec, and cgroup.kill SIGKILLs every member — escapees
# included — when the run ends.
def _service_cgroup_dir() -> str | None:
    """This service's cgroup v2 directory, or None off systemd/cgroup v1."""
    try:
        with open("/proc/self/cgroup", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("0::"):
                    rel = line.strip().split("::", 1)[1]
                    path = os.path.join("/sys/fs/cgroup", rel.lstrip("/"))
                    return path if os.path.isdir(path) else None
    except OSError:
        pass
    return None


def _create_run_cgroup() -> str | None:
    """Fresh per-run cgroup under the delegated service subtree, or None.

    None means containment is unavailable (no Delegate=, cgroup v1, or a
    non-systemd dev run) — the caller then keeps the legacy killpg-only
    behaviour. An empty leftover dir from a failed spawn is harmless and is
    swept at the next service start.
    """
    base = _service_cgroup_dir()
    if base is None:
        return None
    run_dir = os.path.join(base, f"run-{os.getpid()}-{time.monotonic_ns()}")
    try:
        os.mkdir(run_dir)
    except OSError:
        return None
    return run_dir


def _sweep_stale_run_cgroups() -> None:
    """Remove empty run-* cgroup dirs left by killed runs or failed spawns."""
    base = _service_cgroup_dir()
    if base is None:
        return
    try:
        for name in os.listdir(base):
            if name.startswith("run-"):
                try:
                    os.rmdir(os.path.join(base, name))
                except OSError:
                    pass  # non-empty (live run) or already gone
    except OSError:
        pass


def _wrap_in_cgroup(command: list[str], cgroup_procs: str) -> list[str]:
    """Move the exec'd child into the run cgroup before it can fork (#3778).

    ``sh -c 'echo $$ > procs && shift && exec "$@"'`` writes the shell's own
    pid — preserved across exec — so the process is inside the cgroup before
    hermes (or anything it spawns) exists. No fork can slip between spawn
    and the move the way a parent-side cgroup.procs write possibly could.
    """
    return ["/bin/sh", "-c", 'echo $$ > "$1" && shift && exec "$@"', "aitbc-hermes-run", cgroup_procs, *command]


def _contain_run(command: list[str]) -> tuple[list[str], str | None]:
    """Wrap ``command`` in the per-run cgroup when delegation is available.

    Returns ``(command, cgroup_dir)`` — ``cgroup_dir`` is None on the legacy
    path (no Delegate=, cgroup v1, non-systemd dev run) and must still be
    passed to ``_kill_run_cgroup`` (a no-op for None).
    """
    cgroup_dir = _create_run_cgroup()
    if cgroup_dir is None:
        return command, None
    return _wrap_in_cgroup(command, os.path.join(cgroup_dir, "cgroup.procs")), cgroup_dir


def _kill_run_cgroup(cgroup_dir: str | None) -> None:
    """Kill every process in the run cgroup — setsid escapees included."""
    if cgroup_dir is None:
        return
    try:
        kill_file = os.path.join(cgroup_dir, "cgroup.kill")
        if os.path.exists(kill_file):
            # Kernel >= 5.14: atomic kill of all cgroup members, sessions
            # notwithstanding — the mechanism killpg cannot provide.
            with open(kill_file, "w", encoding="ascii") as fh:
                fh.write("1")
        else:
            # Pre-5.14 fallback: SIGKILL each member listed in cgroup.procs.
            # Members that fork during the sweep land in the same file and
            # are caught by re-reading until it drains or we give up.
            procs_file = os.path.join(cgroup_dir, "cgroup.procs")
            for _ in range(5):
                try:
                    with open(procs_file, encoding="ascii") as fh:
                        pids = [int(p) for p in fh.read().split()]
                except OSError:
                    break
                if not pids:
                    break
                for pid in pids:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
        try:
            os.rmdir(cgroup_dir)
        except OSError:
            pass  # members still dying — swept as empty at next startup
    except OSError as exc:
        logger.warning("run cgroup cleanup failed for %s: %s", cgroup_dir, exc)


def _validated_allowlists() -> tuple[list[str], list[str]]:
    """Resolve the effective model/provider allowlists (HERMES-IPFS-DEPTH2-1
    #1633: empty allowlist means "default only", never unrestricted;
    HERMES-ALLOWLIST-1 #1804: empty resolved set is a 503, not allow-all)."""
    allowed_models = _HERMES_ALLOWED_MODELS or ([_HERMES_DEFAULT_MODEL] if _HERMES_DEFAULT_MODEL else [])
    allowed_providers = _HERMES_ALLOWED_PROVIDERS or ([_HERMES_DEFAULT_PROVIDER] if _HERMES_DEFAULT_PROVIDER else [])
    if not allowed_models:
        raise HTTPException(status_code=503, detail="Models are not configured for this offer")
    if not allowed_providers:
        raise HTTPException(status_code=503, detail="Providers are not configured for this offer")
    return allowed_models, allowed_providers


def _append_allowed_option(
    command: list[str], flag: str, requested: str | None, default: str | None, allowed: list[str], label: str
) -> None:
    """Append ``flag value`` when a non-default-or-allowed option was chosen."""
    value = requested or default
    if not value:
        return
    if value not in allowed:
        raise HTTPException(status_code=400, detail=f"{label} '{value}' is not allowed by this offer")
    command.extend([flag, value])


def _resolve_requested_toolsets(request: HermesRunRequest) -> list[str]:
    """Buyer-requested toolsets validated against the shop allowlist
    (HERMES-IPFS-DEPTH2-1 #1633: empty allowlist falls back to the default
    toolsets; nothing requested and no default emits the conservative set
    bounded by the allowlist — never hermes' full profile)."""
    raw = request.toolsets if request.toolsets is not None else _HERMES_DEFAULT_TOOLSETS
    requested = [t.strip() for t in (raw or "").split(",") if t.strip()]
    if request.toolsets is not None and not requested:
        # '', ',' or ' , ' means "use the default", not "run unrestricted".
        requested = [t.strip() for t in _HERMES_DEFAULT_TOOLSETS.split(",") if t.strip()]
    allowed_toolsets = _HERMES_ALLOWED_TOOLSETS or [t.strip() for t in _HERMES_DEFAULT_TOOLSETS.split(",") if t.strip()]
    if not allowed_toolsets:
        raise HTTPException(status_code=503, detail="Toolsets are not configured for this offer")
    for t in requested:
        if t not in allowed_toolsets:
            raise HTTPException(status_code=400, detail=f"Toolset '{t}' is not allowed by this offer")
    if not requested:
        requested = [t for t in (x.strip() for x in _CONSERVATIVE_TOOLSETS.split(",")) if t in allowed_toolsets] or list(
            allowed_toolsets
        )
    return requested


def _write_prompt_file(directory: str, prompt: str) -> str:
    """Write the buyer prompt to a 0600 file for the launcher (#3779)."""
    path = os.path.join(directory, "hermes_prompt.txt")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(prompt)
    return path


def _build_command(request: HermesRunRequest, usage_path: str, prompt_path: str) -> list[str]:
    """Build the hermes one-shot command from the request and shop defaults.

    The command runs ``hermes_prompt_file.py`` under the hermes venv python
    with the prompt-file path; the launcher injects the prompt into the
    child's own sys.argv, so the buyer's prompt never reaches the OS-level
    command line (#3779).
    """
    if not _HERMES_PATH:
        raise HTTPException(status_code=503, detail="Hermes binary is not available")
    if not _HERMES_PYTHON:
        raise HTTPException(status_code=503, detail="Hermes python interpreter is not available")

    command = [_HERMES_PYTHON, _LAUNCHER_PATH, prompt_path, "--usage-file", usage_path]

    allowed_models, allowed_providers = _validated_allowlists()
    _append_allowed_option(
        command, "--model", request.model or _HERMES_DEFAULT_MODEL, _HERMES_DEFAULT_MODEL, allowed_models, "Model"
    )
    _append_allowed_option(
        command,
        "--provider",
        request.provider or _HERMES_DEFAULT_PROVIDER,
        _HERMES_DEFAULT_PROVIDER,
        allowed_providers,
        "Provider",
    )

    reasoning = request.reasoning or _HERMES_DEFAULT_REASONING
    if reasoning:
        if reasoning.lower() not in _REASONING_LEVELS:
            raise HTTPException(status_code=400, detail=f"Invalid reasoning level '{reasoning}'")
        command.extend(["--reasoning", reasoning.lower()])

    requested = _resolve_requested_toolsets(request)
    if requested:
        command.extend(["--toolsets", ",".join(requested)])

    return command


@app.post("/run")
async def run_hermes(
    request: HermesRunRequest,
    raw_request: Request,
    job: Annotated[dict[str, Any] | None, Depends(require_job_access)] = None,
    _cred: None = Depends(_require_run_credential),
):
    """Run a one-shot Hermes prompt and return the result plus timing."""
    job_id = str((job or {}).get("job_id") or (raw_request.headers.get("X-Job-Id") if raw_request is not None else "") or "")
    # Check-and-add is atomic — no await between them — so two concurrent
    # /run calls on the same paid job cannot both pass the guard.
    if job_id:
        if job_id in _inflight_jobs:
            raise HTTPException(status_code=429, detail="job already has a run in flight")
        _inflight_jobs.add(job_id)
    try:
        try:
            await asyncio.wait_for(_run_semaphore.acquire(), timeout=_HERMES_RUN_QUEUE_TIMEOUT)
        except TimeoutError:
            raise HTTPException(
                status_code=503,
                detail="Hermes run queue is full; retry later",
                headers={"Retry-After": "30"},
            ) from None
        try:
            return await _run_hermes_inner(request, raw_request, (job or {}).get("provider_address"))
        except HTTPException:
            # Deliberate answers (400 allowlist/reasoning rejections, 503
            # unconfigured-offer, 502 nonzero exit, 504 timeout — all carrying a
            # detail) are already specific — do not double-log them as faults.
            raise
        except Exception:
            # A genuine service fault — subprocess spawn failure, tempfile
            # errors, anything unexpected — stays a 500 but must leave a trace:
            # uvicorn ran at log_level="critical" and paid-job failures were
            # completely silent (#2320).
            logger.exception("hermes run failed")
            raise
        finally:
            # Semaphore.release() is synchronous
            _run_semaphore.release()  # ratchet: unawaited-async
    finally:
        if job_id:
            _inflight_jobs.discard(job_id)


class _HermesRunOutcome:
    """Result of one bounded hermes subprocess run."""

    __slots__ = ("timed_out", "output_truncated", "stdout", "stderr", "returncode", "elapsed", "usage", "abandoned")

    def __init__(
        self,
        *,
        timed_out: bool,
        output_truncated: bool,
        stdout: str,
        stderr: str,
        returncode: int,
        elapsed: float,
        usage: dict[str, Any],
        abandoned: bool,
    ) -> None:
        self.timed_out = timed_out
        self.output_truncated = output_truncated
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.elapsed = elapsed
        self.usage = usage
        self.abandoned = abandoned


def _read_usage_file(usage_path: str) -> dict[str, Any]:
    """Try to read the hermes usage report if it was produced. Cap the slurp
    (#1666): the file is written by the shop-controlled hermes binary, but an
    oversized or malformed file must not be loaded wholesale."""
    usage: dict[str, Any] = {}
    try:
        if os.path.getsize(usage_path) <= _USAGE_FILE_MAX_BYTES:
            with open(usage_path) as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                usage = loaded
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("usage stats unreadable, starting empty: %s", exc)
    return usage


async def _execute_hermes_run(
    command: list[str],
    cwd: str,
    max_time: int,
    usage_path: str,
    raw_request: Request | None,
    env: dict[str, str] | None = None,
) -> _HermesRunOutcome:
    """Spawn hermes, enforce the wall-clock bound, and collect capped output.

    Async subprocess keeps the event loop free for the duration of the run
    (up to max_time) so /health stays responsive; on timeout the child is
    killed and whatever output it produced is still collected. A client
    disconnect (watched via ``_watch_client_disconnect``) kills the process
    group early and marks the outcome abandoned so the caller answers 499
    and skips billing (#3775).
    """
    t_start = time.time()
    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env or _hermes_child_env(),
        start_new_session=True,
    )
    timed_out = False
    output_truncated = False
    run_state: dict[str, bool] = {"disconnected": False}
    disconnect_watcher = asyncio.create_task(_watch_client_disconnect(raw_request, proc, run_state))
    try:
        out_b, err_b, out_trunc, err_trunc = await asyncio.wait_for(
            _communicate_bounded(proc, _HERMES_MAX_OUTPUT_BYTES), timeout=max_time
        )
        output_truncated = out_trunc or err_trunc
    except TimeoutError:
        # The child is a session leader (start_new_session=True), so its
        # pid is also its process-group id. Killing only the direct child
        # leaves tool subprocesses alive holding the stdout/stderr pipes —
        # a naive communicate() would then block until THEY exit, stretching
        # the enforced max_time bound arbitrarily (#1473).
        _kill_process_group(proc)
        # Bounded reap: killpg covers the process group, but a descendant
        # that escaped it (setsid / double-fork) keeps running — there is
        # no cgroup containment (#1683 item 3, needs a design decision).
        # proc.wait() only waits on the direct child, so the escapee
        # cannot stretch this either; the 504 below discards output anyway.
        await _reap_after_kill(proc)
        out_b, err_b = b"", b""
        timed_out = True
    except asyncio.CancelledError:
        # HERMES-RESIDUAL-1 (#1683): service shutdown or task cancellation
        # (NOT a client disconnect — Starlette leaves this task running;
        # #3775's watcher covers that case) — without an explicit kill the
        # hermes child keeps running detached in its own session with NO
        # timeout.
        _kill_process_group(proc)
        await _reap_after_kill(proc)
        raise
    except BaseException:
        # Any other failure mid-run (e.g. pipe error) must not leak the
        # child either — same kill+reap, then propagate.
        _kill_process_group(proc)
        await _reap_after_kill(proc)
        raise
    finally:
        disconnect_watcher.cancel()
    if run_state["disconnected"]:
        # #3775: the caller is gone — the watcher already killed the process
        # group. Report abandoned so the caller answers 499 and returns
        # before billing: a dead client is never billed for a run it cannot
        # collect.
        logger.info("hermes run abandoned: client disconnected")
        return _HermesRunOutcome(
            timed_out=False,
            output_truncated=False,
            stdout="",
            stderr="",
            returncode=-1,
            elapsed=time.time() - t_start,
            usage={},
            abandoned=True,
        )
    # HERMES-IPFS-DEPTH2-1 (#1633): communicate() returning only proves the
    # pipe-holding processes exited — a grandchild that detached its fds
    # (redirected stdout/stderr) survives in the group on the success and
    # non-zero-exit paths too. killpg is harmless when the group is already
    # gone (ProcessLookupError) and the pgid cannot be recycled while a
    # member still lives, so sweep it on every exit path.
    _kill_process_group(proc)
    elapsed = time.time() - t_start
    stdout = out_b.decode(errors="replace")
    stderr = err_b.decode(errors="replace")
    returncode = -1 if timed_out else (proc.returncode or 0)
    return _HermesRunOutcome(
        timed_out=timed_out,
        output_truncated=output_truncated,
        stdout=stdout,
        stderr=stderr,
        returncode=returncode,
        elapsed=elapsed,
        usage=_read_usage_file(usage_path),
        abandoned=False,
    )


async def _run_hermes_inner(
    request: HermesRunRequest,
    raw_request: Request | None = None,
    provider_address: str | None = None,
):
    # Use a temporary working directory to avoid loading AGENTS.md/skills from the
    # service source tree.  Hermes still reads HERMES_HOME for config and env.
    with tempfile.TemporaryDirectory(prefix="hermes_run_") as tmpdir:
        usage_fd, usage_path = tempfile.mkstemp(prefix="hermes_usage_", suffix=".json", dir=tmpdir)
        # os.close() is synchronous
        os.close(usage_fd)  # ratchet: unawaited-async
        prompt_path = _write_prompt_file(tmpdir, request.prompt)
        command = _build_command(request, usage_path, prompt_path)
        # #3778: contain the run's whole process tree in a per-run cgroup so
        # a setsid escapee cannot outlive the paid run. None -> legacy path.
        command, cgroup_dir = _contain_run(command)

        # #3773: per-run HERMES_HOME — shop config only, no shared memory,
        # sessions or state.db. The child env override below is what hermes
        # actually reads; the service's own HERMES_HOME stays untouched.
        run_home = os.path.join(tmpdir, "hermes_home")
        _prepare_run_home(run_home)
        child_env = _hermes_child_env()
        child_env["HERMES_HOME"] = run_home

        try:
            outcome = await _execute_hermes_run(command, tmpdir, request.max_time, usage_path, raw_request, env=child_env)
        finally:
            # #3778: cgroup.kill reaches descendants that escaped the process
            # group (setsid/double-fork) — runs on every outcome, including
            # the re-raising except paths inside _execute_hermes_run.
            _kill_run_cgroup(cgroup_dir)

    if outcome.abandoned:
        return JSONResponse(
            status_code=499,
            content={"status": "cancelled", "detail": "client disconnected"},
        )
    if outcome.timed_out:
        # A paid job that hits the wall-clock bound still needs a journal
        # line — the 504 detail only reaches the caller (#2320).
        logger.warning("hermes run exceeded max_time of %ss", request.max_time)
        raise HTTPException(
            status_code=504,
            detail="Hermes run exceeded max_time of " + str(request.max_time) + "s",
        )

    if outcome.returncode != 0:
        logger.warning("Hermes exited with code %s: %s", outcome.returncode, outcome.stderr[:500])
        raise HTTPException(
            status_code=502,
            detail="Hermes run failed (exit " + str(outcome.returncode) + ")",
        )

    result_text = outcome.stdout.strip()
    result_hash = hashlib.sha256(result_text.encode()).hexdigest()
    elapsed_rounded = round(outcome.elapsed, 2)
    duration_minutes = round(outcome.elapsed / 60, 4)

    # #2365: attest the billed usage to the market service before answering —
    # settlement prices the escrow from this report, which the provider
    # wallet signs (provider_address comes from the verified job record,
    # never request headers). Never raises; a missed report degrades to
    # full-lock settlement. raw_request is None only for direct test calls.
    if raw_request is not None:
        await report_request_billing(raw_request, {"duration_minutes": duration_minutes}, provider_address=provider_address)

    return JSONResponse(
        {
            "text": result_text,
            "status": "completed",
            "output_truncated": outcome.output_truncated,
            "elapsed_seconds": elapsed_rounded,
            "duration_minutes": duration_minutes,
            "result_hash": result_hash,
            "model": request.model or _HERMES_DEFAULT_MODEL or None,
            "provider": request.provider or _HERMES_DEFAULT_PROVIDER or None,
            "reasoning": request.reasoning or _HERMES_DEFAULT_REASONING,
            "toolsets": request.toolsets or _HERMES_DEFAULT_TOOLSETS or None,
            "usage": outcome.usage,
        }
    )


if __name__ == "__main__":
    # code default only; the effective bind is pinned per host in the systemd unit. the containers run no firewall of their own, so a bind-all default is reachable by every other container on the bridge; accepted deviation tracked in docs/deployment/NETWORK_POLICY.md, not a safe fallback
    host = os.getenv("HERMES_BIND_HOST", "0.0.0.0")
    port = int(os.getenv("HERMES_BIND_PORT", os.getenv("HERMES_PORT", "8270")))
    # log_level="critical" made every handler traceback invisible — paid-job
    # failures left no journal trace at all (#2320, the same gap #2319 fixed
    # in whisper). "info" surfaces uvicorn.error tracebacks without
    # per-request noise; access_log stays off because /health and
    # /capabilities polling would flood the journal.
    uvicorn.run(app, host=host, port=port, log_level="info", access_log=False, log_config=None)
