"""AITBC Whisper Transcription Service.

Minimal FastAPI service wrapping faster-whisper for the software market.
Port: 8110 (WHISPER_BIND_PORT).
"""

from typing import Annotated, Any

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager

import uvicorn  # noqa: E402
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from aitbc.aitbc_logging import configure_logging, get_logger  # noqa: E402
from aitbc.health_checks import create_simple_health_response  # noqa: E402
from aitbc.media_guard import pyav_open_options  # noqa: E402
from aitbc.middleware import register_request_validation_error_handler  # noqa: E402
from aitbc.shop_gate import (  # noqa: E402
    MARKET_VERIFY_URL,
    report_request_billing,
    require_job_access,
    service_types_allowlist,
)

configure_logging(level="INFO", service_name="whisper", to_file=True)
logger = get_logger(__name__)

_model = None
_model_name = os.getenv("WHISPER_MODEL", "base")
_device = os.getenv("WHISPER_DEVICE", "cuda")
_compute_type = os.getenv("WHISPER_COMPUTE_TYPE", "float16")
# #3772: pin the HF snapshot revision — snapshot_download otherwise tracks
# the repo's moving HEAD. The built-in pin covers faster-whisper-base (the
# deployed model); a different WHISPER_MODEL resolves to its own repo, so
# the operator must set WHISPER_MODEL_REVISION to a commit of THAT repo.
# WHISPER_MODEL_REVISION="" is not a way to unpin — set a commit explicitly.
_MODEL_REVISION_DEFAULT = "ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66"  # Systran/faster-whisper-base
_model_revision = os.getenv("WHISPER_MODEL_REVISION") or (_MODEL_REVISION_DEFAULT if _model_name == "base" else None)

