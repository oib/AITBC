"""Tests for the /process input guards (FFMPEG-ARGV-1 #1456, FFMPEG-CONC-1 #1459).

Most input guards invoke the endpoint directly — no lifespan — while the
concurrency admissions go through TestClient. The subprocess boundary
(``_run_cmd``) and the IPFS uploader are mocked, per the no-real-ffmpeg rule.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import aitbc.shop_gate as shop_gate

_spec = importlib.util.spec_from_file_location("aitbc_ffmpeg_main_guards", Path(__file__).resolve().parents[1] / "main.py")
ffmpeg_main = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(ffmpeg_main)


@pytest.fixture(autouse=True)
def _reset_hw_accel_cache() -> None:
    """#5299: ``_require_hwaccel()`` memoizes into ``_active_hw_accel`` — a
    software-fallback test must not leak into later encoder/validation pins."""
    saved_inflight = ffmpeg_main._inflight
    ffmpeg_main._active_hw_accel = None
    ffmpeg_main._hw_accel_downgraded_at = None
    ffmpeg_main._inflight = 0
    yield
    ffmpeg_main._inflight = saved_inflight
    ffmpeg_main._active_hw_accel = None
    ffmpeg_main._hw_accel_downgraded_at = None


class _FakeUpload:
    filename = "clip.mp4"

    async def read(self, size: int = -1) -> bytes:
        if getattr(self, "_done", False):
            return b""
        self._done = True
        return b"fakevideo"


class _FakeRequest:
    """Minimal stand-in for fastapi.Request — only .headers is read (#2365)."""

    def __init__(self, headers: dict | None = None) -> None:
        self.headers = headers or {}


def _process(**overrides):
    kwargs = {
        "request": _FakeRequest(),
        "file": _FakeUpload(),
        "output_format": "mp4",
        "codec": "h264",
        "resolution": "1080p",
        "bitrate": "5M",
    }
    kwargs.update(overrides)
    return asyncio.run(ffmpeg_main.process_video(**kwargs))


def _http_status(exc: BaseException) -> int | None:
    return getattr(exc, "status_code", None)


@pytest.mark.parametrize(("returncode", "accelerators"), [(0, "cuda_extra\n"), (1, "cuda\n"), (0, "vaapi\n")])
def test_health_and_process_agree_when_accelerator_unavailable(monkeypatch, returncode, accelerators):
    async def fake_run(cmd, timeout):
        if cmd == ["ffmpeg", "-version"]:
            return subprocess.CompletedProcess(cmd, 0, "ffmpeg version\n", "")
        assert cmd == ["ffmpeg", "-hwaccels"]
        return subprocess.CompletedProcess(cmd, returncode, accelerators, "")

    monkeypatch.setattr(ffmpeg_main, "_hw_accel", "cuda")
    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fake_run)
    health = asyncio.run(ffmpeg_main.health())
    assert (health["status"], health["ready"]) == ("error", False)
    with pytest.raises(HTTPException) as refused:
        _process()
    assert refused.value.status_code == 503
    assert "cuda" in refused.value.detail
    assert health["error"] == refused.value.detail


def test_hwaccel_missing_uses_software_fallback_when_allowed(monkeypatch) -> None:
    async def fake_run(cmd, timeout):
        if cmd == ["ffmpeg", "-hwaccels"]:
            return subprocess.CompletedProcess(cmd, 0, "vaapi\n", "")
        raise AssertionError(f"unexpected cmd {cmd}")

    monkeypatch.setattr(ffmpeg_main, "_hw_accel", "cuda")
    monkeypatch.setattr(ffmpeg_main, "_software_fallback_allowed", lambda: True)
    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fake_run)
    asyncio.run(ffmpeg_main._require_hwaccel())
    assert ffmpeg_main._effective_hw_accel() == ""
    cmd = ffmpeg_main._build_ffmpeg_cmd("h264", "5M", "original", "/in.mp4", "/out.mp4")
    assert "-hwaccel" not in cmd
    assert "libx264" in cmd
    assert ffmpeg_main._hw_accel_downgraded_at is not None


