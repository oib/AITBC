"""AUDIT-MINER pins: #3680 a paid reencode job must deliver the re-encoded
media — the ffmpeg output is uploaded to island IPFS before the temp dir is
removed and the job result carries the CID, not ffmpeg's stderr.

Pre-fix: ``_execute_reencode`` wrote ``output.<fmt>`` inside a
``TemporaryDirectory``, let the context manager delete it, and submitted
``summary["stderr"]`` as the result — the buyer paid for media they never
received.
"""

import os

import production_miner as pm
import pytest


def _job(fmt="mp4"):
    return {
        "job_id": "j-reenc",
        "payload": {"type": "reencode", "url": "https://example.com/v.mp4", "output_format": fmt},
    }


def _stub_pipeline(monkeypatch, ffmpeg_writes=True):
    """Stub download/ffmpeg; ffmpeg writes a real output file when asked."""
    captured = {}

    def fake_ffmpeg(input_path, output_path, output_format=None):
        captured["output_path"] = output_path
        if ffmpeg_writes:
            with open(output_path, "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        return {
            "output_format": output_format,
            "output_path": output_path,
            "output_size_bytes": 84,
            "stdout": "",
            "stderr": "ffmpeg-log-tail",
        }

    monkeypatch.setattr(pm, "_download_media", lambda url, dest: None)
    monkeypatch.setattr(pm, "_run_ffmpeg", fake_ffmpeg)
    monkeypatch.setattr(pm, "get_gpu_info", lambda: None)
    return captured


@pytest.mark.unit
def test_reencode_result_is_ipfs_cid_not_stderr(monkeypatch):
    """The submitted output is the uploaded CID; stderr moves to extra."""
    _stub_pipeline(monkeypatch)
    uploads = []

    def fake_add(path, filename):
        uploads.append((path, filename, os.path.exists(path)))
        return "bafyReencodedMedia"

    monkeypatch.setattr(pm, "_ipfs_add_file", fake_add)
    submitted = []
    monkeypatch.setattr(pm, "submit_result", lambda jid, res: submitted.append((jid, res)))

    assert pm.execute_job(_job(), []) is True
    assert len(uploads) == 1
    path, filename, existed_at_upload = uploads[0]
    assert filename == "output.mp4"
    assert existed_at_upload, "upload must run while the temp file still exists"
    assert not os.path.exists(path), "temp dir is gone after the job — output lived only via IPFS"

    result = submitted[0][1]["result"]
    assert result["status"] == "completed"
    assert result["output"] == "bafyReencodedMedia"
    assert result["output"] != "ffmpeg-log-tail"
    assert result["ipfs_cid"] == "bafyReencodedMedia"
    assert result["output_file"] == "output.mp4"
    assert result["output_size_bytes"] == 84


@pytest.mark.unit
def test_reencode_upload_failure_fails_job(monkeypatch):
    """No silent stderr fallback: if the upload fails the paid job fails."""
    _stub_pipeline(monkeypatch)

    def boom(path, filename):
        raise RuntimeError("ipfs daemon down")

    monkeypatch.setattr(pm, "_ipfs_add_file", boom)
    submitted = []
    monkeypatch.setattr(pm, "submit_result", lambda jid, res: submitted.append((jid, res)))

    assert pm.execute_job(_job(), []) is False
    assert submitted[0][1]["result"]["status"] == "failed"
    assert "ipfs daemon down" in submitted[0][1]["result"]["error"]


@pytest.mark.unit
def test_reencode_missing_output_file_fails_upload(monkeypatch):
    """ffmpeg 'succeeding' without writing output must not submit a CID."""
    _stub_pipeline(monkeypatch, ffmpeg_writes=False)
    submitted = []
    monkeypatch.setattr(pm, "submit_result", lambda jid, res: submitted.append((jid, res)))

    # Real _ipfs_add_file opens the path — a missing file raises → job fails.
    assert pm.execute_job(_job(), []) is False
    assert submitted[0][1]["result"]["status"] == "failed"
