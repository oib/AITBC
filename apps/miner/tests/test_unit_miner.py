"""Unit tests for miner service"""

from unittest.mock import Mock, patch

import production_miner
import pytest
from aitbc.exceptions import NetworkError


@pytest.fixture(autouse=True)
def _backends_up(monkeypatch):
    """Offer-publish tests assume the default-offer backends are reachable;
    test_default_offer_backend_2099.py covers the gate itself."""
    monkeypatch.setattr(production_miner, "_offer_backend_up", lambda service_type: True)


@pytest.mark.unit
def test_classify_architecture_4090():
    """Test architecture classification for RTX 4090"""
    result = production_miner.classify_architecture("NVIDIA GeForce RTX 4090")
    assert result == "ada_lovelace"


@pytest.mark.unit
def test_classify_architecture_3080():
    """Test architecture classification for RTX 3080"""
    result = production_miner.classify_architecture("NVIDIA GeForce RTX 3080")
    assert result == "ampere"


@pytest.mark.unit
def test_classify_architecture_2080():
    """Test architecture classification for RTX 2080"""
    result = production_miner.classify_architecture("NVIDIA GeForce RTX 2080")
    assert result == "turing"


@pytest.mark.unit
def test_classify_architecture_1080():
    """Test architecture classification for GTX 1080"""
    result = production_miner.classify_architecture("NVIDIA GeForce GTX 1080")
    assert result == "pascal"


@pytest.mark.unit
def test_classify_architecture_a100():
    """Test architecture classification for A100"""
    result = production_miner.classify_architecture("NVIDIA A100")
    assert result == "datacenter"


@pytest.mark.unit
def test_classify_architecture_unknown():
    """Test architecture classification for unknown GPU"""
    result = production_miner.classify_architecture("Unknown GPU")
    assert result == "unknown"


@pytest.mark.unit
def test_classify_architecture_case_insensitive():
    """Test architecture classification is case insensitive"""
    result = production_miner.classify_architecture("nvidia rtx 4090")
    assert result == "ada_lovelace"


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_detect_cuda_version_success(mock_run):
    """Test CUDA version detection success"""
    mock_run.return_value = Mock(returncode=0, stdout="12.0")
    result = production_miner.detect_cuda_version()
    assert result == "12.0"


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_detect_cuda_version_failure(mock_run):
    """Test CUDA version detection failure"""
    mock_run.side_effect = OSError("nvidia-smi not found")
    result = production_miner.detect_cuda_version()
    assert result is None


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_get_gpu_info_success(mock_run):
    """Test GPU info retrieval success"""
    mock_run.return_value = Mock(returncode=0, stdout="NVIDIA GeForce RTX 4090, 24576, 1024, 45")
    result = production_miner.get_gpu_info()
    assert result is not None
    assert result["name"] == "NVIDIA GeForce RTX 4090"
    assert result["memory_total"] == 24576
    assert result["memory_used"] == 1024
    assert result["utilization"] == 45


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_get_gpu_info_failure(mock_run):
    """Test GPU info retrieval failure"""
    mock_run.side_effect = OSError("nvidia-smi not found")
    result = production_miner.get_gpu_info()
    assert result is None


@pytest.mark.unit
@patch("production_miner.get_gpu_info")
@patch("production_miner.detect_cuda_version")
@patch("production_miner.classify_architecture")
def test_build_gpu_capabilities(mock_arch, mock_cuda, mock_gpu):
    """Test building GPU capabilities"""
    mock_gpu.return_value = {"name": "RTX 4090", "memory_total": 24576}
    mock_cuda.return_value = "12.0"
    mock_arch.return_value = "ada_lovelace"

    result = production_miner.build_gpu_capabilities()
    assert result is not None
    assert "gpus" in result, "the coordinator reads capabilities['gpus']"
    assert len(result["gpus"]) == 1
    gpu = result["gpus"][0]
    assert gpu["name"] == "RTX 4090"
    assert gpu["architecture"] == "ada_lovelace"
    assert gpu["edge_optimized"] is True
    assert result["cuda"] == "12.0"


