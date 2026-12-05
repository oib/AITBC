"""
Contract tests for AITBC blockchain RPC interactions.
Tests verify that the blockchain RPC API maintains expected contracts and behaviors.

These are *live-node* contract tests: they require a blockchain RPC actually
listening on ``localhost:8202`` and skip explicitly when nothing answers —
they must never pass vacuously against an absent or broken server (#4132).
When a node is up the assertions are strict: routes the node serves must
answer 200, entity lookups that cannot exist must answer a well-formed 404,
and server errors fail the contract.
"""

import httpx
import pytest


class BlockchainRPCContract:
    """
    Contract definition for blockchain RPC API.
    Defines expected behavior and response formats.
    """

    BASE_URL = "http://localhost:8202"

    # Expected response structures
    BLOCK_RESPONSE_SCHEMA = {"height": int, "hash": str, "parent_hash": str, "timestamp": int, "transactions": list}

    TRANSACTION_RESPONSE_SCHEMA = {"hash": str, "from": str, "to": str, "value": str, "nonce": int, "gas": int}

    ACCOUNT_RESPONSE_SCHEMA = {"address": str, "balance": int, "nonce": int}

    STATUS_RESPONSE_SCHEMA = {"syncing": bool, "current_block": int, "highest_block": int, "peers": int}


def _probe_node() -> None:
    """Skip the whole module unless a blockchain RPC answers on :8202.

    Only transport-level failures skip — any HTTP response (even an error
    status) means something is listening and the strict assertions below
    decide whether it honours the contract.
    """
    try:
        httpx.get(f"{BlockchainRPCContract.BASE_URL}/rpc/head", timeout=5.0)
    except httpx.HTTPError as exc:
        pytest.skip(
            f"no blockchain RPC node listening on {BlockchainRPCContract.BASE_URL} "
            f"({exc.__class__.__name__}) — contract suite requires a live node"
        )


@pytest.fixture(scope="module", autouse=True)
def _live_node_required():
    _probe_node()


def _require_ok(response: httpx.Response, what: str) -> dict:
    """Routes the node serves must answer 200 — a 404 here means the route
    or the chain data is missing, which is a contract violation, not an
    acceptable outcome (#4132)."""
    assert response.status_code == 200, f"{what}: expected 200, got {response.status_code}: {response.text[:200]}"
    return response.json()


def _head_height(client: httpx.Client, rpc_url: str) -> int:
    head = _require_ok(client.get(f"{rpc_url}/rpc/head"), "GET /rpc/head")
    height = head.get("height")
    assert isinstance(height, int) and height >= 0, f"head height malformed: {head!r}"
    return height


def _first_sealed_tx_hash(client: httpx.Client, rpc_url: str) -> str | None:
    """Best-effort discovery of a transaction the chain actually holds, via
    the head block's transaction list. None when the head block is empty."""
    height = _head_height(client, rpc_url)
    block = _require_ok(client.get(f"{rpc_url}/rpc/blocks/{height}"), f"GET /rpc/blocks/{height}")
    txs = block.get("transactions") or []
    for tx in txs:
        h = tx.get("tx_hash") or tx.get("hash")
        if isinstance(h, str) and h:
            return h
    return None