# Request limits. Transcription cost is a direct function of audio length --
# roughly 1G of transient allocation per ten minutes of it -- so these bound what
# a single caller can make the service allocate. They are deliberately coupled to
# the unit's MemoryMax: about 730M of the shipped 3G cap is the resident model,
# which leaves room for roughly fifteen minutes of audio before the MemoryHigh
# throttling band. Raise MemoryMax and these together, or neither.
_MAX_UPLOAD_BYTES = int(os.getenv("WHISPER_MAX_UPLOAD_MB", "100")) * 1024 * 1024
_MAX_AUDIO_SECONDS = float(os.getenv("WHISPER_MAX_AUDIO_MINUTES", "15")) * 60
# AUDIT-WH-DURATION-CAP-TRUSTS-CONTAINER-HEADER-1 (#3766): the header probe
# only refuses early — a container whose Duration element lies (a plain
# unchecksummed float in Matroska/WebM) used to decode whole: unbounded PCM
# in memory and an attested duration the settlement then clamped to the
# buyer-sized lock. The decode itself is now bounded: the resampler output
# is 16 kHz mono float32, so the cap is a sample count.
_MAX_AUDIO_SAMPLES = int(_MAX_AUDIO_SECONDS * 16000)
_WHISPER_SAMPLE_RATE = 16000
# Matches the bound coordinator-api already declares on WhisperRequest.beam_size
# (ge=1, le=10). That contract existed; this service simply never enforced it.
_MAX_BEAM_SIZE = int(os.getenv("WHISPER_MAX_BEAM_SIZE", "10"))
# WHISPER-BLOCK-1 (#1422): faster-whisper's transcribe() is a synchronous
# CPU/GPU-bound call — running it on the event loop stalls /health and every
# other request for the whole decode, and unbounded concurrent jobs can each
# allocate ~1G of transient memory per 10 minutes of audio. Two near-cap jobs
# plus the ~730M resident model already exceed the unit's MemoryMax=3G, so the
# default admits exactly one transcription at a time; raise it only together
# with MemoryMax.
# #2318 trade-off, recorded deliberately: with the bound at 1, two parallel
# paid transcribe jobs 503-busy each other ("Transcription service busy;
# retry later") instead of running concurrently. That serialization is the
# point — slots serialize on the model and each extra concurrent decode adds
# ~1G of transient allocation per 10 minutes of audio, so raising the bound
# without raising MemoryMax just moves the failure from a clean 503 to a
# cgroup OOM kill. The client-visible cost is queueing, not correctness.
_MAX_CONCURRENT = int(os.getenv("WHISPER_MAX_CONCURRENT", "1"))
# Plain counter, not asyncio.Semaphore: the check-and-increment below has no
# await between it and the increment, so it is atomic on the event loop, and
# it survives loop restarts/test harnesses that a loop-bound primitive would
# not (#1422).
_inflight = 0
# faster-whisper language tags look like "en" or "zh"; anything else is a 400,
# not an unhandled decode error.
_LANGUAGE_RE = re.compile(r"^[a-zA-Z]{2,3}(-[a-zA-Z]{2,8})?$")
_UPLOAD_CHUNK = 1024 * 1024
# MEDIA-UPLOAD-1 (#1671): wall-clock bound on one transcription. _MAX_CONCURRENT
# defaults to 1, so a pathological decode used to wedge the service until
# restart; the timeout answers 504 instead. The to_thread worker cannot be
# killed mid-decode — the slot frees for the next request while the orphan
# finishes in the background (same limitation noted for asyncio.to_thread in
# ffmpeg's _run_cmd comment).
# WHISPER-GONE-CALLER-1 (#3767): 3600s let a decode run far past every
# caller's own timeout — miner 180s, CLI 300s, A2A executor 600s, node2
# nginx proxy_read_timeout 600s — so work finished for callers that had
# already given up. 600s is the outermost bound in that chain; earlier
# give-ups are handled by the disconnect check before billing.
_TRANSCRIBE_TIMEOUT_SECONDS = float(os.getenv("WHISPER_TRANSCRIBE_TIMEOUT_SECONDS", "600"))
# #4514: CUDA device visibility after a host/boot restart is racy — the incus
# unix-char devices arrive with the container but the shared host driver may
# still be reinitializing when the service first starts. nvidia-persistenced
# cannot manage persistence inside an unprivileged container at all (it is
# deliberately masked fleet-wide), so there is no device guarantee to order
# against. The service therefore retries a CUDA-absence-shaped startup
# failure instead of hard-failing once: the window default covers slow host
# boots, the failure surfaces only after it expires. Errors that are not
# device-absence (bad model revision, incompatible library) never retry.
_CUDA_STARTUP_RETRY_WINDOW = float(os.getenv("WHISPER_CUDA_STARTUP_RETRY_SECONDS", "900"))
_CUDA_STARTUP_RETRY_INTERVAL = float(os.getenv("WHISPER_CUDA_STARTUP_RETRY_INTERVAL_SECONDS", "15"))
# The whole request body, not just the file part: multipart adds boundaries and
# the other form fields on top, so the header check needs slack the per-file
# limit does not.
_MAX_BODY_BYTES = _MAX_UPLOAD_BYTES + _UPLOAD_CHUNK
# Disk floor checked before spooling (#1612): the upload must fit on the
# temp filesystem with headroom for decode scratch. Default 512MB covers the
# 100MB upload cap; tune with WHISPER_MIN_FREE_MB together with
# WHISPER_MAX_UPLOAD_MB.
_MIN_FREE_BYTES = int(os.getenv("WHISPER_MIN_FREE_MB", "512")) * 1024 * 1024