@pytest.mark.unit
@patch("production_miner.get_gpu_info")
@patch("production_miner.detect_cuda_version")
def test_build_gpu_capabilities_max_concurrent_jobs_env(mock_cuda, mock_gpu, monkeypatch):
    """MINER_MAX_CONCURRENT_JOBS controls the advertised concurrency ceiling."""
    mock_gpu.return_value = {"name": "RTX 4090", "memory_total": 24576}
    mock_cuda.return_value = "12.0"

    monkeypatch.delenv("MINER_MAX_CONCURRENT_JOBS", raising=False)
    assert production_miner.build_gpu_capabilities()["max_concurrent_jobs"] == 1

    monkeypatch.setenv("MINER_MAX_CONCURRENT_JOBS", "4")
    assert production_miner.build_gpu_capabilities()["max_concurrent_jobs"] == 4

    # Clamped and fall-safe: a bogus or non-positive value must never
    # advertise zero capacity to the coordinator.
    monkeypatch.setenv("MINER_MAX_CONCURRENT_JOBS", "0")
    assert production_miner.build_gpu_capabilities()["max_concurrent_jobs"] == 1

    monkeypatch.setenv("MINER_MAX_CONCURRENT_JOBS", "bogus")
    assert production_miner.build_gpu_capabilities()["max_concurrent_jobs"] == 1


@pytest.mark.unit
@patch("production_miner.get_gpu_info")
def test_build_gpu_capabilities_no_gpu(mock_gpu):
    """Test building GPU capabilities when no GPU"""
    mock_gpu.return_value = None

    result = production_miner.build_gpu_capabilities()
    assert result is not None
    # No GPU means an empty list, not an entry describing a GPU that is not there.
    assert result["gpus"] == []
    assert result["platform"] == "CPU"


@pytest.mark.unit
@patch("production_miner.classify_architecture")
def test_build_gpu_capabilities_edge_optimized(mock_arch):
    """Test edge optimization flag"""
    mock_arch.return_value = "ada_lovelace"

    with patch("production_miner.get_gpu_info") as mock_gpu, patch("production_miner.detect_cuda_version") as mock_cuda:
        mock_gpu.return_value = {"name": "RTX 4090", "memory_total": 24576}
        mock_cuda.return_value = "12.0"

        result = production_miner.build_gpu_capabilities()
        assert result["gpus"][0]["edge_optimized"] is True


@pytest.mark.unit
@patch("production_miner.classify_architecture")
def test_build_gpu_capabilities_not_edge_optimized(mock_arch):
    """Test edge optimization flag for non-edge GPU"""
    mock_arch.return_value = "pascal"

    with patch("production_miner.get_gpu_info") as mock_gpu, patch("production_miner.detect_cuda_version") as mock_cuda:
        mock_gpu.return_value = {"name": "GTX 1080", "memory_total": 8192}
        mock_cuda.return_value = "11.0"

        result = production_miner.build_gpu_capabilities()
        assert result["gpus"][0]["edge_optimized"] is False


@pytest.mark.unit
def test_measure_coordinator_latency_success(mock_http):
    """A reachable coordinator yields a non-negative round trip in milliseconds."""
    with mock_http(get={"status": "healthy"}):
        assert production_miner.measure_coordinator_latency() >= 0


@pytest.mark.unit
def test_measure_coordinator_latency_failure(mock_http):
    """-1.0 is the sentinel for unreachable, and NetworkError is what the client raises."""
    with mock_http(get=NetworkError("Connection error")):
        assert production_miner.measure_coordinator_latency() == -1.0


@pytest.mark.unit
@patch("production_miner.submit_result")
@patch(
    "production_miner.get_gpu_info",
    return_value={"name": "NVIDIA GeForce RTX 4060 Ti", "memory_total": 16380, "memory_used": 1000, "utilization": 20},
)
@patch(
    "production_miner._gpu_snapshot",
    return_value={"name": "NVIDIA GeForce RTX 4060 Ti", "utilization": 20, "memory_used_mb": 1000, "memory_total_mb": 16380},
)
@patch("production_miner.time.sleep")
def test_execute_job_gpu_compute(mock_sleep, mock_snapshot, mock_gpu_info, mock_submit):
    """A gpu_compute/general_compute rental sleeps for the requested duration and snapshots GPU start/end."""
    job = {
        "job_id": "job-gpu-123",
        "payload": {
            "type": "gpu_compute",
            "task": "general_compute",
            "duration_hours": 0.05,
            "gpu_count": 1,
        },
    }
    assert production_miner.execute_job(job, []) is True
    mock_submit.assert_called_once()
    result = mock_submit.call_args[0][1]
    assert result["result"]["status"] == "completed"
    assert result["result"]["output"] == "GPU rental completed: general_compute for 180s"
    assert result["result"]["duration_seconds"] == 180
    assert result["result"]["gpu_used"] is True
    assert result["result"]["gpu_start"] == mock_snapshot.return_value
    assert result["result"]["gpu_end"] == mock_snapshot.return_value
    assert result["metrics"]["memory_peak"] == 2048