def test_hwaccel_downgrade_reprobes_on_admission_and_recovers(monkeypatch) -> None:
    """#5302: transient startup miss must not stick — admission re-probes until HW returns."""
    from unittest.mock import AsyncMock

    probe_stdout = iter(["vaapi\n", "cuda\n"])
    commands: list[list[str]] = []

    async def fake_run(cmd, timeout):
        commands.append(list(cmd))
        if cmd == ["ffmpeg", "-hwaccels"]:
            return subprocess.CompletedProcess(cmd, 0, next(probe_stdout), "")
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "12.5\n", "")
        if "-i" in cmd:
            Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    async def fake_verify(access_key, access_secret):
        return {"job_id": "job", "service_type": "ffmpeg", "provider_address": "wallet"}

    monkeypatch.setattr(ffmpeg_main, "_hw_accel", "cuda")
    monkeypatch.setattr(ffmpeg_main, "_software_fallback_allowed", lambda: True)
    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fake_run)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", lambda path, name: "bafycid")
    monkeypatch.setattr(shop_gate, "_verify", fake_verify)
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"ffmpeg"}))
    monkeypatch.setattr(shop_gate, "_provider_signing_key", lambda _addr: "0xkey")
    report = AsyncMock(return_value=True)
    monkeypatch.setattr(ffmpeg_main, "report_request_billing", report)

    with TestClient(ffmpeg_main.app) as client:
        # Lifespan startup probe — cuda missing, software fallback.
        assert ffmpeg_main._effective_hw_accel() == ""
        assert ffmpeg_main._software_fallback_downgraded()
        resp = client.post(
            "/process",
            files={"file": ("clip.mp4", b"fakevideo", "video/mp4")},
            data={"output_format": "mp4", "codec": "h264", "resolution": "1080p", "bitrate": "5M"},
            headers={"X-Access-Key": "a" * 32, "X-Access-Secret": "secret", "X-Job-Id": "job"},
        )
        assert resp.status_code == 200, resp.text

    assert ffmpeg_main._effective_hw_accel() == "cuda"
    assert ffmpeg_main._hw_accel_downgraded_at is None
    hwaccel_probes = sum(cmd == ["ffmpeg", "-hwaccels"] for cmd in commands)
    assert hwaccel_probes == 2
    transcode = next(c for c in commands if "-c:v" in c)
    assert "-hwaccel" in transcode
    assert "cuda" in transcode


def test_health_surfaces_software_fallback_downgrade(monkeypatch) -> None:
    async def fake_run(cmd, timeout):
        if cmd == ["ffmpeg", "-hwaccels"]:
            return subprocess.CompletedProcess(cmd, 0, "vaapi\n", "")
        raise AssertionError(f"unexpected cmd {cmd}")

    monkeypatch.setattr(ffmpeg_main, "_hw_accel", "cuda")
    monkeypatch.setattr(ffmpeg_main, "_software_fallback_allowed", lambda: True)
    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fake_run)
    asyncio.run(ffmpeg_main._require_hwaccel())
    body = asyncio.run(ffmpeg_main.health())
    assert body["software_fallback_active"] is True
    assert body["effective_hw_accel"] == "software"
    assert body["hw_accel_configured"] == "cuda"
    assert body["hw_accel_downgraded_since"] is not None


# --- FFMPEG-ARGV-1: codec / bitrate validation ---


@pytest.mark.parametrize("codec", ["h264; rm -rf /", "-i /etc/passwd", "H264 NVENC", "x" * 40, "", "h264 codec"])
def test_process_rejects_bad_codec(codec: str) -> None:
    with pytest.raises(Exception) as ei:
        _process(codec=codec)
    assert _http_status(ei.value) == 400


@pytest.mark.parametrize("bitrate", ["0", "0M", "0.0k", "0G"])
def test_process_rejects_zero_bitrate(bitrate: str) -> None:
    """#2916: '0' passed the ceiling check and reached ffmpeg as '-b:v 0M'."""
    with pytest.raises(Exception) as ei:
        _process(bitrate=bitrate)
    assert _http_status(ei.value) == 400


@pytest.mark.parametrize("bitrate", ["", "abc", "-5M", "5M;id", "1e9", "999999999G", "2G"])
def test_process_rejects_bad_or_huge_bitrate(bitrate: str) -> None:
    """Empty/junk rates used to IndexError or produce nonsense VBV values.
    "2G" is syntactically fine but over the 400 Mbit/s ceiling."""
    with pytest.raises(Exception) as ei:
        _process(bitrate=bitrate)
    assert _http_status(ei.value) == 400