def _ensure_temp_disk_space() -> None:
    """Refuse the job when the temp filesystem cannot hold the upload."""
    free = shutil.disk_usage(tempfile.gettempdir()).free
    if free < _MIN_FREE_BYTES:
        logger.warning("temp disk too small for transcription: %dMB free", free // (1024 * 1024))
        raise HTTPException(status_code=503, detail="Insufficient disk space for transcription")


_CUDA_ABSENCE_MARKERS = (
    "no cuda-capable device",
    "cuda_error_no_device",
    "cudadevicenotfound",
)


def _is_cuda_absence(exc: BaseException) -> bool:
    """True for the transient device-invisibility failure shapes (#4514).

    Deliberately narrow: a genuine configuration defect (incompatible
    library, missing model revision) must surface immediately, not burn
    the retry window.
    """
    text = str(exc).lower()
    return any(marker in text for marker in _CUDA_ABSENCE_MARKERS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _model
    import av

    # faster-whisper 1.2.1 calls ``av.open(metadata_errors=...)``, kwargs PyAV 19
    # removed (#2319) — every transcription then dies with TypeError. Whisper's
    # deps are installed ad-hoc (no requirements file to pin), so refuse to start
    # on an incompatible av instead of serving silent 500s.
    if int(av.__version__.split(".", 1)[0]) >= 19:
        raise RuntimeError(
            f"PyAV {av.__version__} is incompatible with faster-whisper 1.2.1 "
            "(av.open kwargs removed in v19); install 'av<19' in the service venv"
        )
    from faster_whisper import WhisperModel  # type: ignore[import-untyped]

    logger.info(f"Loading Whisper model '{_model_name}' on {_device} ({_compute_type})...")
    # #4514: retry only the transient CUDA-absence shape, bounded by the
    # window; everything else fails startup immediately as before.
    deadline = time.monotonic() + _CUDA_STARTUP_RETRY_WINDOW
    while True:
        try:
            _model = WhisperModel(_model_name, device=_device, compute_type=_compute_type, revision=_model_revision)
            break
        except RuntimeError as exc:
            if _device != "cuda" or not _is_cuda_absence(exc) or time.monotonic() >= deadline:
                raise
            logger.warning(
                "CUDA device not visible yet (%s) — retrying in %ds (window %ds, #4514)",
                exc,
                _CUDA_STARTUP_RETRY_INTERVAL,
                _CUDA_STARTUP_RETRY_WINDOW,
            )
            await asyncio.sleep(_CUDA_STARTUP_RETRY_INTERVAL)
    logger.info("Whisper model ready.")
    yield
    _model = None


app = FastAPI(title="AITBC Whisper Service", version="1.0.0", lifespan=lifespan)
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


@app.middleware("http")
async def _gate_transcribe_pre_body(request: Request, call_next):
    """WHISPER-UPLOAD-PREAUTH-1 (#3770): run every /transcribe check that does
    not need the body — paid-job auth, busy slot, temp-disk floor — before
    ``request.form()`` spools the multipart upload to tmpfs.

    FastAPI resolves the endpoint's ``UploadFile``/``Form`` params by
    awaiting ``request.form()``, which consumes the entire body to disk
    during dependency solving — so the endpoint's own "refuse before
    spooling" checks only ran after the bytes were already written, and an
    unauthenticated caller could still fill tmpfs. Middleware is the only
    layer that sees the request early enough. The verified job is handed
    to the endpoint via ``request.state`` so the market token is verified
    once, not twice. Registered after ``_reject_oversized_body`` so it is
    the outermost layer (Starlette wraps last-registered first): an
    unauthenticated caller gets 401 before any size handling.
    """
    if request.method != "POST" or request.url.path != "/transcribe":
        return await call_next(request)
    try:
        request.state.whisper_job = await require_job_access(request)
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    if _inflight >= _MAX_CONCURRENT:
        return JSONResponse(status_code=503, content={"detail": "Transcription service busy; retry later"})
    try:
        _ensure_temp_disk_space()
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    return await call_next(request)


@app.get("/health")
async def health():
    return create_simple_health_response(
        "whisper",
        status="ok",
        model=_model_name,
        device=_device,
        ready=_model is not None and bool(service_types_allowlist()),
        # Effective paid-job verify target (#2318) — surfaces a misconfigured
        # shop node that would otherwise only fail on the first gated call.
        market_verify_url=MARKET_VERIFY_URL,
        # #4415: the service-type allowlist — empty means every gated call
        # 403s, so /health must not report ready.
        shop_gate_service_types=sorted(service_types_allowlist()),
    )


@app.get("/models")
async def list_models():
    # #3771: this service loads exactly one model (WHISPER_MODEL) — the old
    # static catalog advertised five models the instance cannot serve, and
    # disagreed with /health's ready flag. Report only what is loaded.
    return {
        "models": [
            {
                "name": _model_name,
                "device": _device,
                "loaded": _model is not None,
                "ready": _model is not None,
            }
        ],
        "loaded": _model_name,
    }


def _safe_suffix(filename: str | None) -> str:
    """Bound the caller-supplied extension before it becomes part of a filename.

    Not a traversal guard -- splitext() only returns text after the last dot of
    the last path segment, so the result can never contain a separator. This is
    about a multi-kilobyte "extension" turning into ENAMETOOLONG, and about the
    temp name staying something a human can recognise in a directory listing.
    """
    ext = os.path.splitext(filename or "")[1]
    if not ext or len(ext) > 10 or not ext[1:].isalnum():
        return ".wav"
    return ext.lower()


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
        # tempfile close is synchronous
        tmp.close()  # ratchet: unawaited-async
    except BaseException:
        # tempfile close is synchronous
        # delete=False means the file outlives its handle, and its name has not
        # been returned to anyone yet -- this is the only chance to remove it.
        tmp.close()  # ratchet: unawaited-async
        os.unlink(tmp.name)
        raise
    return tmp.name


def _probe_duration(path: str) -> float | None:
    """Container duration read from the header, without decoding anything.

    ``av`` is faster-whisper's own decoder -- ``faster_whisper.audio.decode_audio``
    opens the file with it -- so this adds no dependency and asks the same parser
    that will later do the real work. Reading the header is the whole point:
    ``WhisperModel.transcribe()`` decodes the entire clip into memory before it
    reports ``info.duration``, far too late to refuse the job on those grounds.

    The open carries the CE-001 (#1170) input guard, so a playlist or script that
    FFmpeg would sniff out of an innocently named upload is refused here instead of
    being followed to nested resources. It raises for anything the guard or the
    parser rejects; callers decide what that means.

    Returns None when neither the container nor ffprobe can say — the byte
    limit is what covers that residual case.
    """
    import av

    with av.open(path, options=pyav_open_options()) as container:
        # A container can open fine and still carry no audio track at all —
        # e.g. a web page FFmpeg's text/subtitle demuxers sniff as content.
        # faster-whisper would fail on it later with an unexplained error, so
        # refuse it here where the 415 names the real problem (#2319).
        if not container.streams.audio:
            raise ValueError("media container has no audio stream")
        if container.duration is not None:
            return container.duration / av.time_base
    # WHISPER-DURATION-1 (#1653): streamed/raw containers legitimately carry
    # no container.duration, which left the duration cap wide open — a 100MB
    # low-bitrate stream decodes to hours of PCM. ffprobe reads the same
    # header through a different demuxer path and reports format.duration
    # for files av cannot; it ships with the ffmpeg service tier.
    return _ffprobe_duration(path)


def _ffprobe_duration(path: str) -> float | None:
    """``ffprobe`` format.duration fallback for duration-less containers.

    Returns seconds, or None when ffprobe is absent, fails, or reports no
    duration — callers treat None exactly like the PyAV miss.
    """
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    try:
        seconds = float(raw)
    except ValueError:
        return None
    # ffprobe prints N/A for streams with no derivable duration.
    return seconds if seconds > 0 else None


def _language_codes() -> frozenset[str]:
    """faster-whisper's accepted language codes, resolved lazily — the package
    is a runtime dep of the service, not of this module's import (#3768)."""
    try:
        from faster_whisper.tokenizer import _LANGUAGE_CODES
    except (ImportError, AttributeError):
        return frozenset()
    return frozenset(_LANGUAGE_CODES)


def _av_ffmpeg_error() -> tuple[type[BaseException], ...]:
    """PyAV's failure type, resolved lazily — ``av`` is an optional runtime dep
    that ships with faster-whisper rather than with the service's declared deps."""
    try:
        import av

        return (av.error.FFmpegError,)
    except (ImportError, AttributeError):
        return ()


def _probe_errors() -> tuple[type[BaseException], ...]:
    """Failure surface of ``_probe_duration``: the container parser's own
    errors plus the OS/data-shape errors a header probe can raise."""
    return _av_ffmpeg_error() + (ImportError, OSError, ValueError, TypeError, AttributeError, ArithmeticError)


def _decode_errors() -> tuple[type[BaseException], ...]:
    """Failure surface of the decode/transcribe worker for a *client-caused*
    failure (#2319): the same PyAV parser family as ``_probe_errors`` plus the
    numpy shape errors a zero-frame decode produces.

    Deliberately narrower than ``_probe_errors``: OSError/ImportError/
    AttributeError and the model backend's own errors signal server-side
    faults, and those must stay 500s — logged, not relabelled as bad input.
    """
    return _av_ffmpeg_error() + (ValueError, TypeError)


def _audio_seconds(path: str) -> float | None:
    """``_probe_duration`` that answers None for something it cannot read."""
    try:
        return _probe_duration(path)
    except _probe_errors():
        # Diagnosing the format is not this function's job; see _probe_duration.
        return None


class _AudioTooLongError(Exception):
    """Decoded PCM exceeded ``_MAX_AUDIO_SECONDS`` — mapped to 413.

    Deliberately not a ``ValueError``: ``_decode_errors`` would relabel it
    a generic 400 'Undecodable audio' and hide the real refusal.
    """


class _PaidAllowanceExceeded(Exception):
    """Decoded audio exceeds what the job's escrow covers — mapped to 402."""


def _decode_audio_guarded(path: str):
    """Decode the upload to 16 kHz mono float32 PCM under the media guard.

    AUDIT-EDGE-WHISPER-DECODE-NO-GUARD (#2803): faster-whisper's
    ``decode_audio`` opens the file with a bare ``av.open`` — no protocol/
    format whitelist — so a whitelisted container carrying nested resource
    references (MOV/MP4 dref, demuxer-followed sub-files) passed the probe
    then decoded unguarded: blind SSRF / local-file read on a paid job.
    ``WhisperModel.transcribe`` accepts a numpy array and skips its own
    decode entirely, so we decode here through ``pyav_open_options()`` —
    the same guard the probe uses — and hand the model PCM.
    """
    import av
    import numpy as np

    chunks: list[Any] = []
    total_samples = 0
    with av.open(path, options=pyav_open_options()) as container:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None:
            raise ValueError("container has no audio stream")
        resampler = av.AudioResampler(format="fltp", layout="mono", rate=_WHISPER_SAMPLE_RATE)

        def _drain(resampled_frames: Any) -> None:
            nonlocal total_samples
            for resampled in resampled_frames:
                chunk = resampled.to_ndarray().reshape(-1)
                total_samples += chunk.size
                if total_samples > _MAX_AUDIO_SAMPLES:
                    raise _AudioTooLongError(f"decoded audio exceeds the {_MAX_AUDIO_SECONDS / 60:.0f} minute limit")
                chunks.append(chunk)

        for frame in container.decode(stream):
            _drain(resampler.resample(frame))
        _drain(resampler.resample(None))
    if not chunks:
        raise ValueError("container decoded to zero audio frames")
    return np.concatenate(chunks).astype(np.float32)


def _paid_audio_seconds(job: dict[str, Any] | None) -> float | None:
    """Seconds of audio the job's escrow covers at the offer's audio-minute price.

    #3766: the CLI sizes the escrow from the container's *declared* duration,
    which the buyer controls — a WebM whose header says 60 s locks ~1 minute
    while decoding 30. The market verify response now carries the locked
    amount and the offer's unit price, so the service can refuse decoded
    audio that costs more than was paid *before* running the model. Returns
    None when the job cannot price audio per minute or the fields are
    absent — older market builds simply keep the previous behaviour.

    #4385: ``per_audio_min`` is the ONLY duration-metered whisper unit —
    market ``metered_actual_cost`` and the buyer CLI both bill every other
    ``price_unit`` as the flat offer price regardless of decoded length, so
    there is no underbilling vector to bound for them. Refusing those jobs
    would break legitimate flat-price offers; the bound stays scoped to the
    one unit where decoded seconds can exceed what was paid.
    """
    job = job or {}
    if job.get("price_unit") != "per_audio_min":
        return None
    try:
        from decimal import Decimal, InvalidOperation

        lock = Decimal(str(job.get("escrow_amount")))
        price = Decimal(str(job.get("unit_price")))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not lock.is_finite() or not price.is_finite() or lock <= 0 or price <= 0:
        return None
    return float(lock / price) * 60


class _UndecodableMedia(Exception):
    """Decode-step failure sentinel (#3768): only errors raised while turning
    the upload into PCM may answer 400 "Undecodable audio". A ValueError or
    TypeError from the model backend — e.g. a language tag the regex admits
    but faster-whisper rejects — is a server-side fault and must stay a 500."""


def _transcribe_sync(path: str, language: str | None, task: str, beam_size: int, paid_seconds: float | None = None) -> dict:
    """Decode under the guard, run the blocking model call, drain segments.

    Everything in here is synchronous and CPU/GPU-bound; callers must run it
    via ``asyncio.to_thread`` so the event loop stays responsive (#1422).
    """
    try:
        audio = _decode_audio_guarded(path)
    except _decode_errors() as exc:
        raise _UndecodableMedia(str(exc)) from exc
    # Tests stub the decode with non-ndarray sentinels; the real path always
    # returns a 1-D float32 array, so an unmeasurable shape simply skips the
    # paid-allowance comparison rather than breaking the caller.
    shape = getattr(audio, "shape", None)
    real_seconds = shape[0] / _WHISPER_SAMPLE_RATE if shape else 0.0
    if paid_seconds is not None and real_seconds > paid_seconds:
        # #3766: the decoded length — not the buyer-written header — decides
        # whether the escrow covers this job. Refuse before the model runs.
        raise _PaidAllowanceExceeded(
            f"decoded audio is {real_seconds / 60:.1f} minutes; the job escrow covers {paid_seconds / 60:.1f}"
        )
    segments, info = _model.transcribe(
        audio,
        beam_size=beam_size,
        language=language,
        task=task,
    )
    segment_list = []
    full_text = []
    for seg in segments:
        segment_list.append(
            {
                "start": round(seg.start, 2),
                "end": round(seg.end, 2),
                "text": seg.text.strip(),
            }
        )
        full_text.append(seg.text.strip())
    return {
        "segment_list": segment_list,
        "full_text": full_text,
        "language": info.language,
        "language_probability": round(info.language_probability, 3),
        "duration": round(info.duration, 2),
    }


async def _transcribe_job(
    tmp_path: str, language: str | None, task: str, beam_size: int, job: dict[str, Any] | None = None
) -> dict:
    """Probe, decode and clean up — owning ``tmp_path`` and the ``_inflight``
    slot for the whole worker-thread lifetime.

    WHISPER-CANCEL-SLOT-1 (#1688): this used to run inline in the request
    handler whose ``finally`` unlinked the temp file and released the slot on
    *request* cancellation. ``asyncio.to_thread`` cannot kill an already
    running worker, so a cancelled request freed the slot while faster-whisper
    was still decoding — a second request could then start a concurrent decode
    and defeat the ``_MAX_CONCURRENT`` bound the MemoryMax sizing depends on.
    Owning the cleanup here means the slot stays held until the thread
    actually returns or raises, however the awaiting request ends.
    """
    global _inflight
    try:
        try:
            # _ffprobe_duration runs subprocess.run(timeout=15) synchronously;
            # with _MAX_CONCURRENT=1 a buyer cycling duration-less uploads
            # would pin the loop — keep it off (#2909).
            seconds = await asyncio.to_thread(_probe_duration, tmp_path)
        except _probe_errors():
            # Unreadable, or not one of the plain audio/video containers media_guard
            # allows. faster-whisper would open the same file with no guard at all,
            # so it never gets to see it (CE-001, #1170).
            logger.info("refusing unprobeable media container", exc_info=True)
            raise HTTPException(status_code=415, detail="Unsupported or unreadable media container") from None
        if seconds is None:
            # AUDIT-EDGE-WHISPER-DECODE-UNBOUNDED (#2806): a container that
            # opens but reports no duration — and ffprobe absent or equally
            # silent — used to decode for hours inside to_thread, which
            # cannot be killed; the 3600s wait_for only abandoned the await
            # while _inflight stayed held, wedging the single-slot service.
            # Fail closed: an unmeasurable container is refused, not decoded.
            logger.info("refusing media container with undeterminable duration")
            raise HTTPException(status_code=415, detail="Cannot determine media duration")
        if seconds > _MAX_AUDIO_SECONDS:
            raise HTTPException(
                status_code=413,
                detail=(f"Audio is {seconds / 60:.1f} minutes; the limit is {_MAX_AUDIO_SECONDS / 60:.0f} minutes"),
            )
        try:
            return await asyncio.to_thread(_transcribe_sync, tmp_path, language, task, beam_size, _paid_audio_seconds(job))
        except _PaidAllowanceExceeded as exc:
            raise HTTPException(status_code=402, detail=str(exc)) from None
        except _UndecodableMedia as exc:
            # Only the decode step maps to 400 — the container probe passed
            # but the decoder still could not turn the upload into PCM. That
            # is bad client input, not a server fault (#2319); model-backend
            # errors are no longer caught here and stay 500s (#3768).
            logger.warning("transcription decode failed: %s", exc)
            raise HTTPException(status_code=400, detail="Undecodable audio") from None
        except Exception:
            # A genuine service fault stays a 500 — but it must leave a trace:
            # uvicorn ran at log_level="critical" and paid-job failures were
            # completely silent (#2319).
            logger.exception("transcription failed")
            raise
    finally:
        try:
            os.unlink(tmp_path)
        finally:
            # Release the slot even if the unlink raises — a missed
            # decrement would wedge the service at 503 forever.
            _inflight -= 1


def _model_binding_error(job: dict[str, Any] | None, form_model: str | None) -> str | None:
    """AUDIT-WH-PAID-MODEL-AND-DECODE-OPTIONS-IGNORED-1 (#3769): the paid job's
    verified model must be the model this instance actually loaded, and a
    caller-supplied ``model`` field must agree with it — the same binding
    ollama_gate applies (APIGW-OLLAMA-DEPTH2-1, #1613). Returns the refusal
    detail, or None when the request may proceed.

    #4385: fail closed when the verified job names no model — the same rule
    ollama_gate adopted in #4042. The market resolves ``model`` from the
    offer's SoftwareService row, so a missing value means the offer could
    not be resolved and there is nothing honest to bind against; previously
    ``requested = paid_model or form_model`` let a model-less token run
    whatever the form claimed at the offer's price. ``job`` itself is None
    only for direct/test invocations that bypass the auth middleware —
    production /transcribe always carries the verified job."""
    if job is None:
        return None
    paid_model = job.get("model")
    if not isinstance(paid_model, str) or not paid_model:
        return "paid job does not name a model"
    if form_model and form_model != paid_model:
        return "model does not match the paid job"
    if paid_model != _model_name:
        return f"model '{paid_model}' is not served by this instance (loaded: '{_model_name}')"
    return None


def _validate_transcribe_options(job: dict[str, Any] | None, model: Any, deterministic: Any, seed: Any) -> None:
    """AUDIT-WH-PAID-MODEL-AND-DECODE-OPTIONS-IGNORED-1 (#3769): bind the paid
    job's verified model (and any caller-supplied ``model``) to the loaded
    model — the ollama_gate pattern — and refuse ``deterministic``/``seed``
    loudly since faster-whisper has no equivalent. Direct (non-FastAPI)
    invocations leave the Form() sentinels in place; anything not of the
    parsed type is treated as unset. Raises HTTPException on refusal."""
    if not isinstance(model, str):
        model = None
    deterministic = deterministic is True
    if not isinstance(seed, int):
        seed = None
    bind_error = _model_binding_error(job, model)
    if bind_error:
        raise HTTPException(status_code=403, detail=bind_error)
    if deterministic or seed is not None:
        raise HTTPException(
            status_code=400,
            detail="deterministic decoding and decode seed are not supported by this backend",
        )


def _consume_task_exception(task: "asyncio.Task[dict]") -> None:
    """Retrieve a finished decode task's exception so a cancelled request does
    not leave an unretrieved-exception warning behind."""
    if not task.cancelled():
        task.exception()


async def _billing_gate(request: Request, metrics: dict[str, Any], provider_address: str | None):
    """WHISPER-GONE-CALLER-1 (#3767): a caller that already gave up must not
    receive a *final* billing attestation — settlement would price a result
    nobody collected. Post a non-final report instead (metrics on record,
    escrow unsettled) and answer 499. Returns the 499 response, or None when
    the caller is still connected and the normal final report should run."""
    try:
        gone = await request.is_disconnected()
    # request doubles without the method just never disconnect
    except Exception:  # noqa: BLE001
        gone = False
    if not gone:
        return None
    await report_request_billing(request, metrics, provider_address=provider_address, final=False)
    return JSONResponse(status_code=499, content={"detail": "client disconnected"})


def _validate_transcribe_inputs(
    task: str,
    beam_size: int,
    language: str | None,
    job: dict[str, Any] | None,
    model: Any,
    deterministic: Any,
    seed: Any,
) -> str | None:
    """Pre-spool input validation for /transcribe; returns normalized language.

    #3768: the regex admits tags faster-whisper rejects ('en-US', 'EN', 'zz'),
    which used to fail only after the whole clip was decoded and its features
    computed — then surface as a mislabeled 400. Validate against the
    backend's own code list before spooling; 'EN' normalizes to 'en' rather
    than failing late. #3769: the miner sends model/deterministic/seed for
    paid jobs — they used to be silently dropped, so a job bought as large-v3
    was served by base and billed under the requested name.
    """
    if _model is None:
        raise HTTPException(status_code=503, detail="Model not loaded")
    if task not in ("transcribe", "translate"):
        raise HTTPException(status_code=400, detail="task must be 'transcribe' or 'translate'")
    if not 1 <= beam_size <= _MAX_BEAM_SIZE:
        raise HTTPException(status_code=400, detail=f"beam_size must be between 1 and {_MAX_BEAM_SIZE}")
    if language is not None and not _LANGUAGE_RE.fullmatch(language):
        raise HTTPException(status_code=400, detail="language must be a language tag like 'en'")
    if language is not None:
        language = language.lower()
        codes = _language_codes()
        if codes and language not in codes:
            raise HTTPException(status_code=400, detail=f"unsupported language code '{language}'")
    _validate_transcribe_options(job, model, deterministic, seed)
    return language


@app.post("/transcribe")
async def transcribe(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    language: str | None = Form(default=None),
    task: str = Form(default="transcribe"),
    beam_size: int = Form(default=5),
    model: str | None = Form(default=None),
    deterministic: bool = Form(default=False),
    seed: int | None = Form(default=None),
):
    """Transcribe audio file. Returns transcript, duration, language, and segments."""
    # #3770: auth already ran in _gate_transcribe_pre_body before the body was
    # read; direct (test) invocations bypass middleware and simply get no job.
    job = getattr(getattr(request, "state", None), "whisper_job", None)
    language = _validate_transcribe_inputs(task, beam_size, language, job, model, deterministic, seed)

    # Refuse before spooling when the temp filesystem cannot hold the upload.
    _ensure_temp_disk_space()
    # Refuse before spooling: a queued request would otherwise hold a temp
    # file (and eventually memory) for work it cannot start yet (#1422).
    global _inflight
    if _inflight >= _MAX_CONCURRENT:
        raise HTTPException(status_code=503, detail="Transcription service busy; retry later")
    _inflight += 1
    try:
        tmp_path = await _spool_upload(file, _safe_suffix(file.filename))
    except BaseException:
        _inflight -= 1
        raise

    # The decode task owns the temp file and the slot until the worker thread
    # exits (#1688). shield() keeps it alive when this request is cancelled or
    # times out — the client is gone either way, but the slot must not be
    # recycled under a still-running decode. wait_for only abandons the await;
    # the shielded job keeps the slot until the thread returns.
    decode = asyncio.ensure_future(_transcribe_job(tmp_path, language, task, beam_size, job))
    decode.add_done_callback(_consume_task_exception)
    t_start = time.time()
    try:
        result = await asyncio.wait_for(asyncio.shield(decode), timeout=_TRANSCRIBE_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning("transcription exceeded the %.0fs limit", _TRANSCRIBE_TIMEOUT_SECONDS)
        raise HTTPException(status_code=504, detail="Transcription exceeded the time limit") from None
    elapsed = round(time.time() - t_start, 2)
    transcript = " ".join(result["full_text"])
    result_hash = hashlib.sha256(transcript.encode()).hexdigest()
    duration = result["duration"]
    duration_minutes = round(duration / 60, 4)

    # #2365: attest the billed usage to the market service before answering —
    # settlement prices the escrow from this report, not from the buyer's
    # client-side computation. provider_address comes from the verified job
    # record so the report is signed by the provider wallet, never the
    # buyer-held access token. Never raises; a missed report degrades to
    # full-lock settlement.
    metrics = {"duration_minutes": duration_minutes}
    provider_address = (job or {}).get("provider_address")
    # #3767: gone caller -> non-final report + 499, never a final attestation.
    gated = await _billing_gate(request, metrics, provider_address)
    if gated is not None:
        return gated
    await report_request_billing(request, metrics, provider_address=provider_address)

    return JSONResponse(
        {
            "text": transcript,
            "language": result["language"],
            "language_probability": result["language_probability"],
            "duration_seconds": duration,
            "duration_minutes": duration_minutes,
            "segments": result["segment_list"],
            "model": _model_name,
            "elapsed_seconds": elapsed,
            "real_time_factor": round(elapsed / duration, 3) if duration > 0 else 0,
            "result_hash": result_hash,
        }
    )


if __name__ == "__main__":
    import os

    # Standardized environment variable naming: SERVICE_BIND_HOST and SERVICE_BIND_PORT
    # code default only; the effective bind is pinned per host in the systemd unit. the containers run no firewall of their own, so a bind-all default is reachable by every other container on the bridge; accepted deviation tracked in docs/deployment/NETWORK_POLICY.md, not a safe fallback
    host = os.getenv("WHISPER_BIND_HOST", "0.0.0.0")
    port = int(os.getenv("WHISPER_BIND_PORT", os.getenv("WHISPER_PORT", "8110")))

    # log_level="critical" made every handler traceback invisible — paid-job
    # failures left no journal trace at all (#2319). "info" surfaces
    # uvicorn.error tracebacks without per-request noise; access_log stays
    # off because /health and /transcribe polling would flood the journal.
    uvicorn.run(app, host=host, port=port, log_level="info", access_log=False, log_config=None)
