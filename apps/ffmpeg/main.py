from typing import Annotated, Any

"""
AITBC FFmpeg Video Processing Service
FastAPI service wrapping FFmpeg with GPU acceleration (NVENC/NVDEC)
Port: 8230
"""

import asyncio
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from decimal import Decimal, InvalidOperation

import uvicorn  # noqa: E402
from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.routing import APIRoute  # noqa: E402

from aitbc.aitbc_logging import configure_logging, get_logger  # noqa: E402
from aitbc.health_checks import create_simple_health_response  # noqa: E402
from aitbc.media_guard import ffmpeg_input_guard  # noqa: E402
from aitbc.middleware import register_request_validation_error_handler  # noqa: E402
from aitbc.shop_gate import (  # noqa: E402
    MARKET_VERIFY_URL,
    report_request_billing,
    require_job_access,
    service_types_allowlist,
)
from aitbc.utils.env import subprocess_env  # noqa: E402

configure_logging(level="INFO", service_name="ffmpeg", to_file=True)
logger = get_logger(__name__)

# Subprocess probe failure surface: missing binaries (OSError), subprocess
# errors, timeouts, and response-parsing data-shape errors.
_OPS_ERRORS = (
    OSError,
    subprocess.SubprocessError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
)


_device = os.getenv("FFMPEG_GPU_DEVICE", "0")
_hw_accel = os.getenv("FFMPEG_HW_ACCEL", "cuda")
# When the configured accelerator is missing, optional software transcode (#5299).
_active_hw_accel: str | None = None
# Wall-clock epoch when a configured hwaccel first fell back to software (#5302).
_hw_accel_downgraded_at: float | None = None
_ALLOW_SOFTWARE_FALLBACK = os.getenv("FFMPEG_ALLOW_SOFTWARE_FALLBACK", "").strip().lower() in {"1", "true", "yes", "on"}


def _configured_hw_wants_hardware() -> bool:
    if not _hw_accel or _hw_accel.lower() in {"none", "software", "cpu"}:
        return False
    return True


def _effective_hw_accel() -> str:
    if _active_hw_accel is not None:
        return _active_hw_accel
    return _hw_accel


def _software_fallback_allowed() -> bool:
    return _ALLOW_SOFTWARE_FALLBACK


def _software_fallback_downgraded() -> bool:
    """True when configured hardware is absent but optional software mode is active."""
    return _configured_hw_wants_hardware() and _effective_hw_accel() == "" and _software_fallback_allowed()


def _hw_accel_probe_needed() -> bool:
    """Whether the next admission or health probe should re-run ``ffmpeg -hwaccels``."""
    if _active_hw_accel is None:
        return True
    if not _configured_hw_wants_hardware():
        return False
    if _active_hw_accel == _hw_accel:
        return False
    return _active_hw_accel == "" and _software_fallback_allowed()


def _mark_hw_accel_downgraded(configured_accel: str) -> None:
    global _active_hw_accel, _hw_accel_downgraded_at
    if _hw_accel_downgraded_at is None:
        _hw_accel_downgraded_at = time.time()
        logger.warning(
            "FFmpeg downgraded to software encoding (configured accelerator '%s' unavailable)",
            configured_accel,
        )
    _active_hw_accel = ""


def _hw_accel_health_fields() -> dict[str, Any]:
    effective = _effective_hw_accel()
    downgraded = _software_fallback_downgraded()
    fields: dict[str, Any] = {
        "hw_accel_configured": _hw_accel,
        "effective_hw_accel": effective or "software",
        "software_fallback_active": downgraded,
    }
    if downgraded and _hw_accel_downgraded_at is not None:
        fields["hw_accel_downgraded_since"] = _hw_accel_downgraded_at
    return fields


# Island IPFS daemon — the delivered output is uploaded here so the buyer can
# fetch it, then the local file is deleted (#799). Same env name the miner's
# task executor uses.
_ISLAND_IPFS_API = os.getenv("ISLAND_IPFS_API", "http://127.0.0.1:5002")

# AUDIT-FF-OUTPUT-PINS-NEVER-RELEASED-1 (#3765): #1786 pins every delivered
# output so island-IPFS GC cannot drop it, but nothing ever unpinned — each
# paid transcode added up to 4 GiB of permanent pins. Outputs now carry a
# retention TTL: the pin is recorded with an unpin deadline in a state file
# under the unit's ReadWritePaths, and a sweeper issues pin/rm once the
# deadline passes. The file (not memory) is the source of truth so a service
# restart does not strand already-delivered outputs as permanent pins.
_OUTPUT_PIN_TTL_S = float(os.getenv("FFMPEG_OUTPUT_PIN_TTL_HOURS", "72")) * 3600


def _default_pin_state_path() -> str:
    return os.path.join(os.getenv("AITBC_DATA_DIR", "/var/lib/aitbc"), "ffmpeg-output-pins.json")


_PIN_STATE_PATH = os.getenv("FFMPEG_PIN_STATE_FILE", _default_pin_state_path())
_PIN_SWEEP_INTERVAL_S = float(os.getenv("FFMPEG_PIN_SWEEP_SECONDS", "300"))
# SWEEP-TRAP-AUDIT-1 (#4558): an unpin refusal the daemon *answered* (HTTP
# error — not-pinned or invalid cid) is deterministic: the pin is absent and
# no amount of retrying will ever succeed, yet the sweeper used to re-try it
# every interval forever (the live case: test-era fake cids in the state
# file warning 4x every 5 minutes for weeks). Consecutive answered refusals
# are now counted per cid and the entry is dropped past this bound — the
# recorded pin either never existed or is already gone, so the drop loses no
# unpin. Transport failures (daemon unreachable, no answer) never count:
# the pin state is genuinely unknown and the entry must be retried.
_OUTPUT_PIN_MAX_REFUSALS = int(os.getenv("FFMPEG_OUTPUT_PIN_MAX_REFUSALS", "3"))
_pin_state_lock = asyncio.Lock()
# In-memory consecutive answered-refusal counts per cid. Process restart
# resets them — acceptable: the bound re-accrues within a few sweeps, and
# the alternative (persisting counts in the state file) buys nothing real.
_pin_refusal_counts: dict[str, int] = {}

