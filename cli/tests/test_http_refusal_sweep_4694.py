"""AITBCHTTP-REFUSAL-SWEEP-1 (#4694): HTTP 4xx/5xx answers must read as
refusals, not outages, at every ``AITBCHTTPClient`` call site.

``AITBCHTTPClient`` wraps ``raise_for_status`` HTTPError into ``NetworkError``
for answered requests too, so a bare ``except NetworkError`` that prints
"Cannot reach"/"unavailable" misdiagnoses a live-but-refusing service. These
pins cover the shared wording helpers added across the swept commands —
the per-site #4680/#4687 pattern applied sweep-wide.
"""

import requests


def _http_error(status: int, detail: str = "nope"):
    """A NetworkError wrapping an answered HTTPError, as AITBCHTTPClient raises."""
    from aitbc_cli.utils.http_client import NetworkError

    resp = requests.Response()
    resp.status_code = status
    resp._content = f'{{"detail": "{detail}"}}'.encode()
    resp.headers["Content-Type"] = "application/json"
    try:
        raise NetworkError(f"GET request failed: {status} Error") from requests.HTTPError(f"{status} Error", response=resp)
    except NetworkError as e:
        return e


def _transport_error():
    from aitbc_cli.utils.http_client import NetworkError

    return NetworkError("connection refused")


# -- pure message helpers -------------------------------------------------


def test_chain_node_connect_message_refusal_vs_outage():
    from aitbc_cli.commands.chain import _node_connect_message

    msg = _node_connect_message("http://n:8202", _http_error(503, "chain paused"))
    assert "refused" in msg and "HTTP 503" in msg and "chain paused" in msg
    assert "Cannot connect" not in msg

    msg = _node_connect_message("http://n:8202", _transport_error())
    assert "Cannot connect to node at http://n:8202" in msg


def test_island_node_rpc_error_refusal_vs_outage():
    from aitbc_cli.commands.node.island import _node_rpc_error

    msg = _node_rpc_error("http://n:8202", _http_error(403, "bad key"))
    assert "refused" in msg and "HTTP 403" in msg and "bad key" in msg

    msg = _node_rpc_error("http://n:8202", _transport_error(), "Cannot connect to node")
    assert msg.startswith("Cannot connect to node at http://n:8202")


def test_node_bridge_connect_error_refusal_vs_outage():
    from aitbc_cli.commands.node.bridge import _node_connect_error

    msg = _node_connect_error("http://n:8202", _http_error(500, "boom"))
    assert "refused" in msg and "HTTP 500" in msg

    msg = _node_connect_error("http://n:8202", _transport_error())
    assert "Cannot connect to blockchain node" in msg


def test_messaging_rpc_unavailable_message_refusal_vs_outage():
    from aitbc_cli.commands.messaging import _rpc_unavailable_message

    msg = _rpc_unavailable_message("http://n:8202", _http_error(404, "no such topic"))
    assert "refused" in msg and "HTTP 404" in msg and "no such topic" in msg
    assert "unavailable" not in msg.lower().replace("unavailable_message", "")

    msg = _rpc_unavailable_message("http://n:8202", _transport_error())
    assert "Blockchain RPC unavailable at http://n:8202" in msg


def test_transactions_failure_messages_refusal_vs_outage():
    from aitbc_cli.commands.transactions import _explorer_failure_message, _rpc_failure_message

    msg = _explorer_failure_message(_http_error(502, "bad gateway"))
    assert "refused" in msg and "HTTP 502" in msg
    assert "unavailable" not in msg
    msg = _explorer_failure_message(_transport_error())
    assert "Explorer API unavailable" in msg

    msg = _rpc_failure_message(_http_error(429, "slow down"))
    assert "refused" in msg and "HTTP 429" in msg
    msg = _rpc_failure_message(_transport_error())
    assert "RPC unavailable" in msg


def test_explorer_failure_refusal_vs_outage():
    from aitbc_cli.commands.explorer import _explorer_failure

    msg = _explorer_failure(_http_error(403, "forbidden"), "custom 404 text")
    assert "refused" in msg and "HTTP 403" in msg
    # 404 still honours the caller's not-found wording
    assert _explorer_failure(_http_error(404), "custom 404 text") == "custom 404 text"
    assert "unavailable" in _explorer_failure(_transport_error())


# -- stateful probes -------------------------------------------------------


def test_sync_hub_divergence_distinguishes_refusal(monkeypatch):
    import aitbc_cli.commands.sync as sync

    class _RefusingClient:
        def __init__(self, *a, **kw):
            pass

        def get(self, *a, **kw):
            raise _http_error(503, "hub paused")

        def close(self):
            pass

    monkeypatch.setattr(sync, "AITBCHTTPClient", _RefusingClient)
    status = sync._hub_divergence_status("http://hub:8202", None, 10, "0xabc", 5)
    assert status["divergence"] == "HUB_REFUSED (HTTP 503)"


def test_system_health_probe_distinguishes_refusal(monkeypatch):
    import aitbc_cli.commands.system as system

    class _RefusingClient:
        def __init__(self, *a, **kw):
            pass

        def get(self, *a, **kw):
            raise _http_error(503, "starting")

        def post(self, *a, **kw):
            raise _http_error(503, "starting")

    monkeypatch.setattr(system, "AITBCHTTPClient", _RefusingClient)
    reachable, note = system._check_http_health("127.0.0.1", 9999, "/health", "GET")
    assert reachable is False
    assert "refused" in note and "HTTP 503" in note
    assert "not reachable" not in note


def test_system_health_probe_transport_still_unreachable(monkeypatch):
    import aitbc_cli.commands.system as system

    class _DeadClient:
        def __init__(self, *a, **kw):
            pass

        def get(self, *a, **kw):
            raise _transport_error()

        def post(self, *a, **kw):
            raise _transport_error()

    monkeypatch.setattr(system, "AITBCHTTPClient", _DeadClient)
    reachable, note = system._check_http_health("127.0.0.1", 9999, "/health", "GET")
    assert reachable is False
    assert "not reachable" in note


def test_event_bridge_status_refusal_vs_outage(monkeypatch):
    """bridge/_helpers uses raw httpx — an HTTPStatusError is a refusal."""
    import httpx

    import aitbc_cli.commands.bridge._helpers as helpers

    resp = httpx.Response(503, request=httpx.Request("GET", "http://x"))
    monkeypatch.setattr(
        helpers.httpx,
        "get",
        lambda *a, **kw: (_ for _ in ()).throw(httpx.HTTPStatusError("503", request=resp.request, response=resp)),
    )
    status = helpers._event_bridge_status()
    assert status["status"] == "refused (HTTP 503)"
    assert status["bridge_status"] == "inactive"

    monkeypatch.setattr(
        helpers.httpx,
        "get",
        lambda *a, **kw: (_ for _ in ()).throw(httpx.ConnectError("refused", request=httpx.Request("GET", "http://x"))),
    )
    status = helpers._event_bridge_status()
    assert status["status"].startswith("unreachable")
