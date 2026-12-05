"""Pins for scripts/testing/anvil_blockscout_shim.py (#4127).

The sandbox mesh has an anvil chain impersonating Sepolia but no
Blockscout-compatible explorer, so ``aitbc eth transfers`` could only
verify its connection-refused path. The shim serves the two /api/v2
endpoints the CLI consumes, backed by plain Ethereum JSON-RPC. These
tests run a canned JSON-RPC backend and the real shim HTTP server
end-to-end and pin the response contract ``normalize_address_txs`` /
``fetch_transfers`` rely on.
"""

import importlib.util
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIM_PATH = REPO_ROOT / "scripts" / "testing" / "anvil_blockscout_shim.py"

spec = importlib.util.spec_from_file_location("anvil_blockscout_shim", SHIM_PATH)
shim = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(shim)

ALICE = "0x" + "a1" * 20
BOB = "0x" + "b2" * 20
CAROL = "0x" + "c3" * 20

TS = 0x65970000  # fixed epoch for deterministic ISO timestamps


def _tx(hash_, frm, to, value, gas_price="0x3b9aca00"):
    return {
        "hash": hash_,
        "from": frm,
        "to": to,
        "value": hex(value),
        "gas": "0x5208",
        "gasPrice": gas_price,
        "input": "0x",
    }


def _block(number, txs):
    return {"number": hex(number), "timestamp": hex(TS + number), "transactions": txs}


# block 1: bob -> alice (in); block 2: alice -> bob (out) + carol -> bob (other);
# block 3: alice -> alice self-transfer that FAILED on-chain.
TX_IN = _tx("0x" + "11" * 32, BOB, ALICE, 5)
TX_OUT = _tx("0x" + "22" * 32, ALICE, BOB, 7, gas_price="0x2540be400")
TX_OTHER = _tx("0x" + "33" * 32, CAROL, BOB, 9)
TX_SELF_FAIL = _tx("0x" + "44" * 32, ALICE, ALICE, 3)

BLOCKS = {
    0: _block(0, []),
    1: _block(1, [TX_IN]),
    2: _block(2, [TX_OUT, TX_OTHER]),
    3: _block(3, [TX_SELF_FAIL]),
}

RECEIPTS = {
    TX_IN["hash"]: {"status": "0x1", "gasUsed": "0x5208", "effectiveGasPrice": "0x3b9aca00"},
    TX_OUT["hash"]: {"status": "0x1", "gasUsed": "0x5208", "effectiveGasPrice": "0x2540be400"},
    TX_OTHER["hash"]: {"status": "0x1", "gasUsed": "0x5208", "effectiveGasPrice": "0x3b9aca00"},
    TX_SELF_FAIL["hash"]: {"status": "0x0", "gasUsed": "0x5208", "effectiveGasPrice": "0x3b9aca00"},
}