# Request limit. Per-request cost tracks upload size -- the transcode child and
# the output read-back for hashing both scale with it -- so this bounds what a
# single caller can make the service allocate. It is deliberately coupled to the
# unit's MemoryMax=2G: the measured 229M job peaked at 1.16G, so 512MB leaves
# headroom for the ffmpeg child and the hashed output without reaching the
# MemoryHigh throttling band. Raise MemoryMax and this together, or neither.
_MAX_UPLOAD_BYTES = int(os.getenv("FFMPEG_MAX_UPLOAD_MB", "512")) * 1024 * 1024
_UPLOAD_CHUNK = 1024 * 1024
# The whole request body, not just the file part: multipart adds boundaries and
# the other form fields on top, so the header check needs slack the per-file
# limit does not.
_MAX_BODY_BYTES = _MAX_UPLOAD_BYTES + _UPLOAD_CHUNK

# FFMPEG-ARGV-1 (#1456): caller-controlled form fields reach the ffmpeg argv.
# codec becomes the -c:v encoder name, bitrate becomes -b:v/-maxrate/-bufsize,
# so both are validated to the shapes the encoder map and ffmpeg actually
# understand before they are interpolated — anything else is a 400, never a
# decode-time ffmpeg error or an IndexError 500.
_CODEC_RE = re.compile(r"^[a-z0-9_]{1,16}$")
# AUDIT-EDGE-HERMES-E2BIG (#2807): the regex admits any well-formed label,
# so an unknown codec reached the ffmpeg argv and failed as a 500 on a paid
# job. Allowlist the labels the encoder map actually supports.
_CODEC_LABELS = {"h264", "hevc", "vp9"}
_BITRATE_RE = re.compile(r"^\d{1,4}(\.\d{1,3})?[kKmMgG]?$")
# ~400 Mbit/s ceiling: generous for any legitimate transcode, small enough
# that a nonsense rate cannot size absurd VBV buffers.
_MAX_BITRATE_BPS = 400_000_000
_BITRATE_UNITS = {"k": 1_000, "m": 1_000_000, "g": 1_000_000_000}

# FFMPEG-CONC-1 (#1459): each /process job spawns an ffmpeg child that may run
# for the full 3600s timeout against a shared GPU and the unit's MemoryMax=2G.
# Unbounded admission means N paid jobs fight for NVENC and RAM until the unit
# is OOM-killed or every job times out. The counter is a plain int — the
# check-and-increment has no await between it and the increment, so it is
# atomic on the event loop — default 2 concurrent transcodes.
_MAX_CONCURRENT = int(os.getenv("FFMPEG_MAX_CONCURRENT", "2"))
_inflight = 0

# AUDIT-FF-SAME-TOKEN-SECOND-CALL-SETTLES-FIRST-1 (#3759): a paid-job token
# must fund exactly one in-flight /process call. With no per-job guard a
# buyer could start a long transcode and fire a tiny second call on the same
# token; whichever finished first posted the billing report and settled the
# escrow at its own usage, so the long output was delivered billed at the
# tiny call's near-zero hours. Membership check-and-add has no await, so it
# is atomic on the event loop like _inflight above.
_inflight_jobs: set[str] = set()


def _claim_job_slot(job_id: str | None) -> None:
    """Admit one in-flight /process call per paid job (#3759).

    Settlement prices the escrow from the billing report of whichever call
    finishes, so a second concurrent call on the same token lets the cheapest
    finisher settle the whole job. The membership check-and-add has no await,
    so it is atomic on the event loop like ``_inflight``.
    """
    if job_id is None:
        return
    if job_id in _inflight_jobs:
        raise HTTPException(
            status_code=429,
            detail="a /process call for this job is already in flight; retry after it completes",
        )
    _inflight_jobs.add(job_id)


def _release_job_slot(job_id: str | None) -> None:
    if job_id is not None:
        _inflight_jobs.discard(job_id)