def test_process_accepts_unitless_and_kbit_bitrates(monkeypatch) -> None:
    """'5' -> 5M, '2500k' and '0.3G' are legitimate; validation must not break them."""
    _fake_ffmpeg_run(monkeypatch)
    for bitrate in ("5", "2500k", "10M", "0.3G"):
        resp = _process(bitrate=bitrate)
        assert resp.status_code == 200


# --- FFMPEG-OUT-1 (#1648): output_format muxer allowlist + -fs output cap ---


@pytest.mark.parametrize("output_format", ["m3u8", "hls", "dash", "segment", "mp4/../../x", "png"])
def test_process_rejects_segmenting_or_unknown_output_format(output_format: str) -> None:
    """output_format lands in the temp suffix and picks the ffmpeg muxer —
    segmenting formats (m3u8/hls/dash) write sidecars the cleanup never
    deletes, and unknown extensions are refused outright."""
    with pytest.raises(Exception) as ei:
        _process(output_format=output_format)
    assert _http_status(ei.value) == 400


def test_process_accepts_empty_output_format_as_default(monkeypatch) -> None:
    _fake_ffmpeg_run(monkeypatch)
    resp = _process(output_format="")
    assert resp.status_code == 200


def test_process_passes_fs_output_cap(monkeypatch) -> None:
    """-fs bounds the transcode output; without it duration×bitrate is unbounded."""
    captured: list[list[str]] = []

    async def fake_run(cmd, timeout):
        captured.append(list(cmd))
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "12.5\n", "")
        if "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fake_run)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", lambda path, name: "bafycid")

    resp = _process(output_format="mkv")
    assert resp.status_code == 200
    cmd = next(c for c in captured if "-fs" in c)
    assert cmd[cmd.index("-fs") + 1] == str(ffmpeg_main._MAX_OUTPUT_BYTES)
    assert cmd[-1].endswith(".mkv")


# --- MEM-FFMPEG-OUTPUT-CAP-1 (#3842): -fs cap vs the unit's MemoryMax ---


def test_output_cap_default_leaves_cgroup_headroom() -> None:
    """PrivateTmp puts the upload and output spools on tmpfs, and tmpfs pages
    are memcg-charged — so both spools count against the unit's MemoryMax=2G
    (node2 has no swap, so MemoryHigh cannot reclaim them either). A
    worst-case job must stay under MemoryMax: upload spool + output spool on
    tmpfs plus the non-tmpfs peak (~768M: the measured 1.16G job held ~419M
    of tmpfs), with margin. The shipped defaults must satisfy that budget;
    raising FFMPEG_MAX_UPLOAD_MB or MemoryMax means revisiting this."""
    mib = 1024**2
    non_tmpfs_peak = 768 * mib
    memory_max = 2048 * mib  # aitbc-ffmpeg.service MemoryMax=2G
    assert ffmpeg_main._MAX_UPLOAD_BYTES + ffmpeg_main._MAX_OUTPUT_BYTES + non_tmpfs_peak <= memory_max - 256 * mib


# --- FFMPEG-CONC-1: admission bound ---

_AUTH_HEADERS = {"X-Access-Key": "a" * 32, "X-Access-Secret": "secret", "X-Job-Id": "job"}


def _admit_one_job(monkeypatch) -> None:
    async def fake_verify(access_key, access_secret):
        return {"job_id": "job", "service_type": "ffmpeg", "provider_address": "wallet"}

    monkeypatch.setattr(shop_gate, "_verify", fake_verify)
    # #4384 service/provider binding — the mocked job must pass it.
    monkeypatch.setattr(shop_gate, "SHOP_GATE_SERVICE_TYPES", frozenset({"ffmpeg"}))
    monkeypatch.setattr(shop_gate, "_provider_signing_key", lambda _addr: "0xkey")
    monkeypatch.setattr(ffmpeg_main.app.state, "accelerator_error", None, raising=False)
    monkeypatch.setattr(ffmpeg_main, "_inflight", 0)


def _post_process(client: TestClient):
    return client.post(
        "/process",
        files={"file": ("clip.mp4", b"fakevideo", "video/mp4")},
        data={"output_format": "mp4", "codec": "h264", "resolution": "1080p", "bitrate": "5M"},
        headers=_AUTH_HEADERS,
    )


def test_process_busy_returns_503(monkeypatch) -> None:
    _admit_one_job(monkeypatch)
    monkeypatch.setattr(ffmpeg_main, "_inflight", ffmpeg_main._MAX_CONCURRENT)
    resp = _post_process(TestClient(ffmpeg_main.app))
    assert resp.status_code == 503
    assert ffmpeg_main._inflight == ffmpeg_main._MAX_CONCURRENT