@pytest.mark.unit
@patch("production_miner.get_gpu_info", return_value=None)
@patch("production_miner.measure_coordinator_latency", return_value=12.0)
@patch("production_miner.AITBCHTTPClient")
def test_send_heartbeat_reports_inflight(mock_client, mock_latency, mock_gpu):
    """send_heartbeat reports the number of running jobs as inflight / current_jobs."""
    mock_client.return_value.post.return_value = True
    production_miner.ACTIVE_JOB_IDS.add("job-abc")
    try:
        production_miner.send_heartbeat()
        payload = mock_client.return_value.post.call_args.kwargs["json"]
        assert payload["inflight"] == 1
        assert payload["current_jobs"] == 1
    finally:
        production_miner.ACTIVE_JOB_IDS.clear()


@pytest.mark.unit
@patch("production_miner.get_gpu_info", return_value=None)
@patch("production_miner.measure_coordinator_latency", return_value=5.0)
def test_build_pool_hub_heartbeat_data_reports_current_jobs(mock_latency, mock_gpu):
    """build_pool_hub_heartbeat_data reports the number of running jobs as current_jobs."""
    production_miner.ACTIVE_JOB_IDS.add("job-xyz")
    try:
        data = production_miner.build_pool_hub_heartbeat_data()
        assert data["current_jobs"] == 1
    finally:
        production_miner.ACTIVE_JOB_IDS.clear()


@pytest.mark.unit
@patch("production_miner.get_gpu_info", return_value=None)
@patch("production_miner.measure_coordinator_latency", return_value=5.0)
@patch("production_miner.requests.post")
def test_send_pool_hub_heartbeat_ok(mock_post, mock_latency, mock_gpu):
    """send_pool_hub_heartbeat returns 'ok' on a 2xx pool-hub response."""
    mock_post.return_value = Mock(status_code=200, ok=True)
    assert production_miner.send_pool_hub_heartbeat() == "ok"


@pytest.mark.unit
@patch("production_miner.get_gpu_info", return_value=None)
@patch("production_miner.measure_coordinator_latency", return_value=5.0)
@patch("production_miner.requests.post")
def test_send_pool_hub_heartbeat_unauthorized_on_401(mock_post, mock_latency, mock_gpu):
    """A pool-hub 401 (miner never registered) maps to 'unauthorized' (#2240)."""
    mock_post.return_value = Mock(status_code=401, ok=False)
    assert production_miner.send_pool_hub_heartbeat() == "unauthorized"


@pytest.mark.unit
@patch("production_miner.get_gpu_info", return_value=None)
@patch("production_miner.measure_coordinator_latency", return_value=5.0)
@patch("production_miner.requests.post")
def test_send_pool_hub_heartbeat_error_on_transport_failure(mock_post, mock_latency, mock_gpu):
    """A transport failure maps to 'error', not 'unauthorized'."""
    mock_post.side_effect = production_miner.requests.exceptions.ConnectionError("refused")
    assert production_miner.send_pool_hub_heartbeat() == "error"


