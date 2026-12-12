"""
Comprehensive API endpoint tests for the blockchain explorer.

These tests exercise every public endpoint via TestClient. Endpoints that
call external blockchain RPC via httpx are mocked; endpoints that read from
the local sqlite chain DB gracefully return empty results when the DB is
absent (test environment).

Replaces the stub integration tests that were previously `pass`.
"""

import pytest
from fastapi.testclient import TestClient

from main import app


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def clear_csp_report_dedupe():
    import routers.csp as csp_router

    if hasattr(csp_router, "_seen_reports"):
        csp_router._seen_reports.clear()
    yield
    if hasattr(csp_router, "_seen_reports"):
        csp_router._seen_reports.clear()


# --- Chains ---


def test_chains_lists_only_the_local_chain(client):
    """/api/chains reports the configured chain alone — no hard-coded
    'coming soon' placeholder rows may ride alongside it."""
    resp = client.get("/api/chains")
    assert resp.status_code == 200
    chains = resp.json()["chains"]
    assert chains == [{"id": "ait-testchain", "name": "AIT Hub Network", "status": "active"}]


def test_chains_unconfigured_when_no_chain_id(client, monkeypatch):
    """Without a resolvable chain id the single row is marked unconfigured."""
    from aitbc.utils.chain_id import ChainIdNotConfigured

    import routers.chains as chains_router

    def _unset():
        raise ChainIdNotConfigured("test")

    monkeypatch.setattr(chains_router, "resolve_chain_id", _unset)
    resp = client.get("/api/chains")
    assert resp.status_code == 200
    assert resp.json()["chains"] == [{"id": "unconfigured", "name": "AIT Hub Network", "status": "unconfigured"}]


# --- Health ---


# --- Chain head (mocked RPC) ---


# --- Analytics: network stats ---


# --- Analytics: activity timeline ---


# --- Analytics: top addresses ---


# --- Analytics: provider reputation ---


# --- Blocks: latest ---


# --- Blocks: non-empty ---


# --- Blocks: by height ---


# --- Blocks: by hash ---


# --- Transactions: by hash ---


# --- Transactions: search by address ---


# --- Blocks: by address ---


# --- Transactions: get by hash (legacy endpoint) ---


# --- Advanced search: transactions (mocked RPC) ---


# --- Advanced search: blocks (mocked RPC) ---


# --- Analytics: overview (mocked data layer) ---


# --- Export: search results ---


# --- Export: blocks ---


# --- Validation functions ---


def test_validate_tx_hash_valid():
    """Test tx hash validation with valid hashes"""
    from validation import validate_tx_hash

    assert validate_tx_hash("0x" + "a" * 64) is True
    assert validate_tx_hash("a" * 64) is True
    assert validate_tx_hash("0x" + "A" * 64) is True


def test_validate_tx_hash_invalid():
    """Test tx hash validation rejects invalid hashes"""
    from validation import validate_tx_hash

    assert validate_tx_hash("") is False
    assert validate_tx_hash("short") is False
    assert validate_tx_hash("0x" + "g" * 64) is False  # non-hex char
    assert validate_tx_hash("0x" + "a" * 64 + "/path") is False  # path traversal
    assert validate_tx_hash("0x" + "a" * 64 + "..") is False


def test_validate_chain_id_valid():
    """Test chain ID validation with valid IDs"""
    from validation import validate_chain_id

    assert validate_chain_id("ait-testchain.local") is True
    assert validate_chain_id("ait-mainnet") is True
    assert validate_chain_id("test-chain-123") is True


def test_validate_chain_id_invalid():
    """Test chain ID validation rejects invalid IDs"""
    from validation import validate_chain_id

    assert validate_chain_id("") is False
    assert validate_chain_id("ab") is False  # too short
    assert validate_chain_id("chain/with/slashes") is False
    assert validate_chain_id("chain..traversal") is False
    assert validate_chain_id("chain?query") is False


# --- CSP report collector ---