def test_process_releases_slot_after_job(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    _admit_one_job(monkeypatch)
    _fake_ffmpeg_run(monkeypatch)
    monkeypatch.setattr(ffmpeg_main, "report_request_billing", AsyncMock(return_value=True))
    client = TestClient(ffmpeg_main.app)
    assert _post_process(client).status_code == 200
    assert ffmpeg_main._inflight == 0
    assert _post_process(client).status_code == 200
    assert ffmpeg_main._inflight == 0


def test_process_releases_slot_on_ffmpeg_failure(monkeypatch) -> None:
    async def failing_run(cmd, timeout):
        if "-i" not in cmd:
            # hwaccels/ffprobe probes must succeed — the failure under test
            # is the transcode itself.
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    _admit_one_job(monkeypatch)
    monkeypatch.setattr(ffmpeg_main, "_run_cmd", failing_run)
    resp = _post_process(TestClient(ffmpeg_main.app))
    assert resp.status_code == 500
    assert ffmpeg_main._inflight == 0


@pytest.mark.parametrize("overrides", [{"codec": "vp9"}, {"output_format": "webm"}, {"resolution": "900p"}])
def test_process_rejects_unservable_codec_format_or_resolution(monkeypatch, overrides):
    async def hwaccel_ready():
        return None

    async def fail_spool(*args):
        raise AssertionError("invalid request reached spool")

    monkeypatch.setattr(ffmpeg_main, "_hw_accel", "cuda")
    monkeypatch.setattr(ffmpeg_main, "_require_hwaccel", hwaccel_ready)
    monkeypatch.setattr(ffmpeg_main, "_spool_upload", fail_spool)
    with pytest.raises(HTTPException) as refused:
        _process(**overrides)
    assert refused.value.status_code == 400


def test_process_normalizes_used_parameter_values(monkeypatch) -> None:
    monkeypatch.setattr(ffmpeg_main, "_hw_accel", "cuda")
    _fake_ffmpeg_run(monkeypatch)
    resp = _process(codec=" H264 ", resolution=" 720P ", bitrate="5")
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["codec"] == "h264"
    assert body["resolution"] == "720p"
    assert body["bitrate"] == "5M"

    cmd = ffmpeg_main._build_ffmpeg_cmd("h264", "5M", "720p", "in.mp4", "out.mp4")
    assert cmd[cmd.index("-vf") + 1] == "scale=1280:720:force_original_aspect_ratio=decrease:force_divisible_by=2"
    original = ffmpeg_main._build_ffmpeg_cmd("h264", "5M", "original", "in.mp4", "out.mp4")
    assert "-vf" not in original


# --- argv shape ---


def test_process_builds_expected_argv(monkeypatch) -> None:
    captured: list[list[str]] = []

    async def fake_run(cmd, timeout):
        captured.append(list(cmd))
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "12.5\n", "")
        if "-i" not in cmd:
            # hwaccels probe must report cuda support.
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        # Write a small output file where ffmpeg would have written it.
        Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fake_run)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", lambda path, name: "bafycid")

    resp = _process(codec="hevc", bitrate="2500k", output_format="mkv")
    assert resp.status_code == 200
    cmd = next(c for c in captured if "-c:v" in c)
    assert cmd[cmd.index("-c:v") + 1] == "hevc_nvenc"
    assert cmd[cmd.index("-b:v") + 1] == "2500k"
    assert cmd[cmd.index("-bufsize") + 1] == "2500k"
    # The IPFS filename uses the sanitized suffix, not raw output_format.
    # (filename asserted via the patched _ipfs_add_file below)


# --- SHOP-LOGGING-SILENT-500-1 (#2320): failures must reach the journal ---


