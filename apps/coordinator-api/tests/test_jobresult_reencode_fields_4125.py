"""#4125: reencode results must validate — the miner's #3680 deliverable
metadata (``ipfs_cid``/``output_file``) is part of the result contract.

``_execute_reencode`` uploads the paid output to island IPFS and reports the
CID plus the delivered filename in the result ``extra``. ``extra="forbid"``
(JOBRESULT-FREEFORM-1, #1816) rejected both keys → every reencode result
POST 422'd, the job stayed RUNNING and the miner retried until TTL while the
escrow sat locked.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aitbc.auth import create_access_token

from coordinator_api.schemas import JobResultSubmit


def _miner_headers(sub: str = "miner-1") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(sub, 'miner')}"}


# The exact shape production_miner._submit_success builds for a reencode job:
# ffmpeg summary keys + the #3680 IPFS deliverable metadata.
_REENCODE_RESULT = {
    "result": {
        "status": "completed",
        "output": "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi",
        "execution_time": 3.21,
        "gpu_used": True,
        "output_format": "mp3",
        "output_path": "/tmp/tmpxyz/output.mp3",
        "output_size_bytes": 48127,
        "stdout": "frame= 120",
        "stderr": "",
        "ipfs_cid": "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi",
        "output_file": "output.mp3",
    },
    "metrics": {"duration_ms": 3210},
}


@pytest.mark.unit
class TestReencodeResultSchema:
    def test_accepts_ipfs_cid_and_output_file(self) -> None:
        parsed = JobResultSubmit.model_validate(_REENCODE_RESULT)
        assert parsed.result.ipfs_cid == _REENCODE_RESULT["result"]["ipfs_cid"]
        assert parsed.result.output_file == "output.mp3"

    def test_fields_optional_for_other_job_types(self) -> None:
        parsed = JobResultSubmit.model_validate({"result": {"output": "x"}, "metrics": {}})
        assert parsed.result.ipfs_cid is None
        assert parsed.result.output_file is None

    def test_still_rejects_unknown_keys(self) -> None:
        body = {"result": {"output": "x", "ipfs_cid": "bafy", "bogus": 1}, "metrics": {}}
        with pytest.raises(ValidationError):
            JobResultSubmit.model_validate(body)


@pytest.mark.unit
class TestReencodeResultRouteValidation:
    def test_reencode_shape_passes_body_validation(self, client: TestClient) -> None:
        # A nonexistent job_id proves the body validated: the route answers
        # 404 job-not-found, not the 422 the forbidden keys used to raise.
        resp = client.post("/v1/miners/no-such-job/result", json=_REENCODE_RESULT, headers=_miner_headers())
        assert resp.status_code == 404
