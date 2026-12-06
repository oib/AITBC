"""#4303: the public RPC must answer 422 — not 500 — when a JSON body carries
a literal ``Infinity`` alongside a missing required field.

``AIJobRequest.nonce`` is ``int``: a literal ``Infinity`` fails int parsing and
the validation error echoes the non-finite ``input`` value. Starlette's
JSONResponse uses ``allow_nan=False``, so without
``register_request_validation_error_handler`` the 422 itself dies as a 500 —
on the public RPC's write surface.
"""

import pytest

pytest.importorskip("fastapi", reason="blockchain-node dependencies not installed")

from fastapi.testclient import TestClient  # noqa: E402


def test_ai_submit_infinity_plus_missing_field_is_422():
    from aitbc_chain.app import create_app

    body = b'{"job_type":"text","prompt":"hi","payment":1.0,"signature":"0xdeadbeef","nonce":Infinity}'
    with TestClient(create_app()) as client:
        resp = client.post(
            "/v1/ai/submit",
            content=body,
            headers={"Content-Type": "application/json"},
        )
    assert resp.status_code == 422, f"{resp.status_code}: {resp.text[:300]}"
    resp.json()  # the 422 body itself must serialize