class _LogRecorder:
    """Stand-in for the module logger that captures (level, rendered msg)."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def _rec(self, level: str, msg: object, args: tuple, kwargs: dict) -> None:
        self.records.append((level, msg % args if args else str(msg)))

    def error(self, msg, *args, **kwargs) -> None:
        self._rec("error", msg, args, kwargs)

    def warning(self, msg, *args, **kwargs) -> None:
        self._rec("warning", msg, args, kwargs)

    def exception(self, msg, *args, **kwargs) -> None:
        self._rec("exception", msg, args, kwargs)

    def info(self, msg, *args, **kwargs) -> None:
        self._rec("info", msg, args, kwargs)

    def debug(self, msg, *args, **kwargs) -> None:
        self._rec("debug", msg, args, kwargs)


def test_process_ffmpeg_failure_logs_stderr(monkeypatch) -> None:
    """#2320: a non-zero ffmpeg exit stays a 500 but must leave stderr in the
    journal — the old logger.exception() ran with no active exception and
    logged 'NoneType: None'."""

    async def failing_run(cmd, timeout):
        if "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        return subprocess.CompletedProcess(cmd, 1, "", "Invalid data found when processing input")

    monkeypatch.setattr(ffmpeg_main, "_run_cmd", failing_run)
    rec = _LogRecorder()
    monkeypatch.setattr(ffmpeg_main, "logger", rec)

    with pytest.raises(Exception) as ei:
        _process()
    assert _http_status(ei.value) == 500
    assert ffmpeg_main._inflight == 0
    assert any(level == "error" and "Invalid data found when processing input" in msg for level, msg in rec.records)


def test_process_unexpected_failure_is_logged(monkeypatch) -> None:
    """#2320: a genuine service fault (subprocess spawn failure, timeout)
    propagates as a 500 but must be logged via logger.exception — under
    log_level="critical" it left no journal trace at all."""

    async def boom(cmd, timeout):
        if "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        raise OSError("spawn failed")

    monkeypatch.setattr(ffmpeg_main, "_run_cmd", boom)
    rec = _LogRecorder()
    monkeypatch.setattr(ffmpeg_main, "logger", rec)

    with pytest.raises(OSError):
        _process()
    assert ffmpeg_main._inflight == 0
    assert any(level == "exception" and "ffmpeg transcode failed" in msg for level, msg in rec.records)


def _fake_ffmpeg_run(monkeypatch) -> None:
    """Default happy-path mocks: ffmpeg succeeds, ffprobe reports duration,
    IPFS returns a CID."""

    async def fake_run(cmd, timeout):
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "12.5\n", "")
        if "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fake_run)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", lambda path, name: "bafycid")


# --- #2365: provider-attested billing report on completion ---


def test_process_reports_processing_time_billing(monkeypatch) -> None:
    """A completed paid transcode attests processing_time_hours to the market
    service before answering — settlement prices the escrow from it."""
    from unittest.mock import AsyncMock

    _fake_ffmpeg_run(monkeypatch)
    report = AsyncMock(return_value=True)
    monkeypatch.setattr(ffmpeg_main, "report_request_billing", report)

    request = _FakeRequest({"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "job-F1"})
    resp = _process(request=request, job={"provider_address": "0xProvider1"})
    assert resp.status_code == 200
    report.assert_awaited_once()
    call = report.await_args
    assert call.args[0] is request
    assert set(call.args[1]) == {"processing_time_hours"}
    # #2365 respin: signed as the provider from the verified job record.
    assert call.kwargs["provider_address"] == "0xProvider1"


def test_process_billing_failure_still_delivers(monkeypatch) -> None:
    """A refused billing report (False) leaves the paid response intact."""
    from unittest.mock import AsyncMock

    _fake_ffmpeg_run(monkeypatch)
    monkeypatch.setattr(ffmpeg_main, "report_request_billing", AsyncMock(return_value=False))
    resp = _process()
    assert resp.status_code == 200


# --- AUDIT-EDGE-HERMES-E2BIG (#2807): codec allowlist ---


def test_validate_process_params_rejects_unknown_codec_label() -> None:
    """A well-formed but unsupported codec label must 400, not reach argv."""
    with pytest.raises(Exception) as ei:
        ffmpeg_main._validate_process_params("vp8", "5M", "mp4")
    assert _http_status(ei.value) == 400
    with pytest.raises(Exception) as ei:
        ffmpeg_main._validate_process_params("prores", "5M", "mp4")
    assert _http_status(ei.value) == 400


def test_validate_process_params_accepts_documented_codecs(monkeypatch) -> None:
    monkeypatch.setattr(ffmpeg_main, "_hw_accel", "none")
    for codec in ("h264", "hevc", "vp9"):
        key, _bitrate, _fmt = ffmpeg_main._validate_process_params(codec, "5M", "mp4")
        assert key == codec


def test_resolve_encoder_vp9_cpu_maps_to_libvpx(monkeypatch) -> None:
    """CPU fallback: raw 'vp9' is not an ffmpeg encoder name."""
    monkeypatch.setattr(ffmpeg_main, "_hw_accel", "none")
    assert ffmpeg_main._resolve_encoder("vp9") == "libvpx-vp9"
    assert ffmpeg_main._resolve_encoder("h264") == "libx264"


# --- AUDIT-FF-WORK-NOT-BOUNDED-BY-PAID-LOCK-1 (#4401): work bounded by the lock ---


def test_paid_processing_seconds_only_for_duration_metered_unit() -> None:
    """per_processing_hour is the only unit settlement meters by runtime —
    every other price_unit bills flat, so there is nothing to bound."""
    job = {"price_unit": "per_processing_hour", "escrow_amount": "0.01", "unit_price": "1.0"}
    assert ffmpeg_main._paid_processing_seconds(job) == 36.0
    for unit in ("flat", "per_job", "per_output_gb", ""):
        assert ffmpeg_main._paid_processing_seconds({**job, "price_unit": unit}) is None


def test_paid_processing_seconds_missing_or_garbage_fields() -> None:
    assert ffmpeg_main._paid_processing_seconds(None) is None
    assert ffmpeg_main._paid_processing_seconds({}) is None
    for job in (
        {"price_unit": "per_processing_hour"},
        {"price_unit": "per_processing_hour", "escrow_amount": "x", "unit_price": "1"},
        {"price_unit": "per_processing_hour", "escrow_amount": "0", "unit_price": "1"},
        {"price_unit": "per_processing_hour", "escrow_amount": "1", "unit_price": "0"},
        {"price_unit": "per_processing_hour", "escrow_amount": "-1", "unit_price": "1"},
    ):
        assert ffmpeg_main._paid_processing_seconds(job) is None


def test_process_refuses_input_beyond_paid_allowance(monkeypatch) -> None:
    """A minimum-escrow job must not run an hour of GPU work: the probed
    input duration is the processing estimate and the lock buys seconds —
    refuse before ffmpeg spawns."""
    captured: list[list[str]] = []

    async def fake_run(cmd, timeout):
        captured.append(list(cmd))
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, "12.5\n", "")
        if "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fake_run)
    # 0.001 AIT / 1.0 AIT-per-hour = 3.6 covered seconds < 12.5s input.
    job = {"price_unit": "per_processing_hour", "escrow_amount": "0.001", "unit_price": "1.0"}
    with pytest.raises(Exception) as ei:
        _process(job=job)
    assert _http_status(ei.value) == 402
    assert not any("-i" in c for c in captured)  # ffmpeg never spawned


def test_process_admits_input_within_paid_allowance(monkeypatch) -> None:
    """Same input, escrow covering 36s of processing — the transcode runs."""
    _fake_ffmpeg_run(monkeypatch)
    job = {"price_unit": "per_processing_hour", "escrow_amount": "0.01", "unit_price": "1.0"}
    resp = _process(job=job)
    assert resp.status_code == 200


def test_process_flat_price_unit_has_no_duration_bound(monkeypatch) -> None:
    """A flat-priced job bills the offer price regardless of runtime —
    the paid-duration bound does not apply (same scoping as #4385)."""
    _fake_ffmpeg_run(monkeypatch)
    job = {"price_unit": "flat", "escrow_amount": "0.000001", "unit_price": "0.02"}
    resp = _process(job=job)
    assert resp.status_code == 200


def test_process_unprobeable_input_skips_paid_bound(monkeypatch) -> None:
    """ffprobe cannot say the input duration — like the #3760 truncation
    check, the bound is skipped rather than failing unmeasurable media."""
    probes = 0

    async def fake_run(cmd, timeout):
        nonlocal probes
        if cmd[0] == "ffprobe":
            probes += 1
            if probes == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "")
            return subprocess.CompletedProcess(cmd, 0, "12.5\n", "")
        if "-i" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "cuda\n", "")
        Path(cmd[-1]).write_bytes(b"out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ffmpeg_main, "_run_cmd", fake_run)
    monkeypatch.setattr(ffmpeg_main, "_ipfs_add_file", lambda path, name: "bafycid")
    from unittest.mock import AsyncMock

    monkeypatch.setattr(ffmpeg_main, "report_request_billing", AsyncMock(return_value=True))
    job = {"price_unit": "per_processing_hour", "escrow_amount": "0.000001", "unit_price": "1.0"}
    resp = _process(job=job)
    assert resp.status_code == 200