@pytest.mark.unit
async def test_periodic_heartbeats_reregisters_pool_hub_on_401(monkeypatch):
    """Heartbeat 401 triggers a throttled register_pool_hub retry (#2240)."""
    monkeypatch.setattr(production_miner, "_pool_hub_reregister_not_before", 0.0)
    monkeypatch.setattr(production_miner, "send_heartbeat", lambda *args: None)
    monkeypatch.setattr(production_miner, "send_pool_hub_heartbeat", lambda *args: "unauthorized")
    register = Mock(return_value=True)
    monkeypatch.setattr(production_miner, "register_pool_hub", register)

    # current_time=1000 -> both heartbeat intervals elapsed; offer publish is
    # not due (last_offer_publish == current_time).
    await production_miner._periodic_heartbeats(1000.0, 0.0, 0.0, 1000.0, [])
    register.assert_called_once_with()

    # A second 401 inside the cooldown window must not re-register again.
    await production_miner._periodic_heartbeats(1010.0, 999.0, 999.0, 1000.0, [])
    register.assert_called_once_with()

    # After the cooldown expires the next 401 re-registers again.
    await production_miner._periodic_heartbeats(
        1000.0 + production_miner.POOL_HUB_REREGISTER_INTERVAL + 1, 0.0, 0.0, 2000.0, []
    )
    assert register.call_count == 2


@pytest.mark.unit
async def test_periodic_heartbeats_skips_reregister_on_ok(monkeypatch):
    """A healthy heartbeat does not attempt re-registration."""
    monkeypatch.setattr(production_miner, "send_heartbeat", lambda *args: None)
    monkeypatch.setattr(production_miner, "send_pool_hub_heartbeat", lambda *args: "ok")
    register = Mock(return_value=True)
    monkeypatch.setattr(production_miner, "register_pool_hub", register)

    await production_miner._periodic_heartbeats(1000.0, 0.0, 0.0, 1000.0, [])
    register.assert_not_called()


@pytest.mark.unit
async def test_periodic_heartbeats_share_one_gpu_snapshot(monkeypatch):
    """#4483: both heartbeat payloads use one probe, outside the event loop."""
    probes = []
    seen = []

    def fake_gpu_info():
        probes.append(1)
        return {"name": "GPU", "memory_total": 1024, "memory_used": 1, "utilization": 2}

    monkeypatch.setattr(production_miner, "get_gpu_info", fake_gpu_info)
    monkeypatch.setattr(production_miner, "send_heartbeat", lambda gpu_info=None: seen.append(("coord", gpu_info)))
    monkeypatch.setattr(
        production_miner, "send_pool_hub_heartbeat", lambda gpu_info=None: seen.append(("pool", gpu_info)) or "ok"
    )
    await production_miner._periodic_heartbeats(1000.0, 0.0, 0.0, 1000.0, [])
    assert probes == [1]
    assert seen == [
        ("coord", {"name": "GPU", "memory_total": 1024, "memory_used": 1, "utilization": 2}),
        ("pool", {"name": "GPU", "memory_total": 1024, "memory_used": 1, "utilization": 2}),
    ]


@pytest.mark.unit
def test_download_media_decodes_data_uri(tmp_path):
    """_download_media decodes a base64 data: URI and writes it to disk."""
    import base64

    dest = tmp_path / "output.bin"
    data = b"hello worker"
    uri = f"data:application/octet-stream;base64,{base64.b64encode(data).decode()}"
    production_miner._download_media(uri, str(dest))
    assert dest.read_bytes() == data


@pytest.mark.unit
def test_download_media_rejects_unsupported_schemes():
    """_download_media raises an error for unsupported URL schemes."""
    with pytest.raises(Exception, match="unsupported URL scheme"):
        production_miner._download_media("ftp://example.com/file.mp3", "/tmp/output.bin")


@pytest.mark.unit
@patch("production_miner.requests.post")
def test_run_whisper_calls_local_service(mock_post, tmp_path):
    """_run_whisper posts the audio file to the local Whisper service."""
    mock_post.return_value.json.return_value = {"text": "hello world"}
    mock_post.return_value.raise_for_status.return_value = None

    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fake audio")
    text = production_miner._run_whisper(str(audio), model="base")

    assert text == "hello world"
    mock_post.assert_called_once()
    call_args = mock_post.call_args
    assert call_args[0][0] == "http://127.0.0.1:8110/transcribe"