class _FakeRpcHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(length) or b"{}")
        method, params = req.get("method"), req.get("params") or []
        if method == "eth_blockNumber":
            result = hex(max(BLOCKS))
        elif method == "eth_getBlockByNumber":
            result = BLOCKS.get(int(str(params[0]), 16))
        elif method == "eth_getTransactionReceipt":
            result = RECEIPTS.get(params[0])
        else:
            result = None
        body = json.dumps({"jsonrpc": "2.0", "id": req.get("id"), "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture()
def servers():
    rpc_http = ThreadingHTTPServer(("127.0.0.1", 0), _FakeRpcHandler)
    rpc_thread = threading.Thread(target=rpc_http.serve_forever, daemon=True)
    rpc_thread.start()
    rpc_url = f"http://127.0.0.1:{rpc_http.server_address[1]}"

    shim_server = ThreadingHTTPServer(("127.0.0.1", 0), shim.make_handler(shim.EthRpc(rpc_url)))
    shim_thread = threading.Thread(target=shim_server.serve_forever, daemon=True)
    shim_thread.start()
    base = f"http://127.0.0.1:{shim_server.server_address[1]}"
    yield base, rpc_url
    shim_server.shutdown()
    rpc_http.shutdown()


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _items(base, path):
    code, doc = _get(f"{base}{path}")
    assert code == 200, doc
    assert set(doc) == {"items", "next_page_params"}
    assert doc["next_page_params"] is None  # single-page contract
    return doc["items"]


class TestAddressTransactions:
    def test_filter_to_returns_incoming_only(self, servers):
        base, _ = servers
        items = _items(base, f"/api/v2/addresses/{ALICE}/transactions?filter=to")
        hashes = {i["hash"] for i in items}
        # incoming + the self-transfer (to==alice); outgoing excluded
        assert hashes == {TX_IN["hash"], TX_SELF_FAIL["hash"]}

    def test_filter_from_returns_outgoing_only(self, servers):
        base, _ = servers
        items = _items(base, f"/api/v2/addresses/{ALICE}/transactions?filter=from")
        hashes = {i["hash"] for i in items}
        assert hashes == {TX_OUT["hash"], TX_SELF_FAIL["hash"]}

    def test_no_filter_returns_all_touching(self, servers):
        base, _ = servers
        items = _items(base, f"/api/v2/addresses/{ALICE}/transactions")
        hashes = {i["hash"] for i in items}
        assert hashes == {TX_IN["hash"], TX_OUT["hash"], TX_SELF_FAIL["hash"]}
        # carol->bob never touches alice
        assert TX_OTHER["hash"] not in hashes

    def test_item_shape_matches_cli_contract(self, servers):
        base, _ = servers
        items = _items(base, f"/api/v2/addresses/{ALICE}/transactions?filter=from")
        by_hash = {i["hash"]: i for i in items}
        ok = by_hash[TX_OUT["hash"]]
        assert ok["from"]["hash"] == ALICE.lower()
        assert ok["to"]["hash"] == BOB.lower()
        assert ok["block_number"] == 2
        assert ok["timestamp"].endswith("Z")
        assert ok["value"] == str(7)
        assert ok["gas_used"] == str(0x5208)
        assert ok["gas_price"] == str(0x2540BE400)
        assert ok["status"] == "ok"
        failed = by_hash[TX_SELF_FAIL["hash"]]
        assert failed["status"] == "error"
        # newest first
        assert [i["block_number"] for i in items] == sorted((i["block_number"] for i in items), reverse=True)

    def test_case_insensitive_address(self, servers):
        base, _ = servers
        items = _items(base, f"/api/v2/addresses/{ALICE.upper().replace('0X', '0x')}/transactions")
        assert {i["hash"] for i in items} == {TX_IN["hash"], TX_OUT["hash"], TX_SELF_FAIL["hash"]}


class TestInternalTransactions:
    def test_always_empty_page(self, servers):
        base, _ = servers
        items = _items(base, f"/api/v2/addresses/{ALICE}/internal-transactions")
        assert items == []


class TestRouting:
    def test_healthz(self, servers):
        base, _ = servers
        code, doc = _get(f"{base}/healthz")
        assert code == 200 and doc["status"] == "ok"

    def test_unknown_route_404(self, servers):
        base, _ = servers
        code, _ = _get(f"{base}/api/v2/addresses/{ALICE}/tokens")
        assert code == 404

    def test_malformed_address_404(self, servers):
        base, _ = servers
        code, _ = _get(f"{base}/api/v2/addresses/not-an-address/transactions")
        assert code == 404

    def test_bad_filter_400(self, servers):
        base, _ = servers
        code, doc = _get(f"{base}/api/v2/addresses/{ALICE}/transactions?filter=bogus")
        assert code == 400 and "filter" in doc["message"]

    def test_rpc_failure_is_502(self):
        dead = shim.EthRpc("http://127.0.0.1:1")  # nothing listens on port 1
        server = ThreadingHTTPServer(("127.0.0.1", 0), shim.make_handler(dead))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            code, doc = _get(f"{base}/api/v2/addresses/{ALICE}/transactions")
            assert code == 502
        finally:
            server.shutdown()