@pytest.mark.contract
class TestBlockchainRPCContracts:
    """Contract tests for blockchain RPC endpoints"""

    @pytest.fixture
    def client(self):
        """HTTP client for blockchain RPC"""
        return httpx.Client(timeout=30.0)

    @pytest.fixture
    def rpc_url(self):
        """Blockchain RPC base URL"""
        return BlockchainRPCContract.BASE_URL

    def test_get_block_contract(self, client, rpc_url):
        """
        Test contract for getting a block by height.

        Contract:
        - GET /rpc/blocks/{height} returns the head block (a height the
          chain provably holds — no 404 allowance for a served route)
        - Response contains height, hash, timestamp, transactions
        - Height is a non-negative integer matching the request
        """
        height = _head_height(client, rpc_url)
        data = _require_ok(client.get(f"{rpc_url}/rpc/blocks/{height}"), f"GET /rpc/blocks/{height}")

        assert isinstance(data, dict), "Response should be a dictionary"
        for field in ("height", "hash", "timestamp", "transactions"):
            assert field in data, f"Missing required field: {field}"
        assert data["height"] == height, "Returned block height must match the request"
        assert isinstance(data["height"], int) and data["height"] >= 0
        assert isinstance(data["hash"], str) and data["hash"], "Hash should be a non-empty string"
        assert isinstance(data["transactions"], list), "transactions should be a list"

    def test_get_head_block_contract(self, client, rpc_url):
        """
        Test contract for getting the head block.

        Contract:
        - GET /rpc/head returns 200 with height and hash — the route is
          served, so a 404 (e.g. from a server that 404s everything) fails
        """
        data = _require_ok(client.get(f"{rpc_url}/rpc/head"), "GET /rpc/head")

        assert "height" in data, "Missing height field"
        assert "hash" in data, "Missing hash field"
        assert isinstance(data["height"], int) and data["height"] >= 0, "Height should be a non-negative integer"
        assert isinstance(data["hash"], str) and data["hash"], "Hash should be a non-empty string"

    def test_get_transaction_contract(self, client, rpc_url):
        """
        Test contract for getting a transaction by hash.

        Contract:
        - A hash the chain holds returns 200 with a matching tx_hash
        - A hash it cannot hold returns a well-formed 404 — never a 200
          for the wrong entity and never a 5xx
        """
        known_hash = _first_sealed_tx_hash(client, rpc_url)
        if known_hash is not None:
            data = _require_ok(client.get(f"{rpc_url}/rpc/transaction/{known_hash}"), f"GET /rpc/transaction/{known_hash}")
            assert data.get("tx_hash") == known_hash, "Transaction hash should match request"

        # Entity-level 404 is the contract for a hash the chain does not
        # have — asserted strictly (a fake server 404ing every route still
        # passes this leg, which is why the served-route tests above exist).
        unknown_hash = "0x" + "0" * 64
        response = client.get(f"{rpc_url}/rpc/transaction/{unknown_hash}")
        assert response.status_code == 404, (
            f"unknown transaction should 404, got {response.status_code}: {response.text[:200]}"
        )
        body = response.json()
        assert isinstance(body, dict) and body.get("detail"), "404 should carry an error detail"

    def test_get_account_balance_contract(self, client, rpc_url):
        """
        Test contract for getting account information.

        Contract:
        - /rpc/accounts lists real accounts; /rpc/account/{address} on one
          of them returns 200 with the matching address — no 404 allowance
          for a served route with a known-existing entity
        """
        listing = _require_ok(client.get(f"{rpc_url}/rpc/accounts?limit=1"), "GET /rpc/accounts")
        accounts = listing.get("accounts") or []
        if not accounts:
            pytest.skip("chain reports zero accounts — no entity to look up")

        address = accounts[0].get("address")
        assert isinstance(address, str) and address, "account listing must carry an address"

        data = _require_ok(client.get(f"{rpc_url}/rpc/account/{address}"), f"GET /rpc/account/{address}")
        assert isinstance(data, dict), "Response should be a dictionary"
        assert data.get("address") == address, "Address should match request"
        if "balance" in data:
            assert isinstance(data["balance"], int | str), "Balance should be integer or string"
        if "nonce" in data:
            assert isinstance(data["nonce"], int), "Nonce should be an integer"

    def test_send_transaction_contract(self, client, rpc_url):
        """
        Test contract for sending a transaction.

        Contract:
        - POST /rpc/transaction validates the payload: 200 on accept,
          4xx on rejection — a 500 is a server error and fails the contract
        """
        tx_payload = {
            "from": "0x" + "a" * 40,
            "to": "0x" + "b" * 40,
            "value": "1000000000000000000",  # 1 ETH in wei
            "nonce": 0,
            "gas": 21000,
        }

        response = client.post(f"{rpc_url}/rpc/transaction", json=tx_payload)

        assert response.status_code in (200, 400, 404, 422), (
            f"transaction submit should answer 2xx/4xx, got {response.status_code}: {response.text[:200]}"
        )

        if response.status_code == 200:
            data = response.json()
            assert "hash" in data or "tx_hash" in data, "Missing transaction hash in response"

    def test_get_peers_contract(self, client, rpc_url):
        """
        Test contract for listing gossip peers.

        Contract:
        - GET /rpc/gossip/peers is the route the node actually serves
          (/rpc/peers does not exist — #4132)
        - Response is a dict with a peers list and a count
        """
        data = _require_ok(client.get(f"{rpc_url}/rpc/gossip/peers"), "GET /rpc/gossip/peers")

        assert isinstance(data, dict), "Response should be a dictionary"
        assert isinstance(data.get("peers"), list), "peers should be a list"
        assert isinstance(data.get("count"), int), "count should be an integer"
        assert data["count"] == len(data["peers"]), "count should match the peers list length"
        for peer in data["peers"]:
            assert isinstance(peer, dict), "Each peer should be a dictionary"

    def test_get_status_contract(self, client, rpc_url):
        """
        Test contract for getting node status.

        Contract:
        - GET /rpc/status is served and returns a JSON object; when it
          carries syncing/block fields they must be self-consistent
        """
        data = _require_ok(client.get(f"{rpc_url}/rpc/status"), "GET /rpc/status")

        assert isinstance(data, dict), "Response should be a dictionary"
        if "syncing" in data:
            assert isinstance(data["syncing"], bool), "Syncing should be boolean"
        if "current_block" in data and "highest_block" in data:
            assert data["current_block"] <= data["highest_block"], "Current block should not exceed highest block"

    def test_rpc_response_format_contract(self, client, rpc_url):
        """
        Test contract for RPC response format.

        Contract:
        - Served endpoints answer 200 with an application/json body that
          parses — checked on routes guaranteed to have content, so a
          server that 404s everything fails here
        """
        for endpoint in ("/rpc/head", "/rpc/status", "/rpc/gossip/peers"):
            response = client.get(f"{rpc_url}{endpoint}")
            _require_ok(response, f"GET {endpoint}")
            assert "application/json" in response.headers.get("content-type", ""), (
                f"{endpoint} should return JSON content type"
            )
            try:
                response.json()
            except (ValueError, TypeError) as e:
                pytest.fail(f"{endpoint} response should be valid JSON: {e}")

    def test_rpc_error_handling_contract(self, client, rpc_url):
        """
        Test contract for RPC error handling.

        Contract:
        - Unknown routes return 404
        - A wrong method on a served route returns 405 (FastAPI's
          method-not-allowed), not a silent 404
        """
        response = client.get(f"{rpc_url}/rpc/invalid_endpoint")
        assert response.status_code == 404, "Invalid endpoint should return 404"

        response = client.post(f"{rpc_url}/rpc/head")
        assert response.status_code == 405, f"POST on a GET-only route should return 405, got {response.status_code}"


@pytest.mark.contract
class TestBlockchainRPCTimeouts:
    """Contract tests for RPC timeout behavior"""

    @pytest.fixture
    def slow_client(self):
        """HTTP client with short timeout for testing"""
        return httpx.Client(timeout=1.0)