_TWO_OFFERS = [
    {
        "service_type": "whisper",
        "model": "base",
        "price": "0.001",
        "unit": "per_minute",
        "description": "offer-a",
    },
    {
        "service_type": "ffmpeg",
        "model": "h264-transcode",
        "price": "0.002",
        "unit": "per_minute",
        "description": "offer-b",
    },
]


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_publish_default_offers_one_nonce_per_cycle(mock_run, monkeypatch, caplog):
    """Sibling offers in one cycle must not share a nonce slot (MINER-OFFER-NONCE-1).

    Each `aitbc market offer` subprocess fetches the confirmed account nonce,
    which is blind to the mempool slot the previous sibling just occupied —
    so only one offer may submit per cycle; the rest defer to the next.
    """
    monkeypatch.setattr(production_miner, "DEFAULT_SOFTWARE_OFFERS", _TWO_OFFERS)
    mock_run.return_value = Mock(returncode=0, stdout="offer published tx=0xabc", stderr="")

    with caplog.at_level("INFO", logger="production_miner"):
        production_miner.publish_default_offers([])

    assert mock_run.call_count == 1
    assert "Deferring default offer ffmpeg/h264-transcode to next cycle" in caplog.text
    assert "Deferred 1 default offer(s) to next refresh" in caplog.text


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_publish_default_offers_no_defer_summary_when_clean(mock_run, monkeypatch, caplog):
    """All-unchanged (or all-skipped) cycles stay silent — the summary only
    marks cycles that actually deferred (Card 5 / #387 observability)."""
    monkeypatch.setattr(production_miner, "DEFAULT_SOFTWARE_OFFERS", _TWO_OFFERS)
    mock_run.return_value = Mock(returncode=0, stdout="identical active offer exists, skipping", stderr="")

    with caplog.at_level("INFO", logger="production_miner"):
        production_miner.publish_default_offers([])

    assert "Deferred" not in caplog.text


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_publish_default_offers_unchanged_does_not_consume_cycle(mock_run, monkeypatch):
    """An 'unchanged' offer submits no transaction and uses no nonce, so the
    next offer in the same cycle must still be attempted."""
    monkeypatch.setattr(production_miner, "DEFAULT_SOFTWARE_OFFERS", _TWO_OFFERS)
    mock_run.side_effect = [
        Mock(returncode=0, stdout="identical active offer exists, skipping", stderr=""),
        Mock(returncode=0, stdout="offer published tx=0xdef", stderr=""),
    ]

    production_miner.publish_default_offers([])

    assert mock_run.call_count == 2


@pytest.mark.unit
@patch("production_miner.subprocess.run")
def test_publish_default_offers_failure_does_not_consume_cycle(mock_run, monkeypatch):
    """A failed publish consumed no nonce slot — the sibling still runs."""
    monkeypatch.setattr(production_miner, "DEFAULT_SOFTWARE_OFFERS", _TWO_OFFERS)
    mock_run.side_effect = [
        Mock(returncode=1, stdout="", stderr="boom"),
        Mock(returncode=0, stdout="offer published tx=0x123", stderr=""),
    ]

    production_miner.publish_default_offers([])

    assert mock_run.call_count == 2


@pytest.mark.unit
def test_shop_access_headers_maps_payload_fields():
    """#1612: the miner forwards the job's shop-gate credential triple."""
    headers = production_miner._shop_access_headers(
        {"access_key": "ak-1", "access_secret": "s3", "market_job_id": "mkt-9"}, "coord-job-1"
    )
    assert headers == {"X-Access-Key": "ak-1", "X-Access-Secret": "s3", "X-Job-Id": "mkt-9"}


@pytest.mark.unit
def test_shop_access_headers_empty_without_pair():
    """A lone key or secret is not a credential — headers stay empty."""
    assert production_miner._shop_access_headers({"access_key": "ak-1"}, "j") == {}
    assert production_miner._shop_access_headers({}, "j") == {}


@pytest.mark.unit
@patch("production_miner.requests.post")
def test_run_whisper_forwards_access_headers(mock_post, tmp_path):
    """_run_whisper passes the credential headers through to the service."""
    mock_post.return_value.json.return_value = {"text": "ok"}
    mock_post.return_value.raise_for_status.return_value = None

    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"fake")
    production_miner._run_whisper(str(audio), access_headers={"X-Access-Key": "k", "X-Access-Secret": "s", "X-Job-Id": "j"})
    assert mock_post.call_args.kwargs["headers"]["X-Job-Id"] == "j"