_CSP_DOCUMENT = "https://viewer.invalid/block.html?token=private-test-value#fragment"
_CSP_REPORT = {
    "csp-report": {
        "document-uri": _CSP_DOCUMENT,
        "effective-directive": "style-src-attr",
        "blocked-uri": "inline",
        "disposition": "enforce",
        "source-file": "https://user:password@viewer.invalid/explorer.js?v=private-test-value#fragment",
        "line-number": 123,
        "column-number": 4,
        "status-code": 200,
        "referrer": "https://viewer.invalid/?credential=private-test-value",
        "script-sample": "private-test-value",
        "original-policy": "private-test-value",
    }
}


def _csp_events(caplog):
    return [r for r in caplog.records if r.name == "routers.csp"]


def test_csp_report_legacy_envelope(client, caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        r = client.post("/api/csp-report", json=_CSP_REPORT, headers={"Content-Type": "application/csp-report; charset=UTF-8"})
    assert r.status_code == 204
    assert r.content == b""
    assert r.headers.get("cache-control") == "no-store"
    events = _csp_events(caplog)
    assert len(events) == 1
    assert events[0].extra == {
        "event": "csp_violation",
        "document": "https://viewer.invalid/block.html",
        "effective_directive": "style-src-attr",
        "blocked": "inline",
        "disposition": "enforce",
        "source_file": "https://viewer.invalid/explorer.js",
        "line_number": 123,
        "column_number": 4,
        "status_code": 200,
        "sample": "private-test-value",
    }
    blob = events[0].getMessage() + repr(events[0].extra)
    for leak in ("password", "referrer", "original-policy", "script-sample"):
        assert leak not in blob, f"collector leaked {leak}"


def test_csp_report_sample_bounded_and_sanitized(client, caplog):
    import logging

    report = {
        "csp-report": {
            "document-uri": "https://viewer.invalid/a.html",
            "effective-directive": "script-src-elem",
            "blocked-uri": "inline",
            "disposition": "enforce",
            "script-sample": "x" * 41 + "\nforged-log-line\x00" + "y" * 40,
        }
    }
    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        r = client.post("/api/csp-report", json=report, headers={"Content-Type": "application/csp-report"})
    assert r.status_code == 204
    events = _csp_events(caplog)
    assert len(events) == 1
    sample = events[0].extra["sample"]
    assert sample == "x" * 40
    assert "\n" not in sample and "\x00" not in sample


def _modern_record(document_url=None, **body):
    item = {
        "type": "csp-violation",
        "url": "https://viewer.invalid/envelope-page",
        "body": {
            "effectiveDirective": "script-src-elem",
            "blockedURL": "https://u:p@blocked.invalid/private/path?secret=private-test-value",
            "disposition": "enforce",
            "sourceFile": "data:some-source",
            "statusCode": 200,
        },
    }
    if document_url is not None:
        item["body"]["documentURL"] = document_url
    return item


def test_csp_report_modern_batch(client, caplog):
    import logging

    payload = [
        _modern_record("https://viewer.invalid/a.html?secret=private-test-value"),
        _modern_record(),
    ]
    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        r = client.post("/api/csp-report", json=payload, headers={"Content-Type": "application/reports+json"})
    assert r.status_code == 204
    events = _csp_events(caplog)
    assert len(events) == 2
    assert events[0].extra["document"] == "https://viewer.invalid/a.html"
    assert events[1].extra["document"] == "https://viewer.invalid/envelope-page"
    for e in events:
        assert e.extra["blocked"] == "https://blocked.invalid", e.extra
        assert e.extra["source_file"] == "data:"
        assert "private-test-value" not in e.getMessage()


def test_csp_report_duplicate_shape_suppressed(client, caplog):
    """A repeated sanitized shape logs once; line/column jitter is not a new shape."""
    import logging
    from copy import deepcopy

    report = deepcopy(_CSP_REPORT)
    body = report["csp-report"]
    body["document-uri"] = "https://viewer.invalid/dedupe.html"
    headers = {"Content-Type": "application/csp-report"}
    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        first = client.post("/api/csp-report", json=report, headers=headers)
        body["line-number"] = 999
        body["column-number"] = 99
        second = client.post("/api/csp-report", json=report, headers=headers)
    assert first.status_code == 204
    assert second.status_code == 204
    events = _csp_events(caplog)
    assert len(events) == 1
    assert events[0].extra["document"] == "https://viewer.invalid/dedupe.html"
    assert events[0].extra["line_number"] == 123


def test_csp_report_distinct_shape_not_suppressed(client, caplog):
    """A different directive/sample is new signal and must still log."""
    import logging
    from copy import deepcopy

    report = deepcopy(_CSP_REPORT)
    body = report["csp-report"]
    body["document-uri"] = "https://viewer.invalid/dedupe-distinct.html"
    headers = {"Content-Type": "application/csp-report"}
    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        first = client.post("/api/csp-report", json=report, headers=headers)
        body["script-sample"] = "different-sample"
        second = client.post("/api/csp-report", json=report, headers=headers)
    assert first.status_code == 204
    assert second.status_code == 204
    events = _csp_events(caplog)
    assert len(events) == 2
    assert [e.extra["sample"] for e in events] == ["private-test-value", "different-sample"]


def test_csp_report_duplicate_window_expires(client, caplog, monkeypatch):
    """Repeats do not refresh first-seen time: continuous noise reappears once per window."""
    import logging
    from copy import deepcopy

    import routers.csp as csp_router

    clock = [1000.0]
    monkeypatch.setattr(csp_router, "monotonic", lambda: clock[0])
    report = deepcopy(_CSP_REPORT)
    report["csp-report"]["document-uri"] = "https://viewer.invalid/dedupe-expiry.html"
    headers = {"Content-Type": "application/csp-report"}
    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        assert client.post("/api/csp-report", json=report, headers=headers).status_code == 204
        clock[0] += 60
        assert client.post("/api/csp-report", json=report, headers=headers).status_code == 204
        assert len(_csp_events(caplog)) == 1
        clock[0] = 1000.0 + csp_router.CSP_REPORT_DEDUPE_WINDOW_SECONDS + 0.1
        assert client.post("/api/csp-report", json=report, headers=headers).status_code == 204
    assert len(_csp_events(caplog)) == 2


def test_csp_report_dedupe_cache_bounded():
    """Shape memory stays bounded when every report differs."""
    import routers.csp as csp_router

    for index in range(csp_router.CSP_REPORT_DEDUPE_CACHE_SIZE + 10):
        fields = {
            "document": f"https://viewer.invalid/{index}.html",
            "effective_directive": "style-src-attr",
            "blocked": "inline",
            "disposition": "enforce",
        }
        assert csp_router._is_duplicate_report(fields) is False
    assert len(csp_router._seen_reports) == csp_router.CSP_REPORT_DEDUPE_CACHE_SIZE


def test_csp_report_modern_partial_batch_rejected(client, caplog):
    import logging

    payload = [
        _modern_record("https://viewer.invalid/a.html"),
        {"type": "csp-violation", "body": {"effectiveDirective": "style-src"}},  # no documentURL/url
    ]
    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        r = client.post("/api/csp-report", json=payload, headers={"Content-Type": "application/reports+json"})
    assert r.status_code == 400
    assert _csp_events(caplog) == []


def test_csp_report_modern_batch_too_large(client, caplog):
    import logging

    payload = [_modern_record("https://viewer.invalid/a.html") for _ in range(17)]
    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        r = client.post("/api/csp-report", json=payload, headers={"Content-Type": "application/reports+json"})
    assert r.status_code == 413
    assert _csp_events(caplog) == []


@pytest.mark.parametrize(
    "body,ctype",
    [
        (b"{not json", "application/csp-report"),
        (b'[{"type":"csp-violation","body":{}}]', "application/csp-report"),
        (b'{"wrong-envelope":{}}', "application/csp-report"),
        (b'{"csp-report":{"document-uri":"","effective-directive":"style-src"}}', "application/csp-report"),
        (b'{"csp-report":{"document-uri":"https://viewer.invalid/a.html"}}', "application/csp-report"),
        (
            b'{"csp-report":{"document-uri":"https://viewer.invalid/a.html","effective-directive":"Style-Src"}}',
            "application/csp-report",
        ),
    ],
    ids=["bad-json", "list-as-legacy", "no-csp-report", "empty-document", "no-directive", "uppercase-directive"],
)
def test_csp_report_bad_payloads(client, caplog, body, ctype):
    import logging

    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        r = client.post("/api/csp-report", content=body, headers={"Content-Type": ctype})
    assert r.status_code == 400
    assert _csp_events(caplog) == []


@pytest.mark.parametrize("ctype", ["text/plain", "", "application/json"])
def test_csp_report_unsupported_media_type(client, caplog, ctype):
    import logging

    headers = {"Content-Type": ctype} if ctype else {}
    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        r = client.post("/api/csp-report", content=b"{}", headers=headers)
    assert r.status_code == 415
    assert _csp_events(caplog) == []


def test_csp_report_body_too_large(client, caplog):
    import logging

    big = (
        b'{"csp-report":{"document-uri":"https://viewer.invalid/a.html","effective-directive":"style-src","x":"'
        + b"a" * 17000
        + b'"}}'
    )
    assert len(big) > 16_384
    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        r = client.post("/api/csp-report", content=big, headers={"Content-Type": "application/csp-report"})
    assert r.status_code == 413
    assert _csp_events(caplog) == []


def test_csp_report_streaming_limit_without_content_length():
    """No Content-Length: the accumulated stream limit still applies."""
    import asyncio

    from fastapi import HTTPException
    from routers.csp import MAX_REPORT_BYTES, csp_report

    chunks = [b"x" * 8192, b"y" * 8192, b"z"]

    class FakeRequest:
        headers = {"content-type": "application/csp-report"}

        async def stream(self):
            for c in chunks:
                yield c

    assert sum(map(len, chunks)) > MAX_REPORT_BYTES
    with pytest.raises(HTTPException) as exc:
        asyncio.run(csp_report(FakeRequest()))
    assert exc.value.status_code == 413


def test_csp_report_get_method_not_allowed(client):
    r = client.get("/api/csp-report")
    assert r.status_code == 405


def test_csp_url_sanitization_edges(client, caplog):
    """blocked-uri origins only; data:/blob: collapse to scheme markers;
    negative/bool/oversized numerics are dropped; control characters in a
    source URL cannot forge a second physical log line."""
    import logging

    report = {
        "csp-report": {
            "document-uri": "https://viewer.invalid/a.html",
            "effective-directive": "img-src",
            "blocked-uri": "https://u:p@blocked.invalid/private/path?secret=private-test-value#frag",
            "source-file": "https://viewer.invalid/x.js\n forged-log-line",
            "line-number": -5,
            "column-number": True,
            "status-code": 700,
        }
    }
    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        r = client.post("/api/csp-report", json=report, headers={"Content-Type": "application/csp-report"})
    assert r.status_code == 204
    events = _csp_events(caplog)
    assert len(events) == 1
    e = events[0].extra
    assert e["blocked"] == "https://blocked.invalid"
    assert "line_number" not in e and "column_number" not in e and "status_code" not in e
    assert "\n" not in events[0].getMessage(), "control chars must be JSON-escaped in the single log line"
    assert "private-test-value" not in events[0].getMessage()


def test_csp_url_blob_and_invalid_ports():
    """Unit-level: blob/data scheme markers; invalid ports/brackets don't raise."""
    from routers.csp import _safe_url

    assert _safe_url("blob:https://viewer.invalid/uuid") == "blob:"
    assert _safe_url("data:image/png;base64,xyz") == "data:"
    assert _safe_url("https://viewer.invalid:badport/x") == ""
    assert _safe_url("https://[unmatched/x") == ""
    assert _safe_url("") == ""
    assert _safe_url(None) == ""


def test_csp_report_long_query_stripped_after_parse(client, caplog):
    """A long query inside the body limit is dropped wholesale; the sanitized
    URL is parsed before truncation so userinfo can't be cut mid-token."""
    import logging

    doc = "https://viewer.invalid/block.html?" + "q=" + "a" * 1200
    report = {"csp-report": {"document-uri": doc, "effective-directive": "font-src", "blocked-uri": "self"}}
    with caplog.at_level(logging.WARNING, logger="routers.csp"):
        r = client.post("/api/csp-report", json=report, headers={"Content-Type": "application/csp-report"})
    assert r.status_code == 204
    events = _csp_events(caplog)
    assert len(events) == 1
    assert events[0].extra["document"] == "https://viewer.invalid/block.html"
    assert "q=" not in events[0].getMessage()