# FFMPEG-OUT-1 (#1648): output_format is caller-controlled and lands in the
# temp output's suffix, where ffmpeg picks the muxer from the extension. A
# segmenting muxer (m3u8/hls/dash) writes sidecar files the finally-cleanup
# never deletes, and nothing bounded the output's size — bitrate is capped
# but duration is not, so a long input yields an unbounded file in the
# unit's PrivateTmp. Allowlist non-segmenting containers, and pass -fs so an
# oversized transcode fails loudly (via the #3760 duration check — ffmpeg
# exits 0 at the cap) instead of filling the disk.
#
# MEM-FFMPEG-OUTPUT-CAP-1 (#3842): the cap is bounded by the cgroup, not the
# disk. PrivateTmp puts both spools on tmpfs and tmpfs pages are memcg-
# charged against the unit's MemoryMax=2G (node2 has no swap, so MemoryHigh
# cannot reclaim them either). Per job the cgroup holds the upload spool
# (<= FFMPEG_MAX_UPLOAD_MB, 512M) plus this output cap plus ~768M of
# non-tmpfs peak (the measured 1.16G job held ~419M of tmpfs). 512M keeps
# the worst case at ~1.75G under MemoryMax with ~256M margin; the old 4G
# default let a max-size transcode OOM-kill the whole service mid-job.
# Raise MemoryMax and this together, or neither.
_OUTPUT_FORMATS = {"mp4", "mov", "mkv", "webm"}
_OUTPUT_SIZES = {"1080p": (1920, 1080), "720p": (1280, 720), "480p": (854, 480)}
_MAX_OUTPUT_BYTES = int(os.getenv("FFMPEG_MAX_OUTPUT_MB", "512")) * 1024 * 1024


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for FFmpeg service"""
    try:
        await _require_hwaccel()
    except HTTPException as exc:
        app.state.accelerator_error = exc.detail
        logger.warning("FFmpeg not ready: %s", exc.detail)
    else:
        app.state.accelerator_error = None
        if _software_fallback_downgraded():
            logger.warning(
                "FFmpeg service ready in software fallback (configured %s unavailable)",
                _hw_accel,
            )
        else:
            effective = _effective_hw_accel() or "software"
            logger.info("FFmpeg service ready with %s acceleration", effective)
    # Output-pin retention sweeper (#3765): releases island-IPFS pins whose
    # TTL has passed. Started after the ffmpeg probe so a missing binary
    # does not delay the sweep; cancelled cleanly on shutdown.
    sweeper = asyncio.create_task(_pin_sweeper())
    try:
        yield
    finally:
        sweeper.cancel()
        try:
            await sweeper
        except asyncio.CancelledError:
            pass


app = FastAPI(title="AITBC FFmpeg Service", version="1.0.0", lifespan=lifespan)
# #4303: literal NaN/Infinity in a JSON body must 422, not 500.
register_request_validation_error_handler(app)


@app.middleware("http")
async def _reject_oversized_body(request: Request, call_next):
    """Refuse an oversized upload before any of it is spooled.

    The byte counter in _spool_upload bounds memory, but it runs too late to stop
    the transfer: resolving an UploadFile parameter means ``await request.form()``,
    and that consumes the entire multipart stream to disk before the endpoint is
    ever entered. A middleware is the only place that sees the request early
    enough to refuse it.

    MEDIA-UPLOAD-1 (#1671): the header check only works when a Content-Length
    exists. A chunked transfer has none, so ``request.form()`` would spool an
    unbounded body to PrivateTmp before _spool_upload's counter ever ran —
    chunked uploads are refused outright (411). Every accepted upload now
    declares its length up front; _spool_upload remains the backstop for the
    per-file limit and multipart overhead.
    """
    if "chunked" in request.headers.get("transfer-encoding", "").lower():
        return JSONResponse(
            status_code=411,
            content={"detail": "Chunked transfer encoding is not accepted; send Content-Length"},
        )
    length = request.headers.get("content-length")
    if length is not None and length.isdigit() and int(length) > _MAX_BODY_BYTES:
        return JSONResponse(
            status_code=413,
            content={"detail": f"Upload exceeds the {_MAX_UPLOAD_BYTES // (1024 * 1024)}MB limit"},
        )
    return await call_next(request)


async def _run_cmd(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run a subprocess without blocking the event loop.

    Uses the asyncio subprocess API so a long-running job leaves the loop
    free to serve /health, and a timeout really kills the child instead of
    abandoning a worker thread (asyncio.to_thread cannot kill the process).
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=subprocess_env(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    except asyncio.CancelledError:
        # #3761: wait_for only cancels communicate() — without this the ffmpeg
        # child keeps running orphaned after the caller (or the disconnect
        # watcher) goes away.
        proc.kill()
        await proc.wait()
        raise
    return subprocess.CompletedProcess(
        cmd,
        proc.returncode if proc.returncode is not None else 1,
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
    )


def _ffprobe_duration_cmd(path: str) -> list[str]:
    return [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        path,
    ]


async def _media_duration(path: str) -> float | None:
    """Container duration in seconds, or None when ffprobe cannot say.

    Used for the input side of the -fs truncation check (#3760): ffmpeg
    exits 0 after hitting the output cap, so a truncated transcode is only
    visible by comparing what went in against what came out. An unprobeable
    input yields None and the check is skipped rather than failing jobs on
    media ffprobe cannot read.
    """
    probe = await _run_cmd(_ffprobe_duration_cmd(path), timeout=60)
    if probe.returncode != 0:
        return None
    try:
        duration = float(probe.stdout.strip())
    except ValueError:
        return None
    return duration if duration > 0 else None


async def _validate_output(path: str) -> float:
    """Post-run artifact check (#1818): ffmpeg exiting 0 does not prove a
    usable output — a failed or truncated transcode can still produce an
    empty, missing, or zero-duration file that would settle as success.
    Fail loudly instead of hashing and delivering it. Returns the probed
    output duration so the caller can compare it against the input's."""
    if not os.path.exists(path):
        raise HTTPException(status_code=500, detail="ffmpeg reported success but wrote no output file")
    if os.path.getsize(path) == 0:
        raise HTTPException(status_code=500, detail="ffmpeg produced an empty output file")
    probe = await _run_cmd(_ffprobe_duration_cmd(path), timeout=60)
    if probe.returncode != 0:
        raise HTTPException(status_code=500, detail="ffmpeg output failed ffprobe validation")
    try:
        duration = float(probe.stdout.strip())
    except ValueError:
        duration = 0.0
    if not duration > 0:
        raise HTTPException(status_code=500, detail="ffmpeg output has no playable duration")
    return duration


def _safe_suffix(filename: str | None) -> str:
    """Bound the caller-supplied extension before it becomes part of a filename.

    Not a traversal guard -- splitext() only returns text after the last dot of
    the last path segment, so the result can never contain a separator. This is
    about a multi-kilobyte "extension" turning into ENAMETOOLONG, and about the
    temp name staying something a human can recognise in a directory listing.
    """
    ext = os.path.splitext(filename or "")[1]
    if not ext or len(ext) > 10 or not ext[1:].isalnum():
        return ".mp4"
    return ext.lower()


def _ipfs_pin_cid(cid: str) -> None:
    """Pin ``cid`` on the island daemon so GC cannot drop job outputs (#1786)."""
    import requests

    resp = requests.post(
        f"{_ISLAND_IPFS_API.rstrip('/')}/api/v0/pin/add",
        params={"arg": cid},
        timeout=600,
    )
    resp.raise_for_status()


def _ipfs_add_file(path: str, filename: str) -> str:
    """Upload a local file to the island IPFS daemon; returns the CID.

    Streams from disk — outputs can be as large as the 512 MB upload cap, so
    they must not be buffered whole (#799). Pins immediately after add (#1786)
    so uploads are not GC-eligible like bare ``add`` leaves them (#1612)."""
    import requests

    with open(path, "rb") as f:
        resp = requests.post(
            f"{_ISLAND_IPFS_API.rstrip('/')}/api/v0/add",
            files={"file": (filename, f)},
            timeout=600,
        )
    resp.raise_for_status()
    cid = str(resp.json().get("Hash") or "")
    if not cid:
        raise ValueError("IPFS add returned no Hash")
    _ipfs_pin_cid(cid)
    return cid


def _ipfs_unpin_cid(cid: str) -> None:
    """Drop the retention pin once the output's TTL has passed (#3765)."""
    import requests

    resp = requests.post(
        f"{_ISLAND_IPFS_API.rstrip('/')}/api/v0/pin/rm",
        params={"arg": cid},
        timeout=120,
    )
    resp.raise_for_status()


def _ipfs_pin_absent_proven(cid: str) -> bool:
    """True only when the daemon POSITIVELY reports the cid as not pinned.

    #4558 respin: an HTTP error status alone never proves absence — 500 can
    be an internal daemon fault, and 401/403/429/502/503/504 are auth,
    rate-limit or gateway noise. The only admissible evidence is the
    pin-state lookup's own deterministic answer: the daemon's not-pinned /
    invalid-cid message. A 200 means the pin exists; transport failure,
    internal errors and malformed answers are unknown, never absence.

    r3: the Kubo API is POST-only — ``pin/ls`` over GET is answered 405
    Method Not Allowed before any pin state is read, so a GET probe can
    never terminalize anything (the r2 probe silently never fired in
    production). And the live residue shapes this row exists for —
    truncated fake CIDs like ``bafyTESTCID`` — are answered with the
    deterministic malformed-CID shape ``invalid path "<cid>": path does
    not have enough components`` rather than "not pinned": a bare-cid
    pin/ls query can only produce "invalid path" when the cid itself is
    malformed, and a malformed cid can never name a valid pin, so that
    answer is positive absence evidence too.
    """
    import requests

    try:
        resp = requests.post(
            f"{_ISLAND_IPFS_API.rstrip('/')}/api/v0/pin/ls",
            params={"arg": cid},
            timeout=30,
        )
    except requests.RequestException:
        return False
    if resp.status_code == 200:
        return False
    try:
        data = resp.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        body = str(data.get("Message") or "")
    else:
        body = resp.text or ""
    lowered = body.lower()
    return any(sig in lowered for sig in ("not pinned", "invalid cid", "unknown cid", "invalid path"))


def _load_pin_state() -> dict[str, float]:
    """Read the cid -> unpin-deadline map; missing/corrupt state is empty."""
    try:
        with open(_PIN_STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    cids = data.get("cids") if isinstance(data, dict) else None
    if not isinstance(cids, dict):
        return {}
    state: dict[str, float] = {}
    for cid, deadline in cids.items():
        try:
            state[str(cid)] = float(deadline)
        except (TypeError, ValueError):
            continue
    return state


def _save_pin_state(state: dict[str, float]) -> None:
    os.makedirs(os.path.dirname(_PIN_STATE_PATH) or ".", exist_ok=True)
    tmp = f"{_PIN_STATE_PATH}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"cids": state}, f)
    os.replace(tmp, _PIN_STATE_PATH)


async def _record_output_pin(cid: str) -> None:
    """Persist the unpin deadline for a just-pinned output (#3765).

    A state-file failure must not fail a paid job whose output already
    uploaded — the pin simply outlives this process, the pre-#3765 status
    quo, so the error is logged and swallowed."""
    async with _pin_state_lock:
        try:
            state = _load_pin_state()
            state[cid] = time.time() + _OUTPUT_PIN_TTL_S
            _save_pin_state(state)
        except OSError as e:
            logger.warning("could not record output pin %s for TTL unpin: %s", cid, e)


async def _unpin_due_outputs() -> None:
    """Unpin every recorded output whose TTL has passed; failures stay queued."""
    state = _load_pin_state()
    now = time.time()
    due = [cid for cid, deadline in state.items() if deadline <= now]
    import requests

    for cid in due:
        try:
            await asyncio.to_thread(_ipfs_unpin_cid, cid)
        except _OPS_ERRORS as e:
            # requests exceptions are OSError subclasses, so _OPS_ERRORS
            # covers them; a daemon outage must not kill the sweeper or
            # drop the cid — it retries next sweep.
            if isinstance(e, requests.HTTPError) and e.response is not None:
                # #4558 respin: the daemon answered, but the refusal itself
                # is not evidence — an internal/auth/rate-limit error says
                # nothing about pin existence. Only the pin-state probe's
                # positive absence answer may count towards the drop bound.
                if not await asyncio.to_thread(_ipfs_pin_absent_proven, cid):
                    logger.warning(
                        "IPFS unpin of expired output %s refused but pin-state probe cannot "
                        "prove absence (%s); retrying next sweep without counting",
                        cid,
                        e,
                    )
                    continue
                count = _pin_refusal_counts.get(cid, 0) + 1
                _pin_refusal_counts[cid] = count
                if count < _OUTPUT_PIN_MAX_REFUSALS:
                    logger.warning(
                        "IPFS unpin of expired output %s refused by daemon (%s/%s): %s",
                        cid,
                        count,
                        _OUTPUT_PIN_MAX_REFUSALS,
                        e,
                    )
                    continue
                logger.error(
                    "IPFS unpin of expired output %s refused %sx consecutively; dropping the record — "
                    "the pin never existed or is already gone (last refusal: %s)",
                    cid,
                    count,
                    e,
                )
                _pin_refusal_counts.pop(cid, None)
            else:
                # No answer from the daemon — pin state unknown, retry
                # without counting (#4558: only answered refusals are
                # deterministic).
                logger.warning("IPFS unpin of expired output %s failed: %s", cid, e)
                continue
        _pin_refusal_counts.pop(cid, None)
        async with _pin_state_lock:
            state = _load_pin_state()
            state.pop(cid, None)
            try:
                _save_pin_state(state)
            except OSError as e:
                logger.warning("could not persist pin-state after unpinning %s: %s", cid, e)


async def _pin_sweeper() -> None:
    """Periodically release expired output pins (#3765).

    Sweeps immediately on start so pins that came due while the service was
    down are released without waiting a full interval."""
    while True:
        try:
            await _unpin_due_outputs()
        except _OPS_ERRORS:
            logger.exception("output-pin sweep failed")
        await asyncio.sleep(_PIN_SWEEP_INTERVAL_S)


async def _spool_upload(file: UploadFile, suffix: str) -> str:
    """Stream the upload to disk, refusing to buffer more than the byte limit.

    This replaces ``tmp.write(await file.read())``, which put the entire upload in
    memory before anything had looked at it -- so peak RSS was a direct function
    of what the caller chose to send, with no ceiling anywhere in the path.
    """
    written = 0
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        while chunk := await file.read(_UPLOAD_CHUNK):
            written += len(chunk)
            if written > _MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Upload exceeds the {_MAX_UPLOAD_BYTES // (1024 * 1024)}MB limit",
                )
            # tmpfs writes are synchronous; off the event loop (#2909).
            await asyncio.to_thread(tmp.write, chunk)
        # tempfile.NamedTemporaryFile.close is sync
        tmp.close()  # ratchet: unawaited-async
    except BaseException:
        # tempfile.NamedTemporaryFile.close is sync
        # delete=False means the file outlives its handle, and its name has not
        # been returned to anyone yet -- this is the only chance to remove it.
        tmp.close()  # ratchet: unawaited-async
        os.unlink(tmp.name)
        raise
    return tmp.name


@app.get("/health")
async def health():
    """Health check endpoint"""
    error = None
    try:
        if _hw_accel_probe_needed():
            await _require_hwaccel()
    except HTTPException as exc:
        error = exc.detail
    return create_simple_health_response(
        "ffmpeg",
        status="ok" if error is None else "error",
        gpu_device=_device,
        hw_accel=_hw_accel,
        ready=error is None and bool(service_types_allowlist()),
        market_verify_url=MARKET_VERIFY_URL,
        # #4415: empty allowlist 403s every gated call — surface it here.
        shop_gate_service_types=sorted(service_types_allowlist()),
        **_hw_accel_health_fields(),
        **({"error": error} if error is not None else {}),
    )


@app.get("/capabilities")
async def capabilities():
    """List supported codecs, formats, and GPU info"""
    try:
        # Get GPU info
        gpu_info = {}
        try:
            result = await _run_cmd(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"], timeout=15)
            if result.returncode == 0:
                gpu_info = {
                    "name": result.stdout.strip().split(",")[0],
                    "memory": result.stdout.strip().split(",")[1] if "," in result.stdout else "Unknown",
                }
        except _OPS_ERRORS as exc:
            logger.debug("nvidia-smi probe failed: %s", exc)

        # Get supported encoders
        encoders = []
        try:
            result = await _run_cmd(["ffmpeg", "-encoders"], timeout=10)
            if result.returncode == 0:
                # Parse encoders (focus on hardware encoders)
                for line in result.stdout.split("\n"):
                    if "h264" in line.lower() or "hevc" in line.lower():
                        encoders.append(line.strip())
        except _OPS_ERRORS as exc:
            logger.debug("ffmpeg encoder probe failed: %s", exc)

        return {
            "gpu": gpu_info,
            "hw_accel": _hw_accel,
            "supported_encoders": encoders[:20],  # Limit to first 20
            "gpu_device": _device,
        }
    except Exception as e:
        logger.exception("Unhandled exception")

        raise HTTPException(status_code=500, detail="Internal server error") from e


async def _require_hwaccel() -> None:
    """Probe `ffmpeg -hwaccels`; 503 when the configured accelerator is absent."""
    global _active_hw_accel, _hw_accel_downgraded_at
    accel = _hw_accel
    if not accel or accel.lower() in {"none", "software", "cpu"}:
        _active_hw_accel = ""
        return
    was_downgraded = _software_fallback_downgraded()
    try:
        result = await _run_cmd(["ffmpeg", "-hwaccels"], timeout=15)
    except _OPS_ERRORS as exc:
        # #3920: probe error text can carry ffmpeg stderr — log it,
        # generic 503 (detail var keeps the 5xx-inline-fstring pin happy).
        logger.warning("Unable to check FFmpeg accelerator: %s", exc)
        if _software_fallback_allowed():
            _mark_hw_accel_downgraded(accel)
            return
        detail = f"Unable to check FFmpeg accelerator '{accel}'"
        raise HTTPException(status_code=503, detail=detail) from exc
    if result.returncode != 0:
        if _software_fallback_allowed():
            _mark_hw_accel_downgraded(accel)
            return
        detail = f"Unable to check FFmpeg accelerator '{accel}'"
        raise HTTPException(status_code=503, detail=detail)
    if accel not in {line.strip() for line in result.stdout.splitlines()}:
        if _software_fallback_allowed():
            _mark_hw_accel_downgraded(accel)
            return
        detail = f"FFmpeg accelerator '{accel}' is not available"
        raise HTTPException(status_code=503, detail=detail)
    if was_downgraded:
        logger.info("FFmpeg hardware acceleration recovered (%s)", accel)
    _hw_accel_downgraded_at = None
    _active_hw_accel = accel


def _validate_process_params(codec: str, bitrate: str, output_format: str) -> tuple[str, str, str]:
    """Validate caller-controlled fields before they reach the ffmpeg argv
    (FFMPEG-ARGV-1 #1456, FFMPEG-OUT-1 #1648); returns normalized
    (codec_key, bitrate_value, output_format_key)."""
    codec_key = codec.strip().lower()
    if not _CODEC_RE.fullmatch(codec_key):
        raise HTTPException(status_code=400, detail="codec must be a short encoder label like 'h264' or 'hevc'")
    if codec_key not in _CODEC_LABELS:
        raise HTTPException(status_code=400, detail=f"codec must be one of {sorted(_CODEC_LABELS)}")
    bitrate_value = bitrate.strip()
    if not _BITRATE_RE.fullmatch(bitrate_value):
        raise HTTPException(status_code=400, detail="bitrate must look like '5M', '2500k' or '10'")
    # Normalize to an explicit unit, then bound the rate itself.
    if not bitrate_value[-1].isalpha():
        bitrate_value = f"{bitrate_value}M"
    _num = float("".join(c for c in bitrate_value if c.isdigit() or c == "."))
    _unit = bitrate_value[-1].lower()
    # AUDIT-EDGE-FFMPEG-CODEC-BITRATE (#2916): '0' normalizes to '0M' and is
    # not > the ceiling — the ~400Mbit/s cap had a zero hole.
    if _num <= 0:
        raise HTTPException(status_code=400, detail="bitrate must be greater than zero")
    if _num * _BITRATE_UNITS[_unit] > _MAX_BITRATE_BPS:
        raise HTTPException(status_code=400, detail=f"bitrate exceeds the {_MAX_BITRATE_BPS // 1_000_000}M cap")

    # FFMPEG-OUT-1 (#1648): the format picks the muxer via the temp suffix —
    # only non-segmenting containers are accepted. Empty means the default.
    output_format_key = (output_format or "").strip().lower() or "mp4"
    if output_format_key not in _OUTPUT_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"output_format must be one of {sorted(_OUTPUT_FORMATS)}",
        )
    if _effective_hw_accel() == "cuda" and codec_key == "vp9":
        raise HTTPException(status_code=400, detail="vp9 is not supported by the CUDA encoder")
    if (output_format_key == "webm" and codec_key != "vp9") or (output_format_key == "mov" and codec_key == "vp9"):
        raise HTTPException(status_code=400, detail=f"codec '{codec_key}' is not supported in '{output_format_key}'")
    return codec_key, bitrate_value, output_format_key


def _normalize_resolution(resolution: str) -> str:
    key = resolution.strip().lower()
    if key not in _OUTPUT_SIZES and key != "original":
        raise HTTPException(status_code=400, detail="resolution must be one of 1080p, 720p, 480p or original")
    return key


def _resolve_encoder(codec_key: str) -> str:
    """Map the short codec label to an FFmpeg encoder name for the active
    hardware accelerator (nvenc/vaapi/qsv, else the CPU x264/x265 pair)."""
    accel = _effective_hw_accel()
    if accel == "cuda":
        return f"{codec_key}_nvenc"
    if accel == "vaapi":
        return f"{codec_key}_vaapi"
    if accel == "qsv":
        return f"{codec_key}_qsv"
    if codec_key == "h264":
        return "libx264"
    if codec_key == "hevc":
        return "libx265"
    if codec_key == "vp9":
        return "libvpx-vp9"
    return codec_key


def _build_ffmpeg_cmd(codec_key: str, bitrate_value: str, resolution: str, input_path: str, output_path: str) -> list[str]:
    """Assemble the ffmpeg argv: guarded untrusted input, validated encode
    params, optional resolution scale, and the #1648 output size bound."""
    encoder = _resolve_encoder(codec_key)

    # bufsize mirrors the (already validated) bitrate value and unit.
    numeric = "".join(c for c in bitrate_value if c.isdigit() or c == ".")
    unit = bitrate_value[-1].lower()
    bufsize = f"{numeric}{unit}"

    # Build FFmpeg command. Hardware-accelerated decode + encode when possible.
    cmd = ["ffmpeg"]
    accel = _effective_hw_accel()
    if accel:
        cmd.extend(["-hwaccel", accel])
    cmd.extend(
        [
            # CE-001 (#1170): the upload is untrusted and FFmpeg sniffs content, so a
            # playlist named .mp4 would otherwise fetch nested resources of its choosing.
            *ffmpeg_input_guard(),
            "-i",
            input_path,
            "-c:v",
            encoder,
            "-preset",
            "p6" if "_nvenc" in encoder else "medium",
            "-b:v",
            bitrate_value,
            "-maxrate",
            bitrate_value,
            "-bufsize",
            bufsize,
        ]
    )

    # Add resolution scaling if specified
    if resolution != "original":
        width, height = _OUTPUT_SIZES[resolution]
        cmd.extend(["-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2"])

    # -fs bounds the output file itself (#1648): bitrate is capped but
    # duration is not, so without it a long input writes an unbounded
    # file into PrivateTmp. ffmpeg stops muxing at the limit and still exits
    # 0 — the truncated artifact is caught by the input/output duration
    # comparison in process_video (#3760), not by the exit code.
    cmd.extend(["-fs", str(_MAX_OUTPUT_BYTES), "-y", output_path])
    return cmd


def _hash_file(path: str) -> str:
    """SHA-256 of a potentially large file, read in chunks so the output
    does not reintroduce the unbounded buffer the upload guard removed."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_UPLOAD_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _paid_processing_seconds(job: dict[str, Any] | None) -> float | None:
    """Seconds of processing the job's escrow covers at the offer's price.

    #4401: ``/process`` read none of ``escrow_amount``/``unit_price``/
    ``price_unit`` from the verified job, so a minimum-escrow job could run
    an hour of GPU work — settlement clamps the bill to the lock and the
    provider eats the difference. The market verify response carries the
    locked amount and the offer's unit price (the same numbers settlement
    clamps to), so the service can refuse input whose processing estimate
    exceeds what was paid *before* spawning ffmpeg.

    ``per_processing_hour`` is the ONLY duration-metered ffmpeg unit —
    ``metered_actual_cost`` and the buyer CLI both bill every other
    ``price_unit`` as the flat offer price regardless of runtime, so there
    is no underbilling vector to bound for them (same scoping as whisper
    #4385). Returns None when the job cannot price processing per hour or
    the fields are absent — older market builds keep the previous
    behaviour.
    """
    job = job or {}
    if job.get("price_unit") != "per_processing_hour":
        return None
    try:
        lock = Decimal(str(job.get("escrow_amount")))
        price = Decimal(str(job.get("unit_price")))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not lock.is_finite() or not price.is_finite() or lock <= 0 or price <= 0:
        return None
    return float(lock / price) * 3600


def _refuse_unpaid_work(job: dict[str, Any] | None, input_duration: float | None) -> None:
    """402 when the probed input's processing estimate exceeds the lock (#4401).

    The container duration — not a buyer-written field — is the estimate; an
    unprobeable input (None) skips the bound like the #3760 truncation check.
    """
    paid_seconds = _paid_processing_seconds(job)
    if paid_seconds is not None and input_duration is not None and input_duration > paid_seconds:
        raise HTTPException(
            status_code=402,
            detail=(f"input is {input_duration / 3600:.2f} processing hours; the job escrow covers {paid_seconds / 3600:.2f}"),
        )


def _check_output_truncation(input_duration: float | None, output_duration: float) -> None:
    """#3760: -fs stops muxing at the cap and ffmpeg still exits 0, so a
    truncated transcode is only visible by comparing the probed input
    duration against the validated output's. An unprobeable input (None)
    skips the check rather than failing media ffprobe cannot read."""
    if input_duration is not None and output_duration < input_duration - max(1.0, input_duration * 0.05):
        raise HTTPException(status_code=500, detail="ffmpeg output truncated at the output size cap")


_DISCONNECT_POLL_SEC = float(os.getenv("FFMPEG_DISCONNECT_POLL_SEC", "1.0"))


async def _disconnect_watcher(request: Request) -> None:
    """Return once the HTTP client is gone; park forever otherwise (#3761).

    Requests without ``is_disconnected`` (direct test doubles) get the
    never-returning branch — the watcher is always cancelled by the caller.
    """
    is_disconnected = getattr(request, "is_disconnected", None)
    if is_disconnected is None:
        await asyncio.Event().wait()
        return
    while True:
        await asyncio.sleep(_DISCONNECT_POLL_SEC)
        if await is_disconnected():
            return


def _watcher_saw_disconnect(watcher: asyncio.Task[None]) -> bool:
    """True only when the watcher finished cleanly — a watcher that died on
    a broken disconnect probe must not be mistaken for a gone client."""
    return watcher.done() and not watcher.cancelled() and watcher.exception() is None


def _raise_if_client_gone(watcher: asyncio.Task[None]) -> None:
    """499 when the disconnect watcher saw the client leave (#3761)."""
    if _watcher_saw_disconnect(watcher):
        raise HTTPException(status_code=499, detail="client disconnected")


async def _run_ffmpeg_with_disconnect_watch(cmd: list[str], output_path: str, watcher: asyncio.Task[None]) -> float:
    """#3761: run the transcode raced against the disconnect watcher. On
    disconnect the task is cancelled — _run_cmd kills the child — and the
    job fails 499 instead of billing a response nobody receives."""
    ffmpeg_task = asyncio.ensure_future(_execute_ffmpeg(cmd, output_path))
    done, _pending = await asyncio.wait({ffmpeg_task, watcher}, return_when=asyncio.FIRST_COMPLETED)
    if ffmpeg_task in done:
        return ffmpeg_task.result()
    if _watcher_saw_disconnect(watcher):
        ffmpeg_task.cancel()
        with suppress(asyncio.CancelledError):
            await ffmpeg_task
        raise HTTPException(status_code=499, detail="client disconnected")
    # The disconnect probe is unusable on this request — finish normally.
    return await ffmpeg_task


async def _execute_ffmpeg(cmd: list[str], output_path: str) -> float:
    """Run the transcode and validate the artifact.

    A non-zero exit conflates undecodable client media with encoder/hardware
    faults — there is no typed decode-error family like whisper's PyAV surface
    to split them on, so this stays a 500. What must not stay silent is the
    cause: stderr is the only diagnostic a failed paid transcode leaves
    (#2320). The old logger.exception() ran outside an except block and logged
    "NoneType: None". _validate_output's deliberate 500s (exit-0-but-bad-
    artifact anomalies) warn-log their detail before re-raising. Returns the
    validated output duration in seconds (#3760)."""
    process = await _run_cmd(cmd, timeout=3600)  # 1 hour timeout
    if process.returncode != 0:
        stderr_tail = (process.stderr or "").strip()[-1000:]
        logger.error("ffmpeg exited %s: %s", process.returncode, stderr_tail or "<no stderr>")
        raise HTTPException(status_code=500, detail="Internal server error")
    try:
        return await _validate_output(output_path)
    except HTTPException as exc:
        logger.warning("ffmpeg output validation failed: %s", exc.detail)
        raise


class _PaidUploadRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def admit(request: Request):
            global _inflight
            request.state.verified_job = await require_job_access(request)
            if _inflight >= _MAX_CONCURRENT:
                raise HTTPException(status_code=503, detail="FFmpeg service busy; retry later")
            # None when the probe never ran (embedded/test use without the
            # lifespan): the body-level live probe (#3764) is the authoritative
            # gate, so only a positively-probed startup failure rejects here.
            error = getattr(request.app.state, "accelerator_error", None)
            if error is not None:
                raise HTTPException(status_code=503, detail=error)
            # Sticky software downgrade from a transient startup miss (#5302):
            # re-probe before admitting paid work; stable hardware skips (#3762).
            if _hw_accel_probe_needed():
                await _require_hwaccel()
            request.state.accelerator_admitted = True
            # Reserve before FastAPI reads the form, and release even on malformed input.
            _inflight += 1
            try:
                return await handle(request)
            finally:
                _inflight -= 1

        return admit


async def _verified_job(request: Request) -> dict[str, Any]:
    return request.state.verified_job


_paid_uploads = APIRouter(route_class=_PaidUploadRoute)


@_paid_uploads.post("/process")
async def process_video(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    output_format: str = Form(default="mp4"),
    codec: str = Form(default="h264"),
    resolution: str = Form(default="1080p"),
    bitrate: str = Form(default="5M"),
    job: Annotated[dict[str, Any] | None, Depends(_verified_job)] = None,
):
    """Process video with GPU acceleration"""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    codec_key, bitrate_value, output_format_key = _validate_process_params(codec, bitrate, output_format)
    resolution_key = _normalize_resolution(resolution)

    # One in-flight call per paid job (#3759): a second /process on the same
    # job token is refused until the first completes. Body-level so direct
    # invocations are guarded too; the route-class admission (#3762) owns
    # auth, the accelerator gate and the concurrency slot before the body
    # is even parsed.
    # Live accelerator probe (#3764) for invocations that bypassed the
    # route-class admission — direct/embedded calls get the same gate health
    # probes, so readiness and admission agree. Requests that came through
    # admit() were already accelerator-gated there; re-probing per request
    # is exactly the cost #3762 removed, so they skip this probe.
    if not getattr(getattr(request, "state", None), "accelerator_admitted", False):
        await _require_hwaccel()

    job_id = (job or {}).get("job_id")
    _claim_job_slot(job_id)

    # Create temporary files. The upload is spooled, never buffered whole --
    # see _spool_upload for why. Both suffixes go through _safe_suffix: the
    # caller controls output_format as much as the filename, and a "/" in
    # either lands in the temp path the kernel resolves.
    input_path: str | None = None
    output_path: str | None = None
    try:
        input_path = await _spool_upload(file, _safe_suffix(file.filename))
        output_suffix = _safe_suffix(f"out.{output_format_key}")
        with tempfile.NamedTemporaryFile(suffix=output_suffix, delete=False) as output_tmp:
            output_path = output_tmp.name
    except BaseException:
        # Setup failed after (or during) spooling — do not orphan the upload.
        if input_path is not None and os.path.exists(input_path):
            os.unlink(input_path)
        _release_job_slot(job_id)
        raise

    # #3761: watch for the client going away for the whole job — a gone buyer
    # must not keep the concurrency slot, upload the output, or settle
    # billing for a response nobody receives. Created before the main try so
    # the finally below always owns its cancellation.
    watcher = asyncio.ensure_future(_disconnect_watcher(request))

    try:
        t_start = time.time()

        cmd = _build_ffmpeg_cmd(codec_key, bitrate_value, resolution_key, input_path, output_path)

        input_duration = await _media_duration(input_path)
        _refuse_unpaid_work(job, input_duration)

        # Run FFmpeg raced against the disconnect watcher (#3761).
        output_duration = await _run_ffmpeg_with_disconnect_watch(cmd, output_path, watcher)
        _check_output_truncation(input_duration, output_duration)

        elapsed = round(time.time() - t_start, 2)

        # SHA-256 over up to the output cap is synchronous; keep it off the loop (#2909).
        file_hash = await asyncio.to_thread(_hash_file, output_path)

        # Get file size
        file_size = os.path.getsize(output_path)

        # #3761: a client that left during the transcode/hash gets no output
        # upload and — critically — no billing report.
        _raise_if_client_gone(watcher)

        # Deliver via the island IPFS like the other exec handlers (#799,
        # ruling 1A): the caller gets the CID and the local file is deleted in
        # the finally below instead of leaking in the unit's tmpfs.
        try:
            # The IPFS filename gets the same sanitized extension the temp
            # output used — output_format is caller-controlled (#1456).
            output_cid = await asyncio.to_thread(_ipfs_add_file, output_path, f"output{output_suffix}")
        except Exception as e:
            logger.error("IPFS upload of ffmpeg output failed: %s", e)
            raise HTTPException(status_code=502, detail="output upload to IPFS failed") from e

        # #3761: last gate before the money moves — the client may have left
        # during the IPFS upload; a gone buyer is never billed.
        _raise_if_client_gone(watcher)

        # Retention bookkeeping (#3765): the pin above is permanent until the
        # sweeper releases it — record the deadline now so a restart cannot
        # strand it. Never fails the paid job; _record_output_pin logs.
        await _record_output_pin(output_cid)

        # #3759: six decimals — a real transcode must never report a literal
        # 0 hours to settlement; 4 decimals rounded sub-0.36s work to zero.
        processing_time_hours = round(elapsed / 3600, 6)
        # #2365: attest the billed usage to the market service before
        # answering — settlement prices the escrow from this report, which
        # the provider wallet signs (provider_address comes from the
        # verified job record, never request headers). Never raises; a
        # missed report degrades to full-lock settlement.
        await report_request_billing(
            request,
            {"processing_time_hours": processing_time_hours},
            provider_address=(job or {}).get("provider_address"),
        )

        return JSONResponse(
            {
                "status": "completed",
                "output_cid": output_cid,
                "file_size_bytes": file_size,
                "processing_time_seconds": elapsed,
                "processing_time_hours": processing_time_hours,
                "codec": codec_key,
                "resolution": resolution_key,
                "bitrate": bitrate_value,
                "result_hash": file_hash,
                "gpu_device": _device,
                "hw_accel": _hw_accel,
            }
        )

    except HTTPException:
        # Deliberate answers (the 500 output-validation and 502 IPFS-upload
        # failures carry a detail) are already specific — the 502 path logs
        # itself; do not double-log.
        raise
    except Exception:
        # A genuine service fault — subprocess spawn failure, the 3600s
        # timeout kill, an unexpected error — stays a 500 but must leave a
        # trace: uvicorn ran at log_level="critical" and paid-job failures
        # were completely silent (#2320).
        logger.exception("ffmpeg transcode failed")
        raise
    finally:
        # Cleanup input and output files — the output is delivered through
        # IPFS, keeping it local was the #799 tmpfs leak. The disconnect
        # watcher is released here (#3761), the per-job slot below (#3759);
        # the concurrency slot is owned by the route-class admission (#3762).
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher
        for _p in (input_path, output_path):
            if _p is not None and os.path.exists(_p):
                os.unlink(_p)
        _release_job_slot(job_id)


app.include_router(_paid_uploads)


if __name__ == "__main__":
    import os

    # Standardized environment variable naming: SERVICE_BIND_HOST and SERVICE_BIND_PORT
    # code default only; the effective bind is pinned per host in the systemd unit. the containers run no firewall of their own, so a bind-all default is reachable by every other container on the bridge; accepted deviation tracked in docs/deployment/NETWORK_POLICY.md, not a safe fallback
    host = os.getenv("FFMPEG_BIND_HOST", "0.0.0.0")
    port = int(os.getenv("FFMPEG_BIND_PORT", os.getenv("FFMPEG_PORT", "8230")))

    # log_level="critical" made every handler traceback invisible — paid-job
    # failures left no journal trace at all (#2320, the same gap #2319 fixed
    # in whisper). "info" surfaces uvicorn.error tracebacks without
    # per-request noise; access_log stays off because /health and
    # /capabilities polling would flood the journal.
    uvicorn.run(app, host=host, port=port, log_level="info", access_log=False, log_config=None)
