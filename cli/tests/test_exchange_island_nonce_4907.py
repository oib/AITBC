"""#4907: exchange-island order nonce must advance past pending mempool txs.

``/account`` reports the sealed nonce only. A buy submitted moments ago
still occupies its (sender, nonce) slot in the mempool, so a back-to-back
sell re-signed the same nonce and the node refused with "nonce slot …
already occupied" until a block sealed. The order and cancel paths now
run the shared ``pending_nonce_floor`` probe (rejection-aware nonce view)
before signing.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch


from aitbc.exceptions import AITBCError

from aitbc_cli.commands.exchange_island import _build_exchange_tx, _pending_aware_nonce

SENDER = "0x" + "ab" * 20
PRIVKEY = "0x" + "11" * 32
SEALED_NONCE = 5


class _NonceViewClient:
    """AITBCHTTPClient stand-in: sealed account + a pending nonce_view entry."""

    def __init__(self, base_url: str, pending_nonces: list[int] | None = None, fail_mempool: bool = False):
        self.base_url = base_url
        self.pending_nonces = pending_nonces or []
        self.fail_mempool = fail_mempool
        self.requests: list[str] = []

    def get(self, path: str, params: dict | None = None):
        self.requests.append(path)
        if path.startswith("/account/") or path.startswith("/rpc/account/"):
            return {"address": SENDER, "balance": "100", "nonce": SEALED_NONCE, "chain_id": "ait-test"}
        if "/mempool" in path:
            if self.fail_mempool:
                raise AITBCError("node unreachable")
            return {
                "success": True,
                "nonce_view_complete": True,
                "transactions": [
                    {"from": SENDER, "nonce": n, "type": "EXCHANGE", "tx_hash": f"0xhash{n}"} for n in self.pending_nonces
                ],
                "count": len(self.pending_nonces),
            }
        raise AssertionError(f"unexpected GET {path}")


def test_pending_aware_nonce_advances_past_pending_slot():
    """A pending tx at the sealed nonce pushes the signature to nonce+1."""
    client = _NonceViewClient("http://node:8202/rpc", pending_nonces=[SEALED_NONCE])
    assert _pending_aware_nonce(client, SENDER, SEALED_NONCE, "ait-test") == SEALED_NONCE + 1


def test_pending_aware_nonce_fills_lowest_gap():
    """Pending slots {5, 7} leave 6 free — the floor is 6, not 8 (#2745 rule)."""
    client = _NonceViewClient("http://node:8202/rpc", pending_nonces=[SEALED_NONCE, SEALED_NONCE + 2])
    assert _pending_aware_nonce(client, SENDER, SEALED_NONCE, "ait-test") == SEALED_NONCE + 1


def test_pending_aware_nonce_empty_mempool_keeps_sealed():
    client = _NonceViewClient("http://node:8202/rpc")
    assert _pending_aware_nonce(client, SENDER, SEALED_NONCE, "ait-test") == SEALED_NONCE


def test_pending_aware_nonce_probe_failure_falls_back_to_sealed():
    """An unreachable mempool probe must not block the send (pre-#2395 behaviour)."""
    client = _NonceViewClient("http://node:8202/rpc", fail_mempool=True)
    assert _pending_aware_nonce(client, SENDER, SEALED_NONCE, "ait-test") == SEALED_NONCE


def test_pending_aware_nonce_path_follows_client_base():
    """/rpc-suffixed bases probe /mempool; bare origins probe /rpc/mempool."""
    suffixed = _NonceViewClient("http://node:8202/rpc")
    _pending_aware_nonce(suffixed, SENDER, SEALED_NONCE, "ait-test")
    assert suffixed.requests == [f"/mempool?limit=500&nonce_view=true&sender={SENDER}&chain_id=ait-test"]

    bare = _NonceViewClient("http://node:8202")
    _pending_aware_nonce(bare, SENDER, SEALED_NONCE, "ait-test")
    assert bare.requests == [f"/rpc/mempool?limit=500&nonce_view=true&sender={SENDER}&chain_id=ait-test"]


def _build_with_client(client: _NonceViewClient):
    """Run _build_exchange_tx against the stub client; return the signed tx."""
    with (
        patch("aitbc_cli.commands.exchange_island.safe_load_credentials", return_value={"island_id": "i"}),
        patch("aitbc_cli.commands.exchange_island.get_rpc_endpoint", return_value=client.base_url),
        patch("aitbc_cli.commands.exchange_island.get_chain_id", return_value="ait-test"),
        patch("aitbc_cli.commands.exchange_island.get_island_id", return_value="island-x"),
        patch(
            "aitbc_cli.commands.exchange_island.load_wallet_for_payment",
            return_value=(SENDER, PRIVKEY, "wallet-x"),
        ),
        patch("aitbc_cli.commands.exchange_island.AITBCHTTPClient", return_value=client),
    ):
        built = _build_exchange_tx(None, "sell", Decimal("1"), "ETH", None, None, None)
    assert built is not None
    return built[0]


def test_build_exchange_tx_signs_next_nonce_when_slot_pending():
    """End-to-end at the builder: buy pending at nonce 5 → sell signs nonce 6."""
    client = _NonceViewClient("http://node:8202/rpc", pending_nonces=[SEALED_NONCE])
    tx = _build_with_client(client)
    assert tx["nonce"] == SEALED_NONCE + 1
    assert tx["type"] == "EXCHANGE"
    assert tx["payload"]["side"] == "sell"


def test_build_exchange_tx_signs_sealed_nonce_when_pool_empty():
    client = _NonceViewClient("http://node:8202/rpc")
    tx = _build_with_client(client)
    assert tx["nonce"] == SEALED_NONCE
