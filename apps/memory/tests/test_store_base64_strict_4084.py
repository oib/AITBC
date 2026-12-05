"""AUDIT-MM-NON-STRICT-BASE64-SILENT-DATA-LOSS-1 (#4084).

``/v1/store`` decoded ``data`` with non-strict ``base64.b64decode``, which
silently discards every character outside the standard alphabet —
``SG*Vs$bG8=`` stored the same bytes as ``SGVsbG8=`` and ``----`` stored
three garbage bytes. The decode is now ``validate=True``: standard
alphabet only, and every malformed input answers the 400 the handler
already reserves for ``ValueError``.
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from memory_app.main import app  # noqa: E402


def _post_data(client: TestClient, data: str):
    return client.post("/v1/store", json={"owner": "b64-owner", "data": data, "tags": {}})


def test_valid_base64_still_stores() -> None:
    client = TestClient(app)
    resp = _post_data(client, base64.b64encode(b"hello").decode("ascii"))
    assert resp.status_code == 201, resp.text
    assert resp.json()["size"] == 5


@pytest.mark.parametrize(
    "data",
    [
        "----",  # url-safe alphabet is not the standard one
        "SG*Vs$bG8=",  # garbage chars used to be silently dropped
        "SGVs bG8=",  # embedded whitespace
        "SGVsbG8=\n",  # trailing newline
        "not base64 at all!!!",
    ],
)
def test_malformed_base64_answers_400(data: str) -> None:
    client = TestClient(app)
    resp = _post_data(client, data)
    assert resp.status_code == 400, f"{data!r} -> {resp.status_code}: {resp.text}"


def test_url_safe_payload_is_rejected() -> None:
    """Bytes whose standard encoding contains +// encode to -_ under
    urlsafe — the strict decoder refuses the url-safe spelling."""
    client = TestClient(app)
    urlsafe = base64.urlsafe_b64encode(b"\xfb\xff\xfe").decode("ascii")
    assert "-" in urlsafe or "_" in urlsafe  # sanity: this payload exercises the difference
    resp = _post_data(client, urlsafe)
    assert resp.status_code == 400
