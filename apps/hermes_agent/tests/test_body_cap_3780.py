"""Pins for AUDIT-HE-ANON-BODY-PARSED-BEFORE-GATE-1 (#3780).

An anonymous POST /run had its whole JSON body buffered and parsed before
require_job_access answered 401, while node2's nginx admitted 50 MB bodies
on /hermes/ — the longest valid prompt is 100,000 chars (~600 KiB
worst-case JSON).

Desired behaviour: the service rejects missing, invalid, or oversized declared
body metadata before routing/auth/body-parse. The shipped nginx example pins
live in tests/unit/test_hermes_proxy_limits_3780.py.
"""

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest
from starlette.requests import Request


_MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"

_spec = importlib.util.spec_from_file_location("aitbc_hermes_main_3780", _MAIN_PATH)
hermes = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["aitbc_hermes_main_3780"] = hermes
_spec.loader.exec_module(hermes)


def test_oversized_body_rejected_before_auth():
    """No credentials + Content-Length over the cap -> 413, not 401/503:
    the middleware must answer before require_job_access or body parsing."""
    from fastapi.testclient import TestClient

    client = TestClient(hermes.app)
    body = b'{"prompt": "' + b"a" * (800 * 1024) + b'"}'
    r = client.post("/run", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 413, f"oversized anonymous body answered {r.status_code}"


def test_small_body_reaches_the_gate():
    """A normal-sized body is not eaten by the cap — it proceeds to the
    auth/config gates (whatever they answer, it must not be 413)."""
    from fastapi.testclient import TestClient

    client = TestClient(hermes.app)
    r = client.post("/run", json={"prompt": "hello"})
    assert r.status_code != 413


def test_cap_covers_worst_case_prompt():
    """The cap must admit the largest legitimate body: 100,000 chars of
    control characters JSON-escape to ~6 bytes each (~600 KiB)."""
    assert hermes._MAX_REQUEST_BODY_BYTES >= 600 * 1024  # noqa: SLF001
    assert hermes._MAX_REQUEST_BODY_BYTES <= 1024 * 1024  # noqa: SLF001


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([], 411),
        ([(b"transfer-encoding", b"chunked")], 411),
        ([(b"transfer-encoding", b"chunked"), (b"content-length", b"10")], 411),
        ([(b"content-length", b"-1")], 400),
        ([(b"content-length", b"abc")], 400),
        ([(b"content-length", b"1, 2")], 400),
        ([(b"content-length", b"1"), (b"content-length", b"1")], 400),
    ],
)
def test_rejects_unbounded_or_invalid_length_before_body(headers, expected):
    """Malformed or absent length metadata is rejected before any body read."""
    request = Request({"type": "http", "method": "POST", "headers": headers})
    downstream_called = False

    async def downstream(_request):
        nonlocal downstream_called
        downstream_called = True
        return object()

    result = asyncio.run(hermes._reject_oversized_bodies(request, downstream))  # noqa: SLF001

    assert getattr(result, "status_code", None) == expected
    assert downstream_called is False
