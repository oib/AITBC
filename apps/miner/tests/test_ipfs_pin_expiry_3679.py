"""AUDIT-MINER pins: #3679 executor ipfs pins must expire with the paid
duration and the pin quota must key on the paying wallet, not the agent id.

Pre-fix: ``_account_ipfs_pin`` charged ``state["ipfs_usage"][buyer]`` where
``buyer`` was the task-message sender (agent id), pins were never released,
and usage was lifetime-cumulative — one agent id could park unbounded
objects and a second agent id fronting the same wallet got a fresh quota.
"""

import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_task_executor as ate  # noqa: E402
from aitbc.utils.units import ait_to_units  # noqa: E402

CID = "QmZdJ5Pjb6XC3oSHhJYUAnHT9PaNSbMqTSdozvj1WErNbh"
WALLET = "0xPayingWallet"


@pytest.fixture()
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(ate, "STATE_PATH", tmp_path / "s.json")
    monkeypatch.setattr(ate, "_task_max_payload_bytes", lambda: 100)
    monkeypatch.setattr(ate, "_IPFS_DEFAULT_BUYER_QUOTA_BYTES", 150)
    return {}


def test_pin_expiry_is_paid_duration(state, monkeypatch):
    """3 days paid at 0.01/day → pin expires ~3 days out, not never."""
    monkeypatch.setattr(ate, "_ipfs_unpin", lambda cid: None)
    escrow = {"amount": 3 * ait_to_units(Decimal("0.01")), "requester": WALLET}
    before = time.time()
    ate._account_ipfs_pin(
        state,
        WALLET,
        {"payload_ref": CID},
        b'{"size": 40}',
        ttl_seconds=ate._ipfs_pin_ttl_seconds(escrow, "0.01"),
        task_id="t1",
    )
    pin = state["ipfs_pins"][CID]
    assert pin["buyer"] == WALLET
    assert pin["task_id"] == "t1"
    assert 2.9 * 86400 < pin["expires_at"] - before < 3.1 * 86400


def test_pin_ttl_clamped(state):
    """Absurd payments can't park storage past 30d; dust still gets 1h."""
    huge = {"amount": 10**18, "requester": WALLET}
    assert ate._ipfs_pin_ttl_seconds(huge, "0.01") == float(ate._IPFS_PIN_TTL_MAX_SECONDS)
    tiny = {"amount": ait_to_units(Decimal("0.0001")), "requester": WALLET}
    assert ate._ipfs_pin_ttl_seconds(tiny, "0.01") == float(ate._IPFS_PIN_TTL_MIN_SECONDS)
    assert ate._ipfs_pin_ttl_seconds(None, None) == float(ate._IPFS_DEFAULT_PIN_TTL_SECONDS)


def test_quota_keyed_on_wallet_not_agent(state, monkeypatch):
    """Same wallet via two agent ids shares one quota; another wallet is free."""
    monkeypatch.setattr(ate, "_ipfs_unpin", lambda cid: None)
    # 100 ≤ 150 for wallet A.
    ate._account_ipfs_pin(state, WALLET, {"payload_ref": CID}, b'{"size": 100}', ttl_seconds=60, task_id="t1")
    # Same wallet, different agent id, different CID → still sees the 100.
    cid2 = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"
    with pytest.raises(ValueError, match="quota"):
        ate._account_ipfs_pin(state, WALLET, {"payload_ref": cid2}, b'{"size": 100}', ttl_seconds=60, task_id="t2")
    # A different paying wallet has its own quota.
    ate._account_ipfs_pin(state, "0xOther", {"payload_ref": cid2}, b'{"size": 100}', ttl_seconds=60, task_id="t3")
    assert state["ipfs_usage"][WALLET] == 100
    assert state["ipfs_usage"]["0xOther"] == 100


def test_sweep_unpins_expired_pin_and_rebuilds_usage(state, monkeypatch):
    """Lapsed pin → unpin + usage drops to the surviving set only."""
    unpinned = []
    monkeypatch.setattr(ate, "_ipfs_unpin", lambda cid: unpinned.append(cid))
    state["ipfs_pins"] = {
        CID: {"buyer": WALLET, "size": 40, "expires_at": time.time() - 1, "task_id": "old"},
        "QmOther": {"buyer": WALLET, "size": 50, "expires_at": time.time() + 3600, "task_id": "live"},
    }
    state["ipfs_usage"] = {WALLET: 90, "0xStaleAgent": 999}
    assert ate._sweep_ipfs_pin_expiries(state) == 1
    assert unpinned == [CID]
    assert CID not in state["ipfs_pins"]
    assert state["ipfs_pins"]["QmOther"]["buyer"] == WALLET
    # Rebuilt from live pins: only the 50-byte survivor counts; the stale
    # agent-id entry is gone.
    assert state["ipfs_usage"] == {WALLET: 50}


def test_rep_pin_same_cid_not_double_charged(state, monkeypatch):
    """Re-executing a pin of an already-held CID refreshes expiry, no +size."""
    monkeypatch.setattr(ate, "_ipfs_unpin", lambda cid: None)
    ate._account_ipfs_pin(state, WALLET, {"payload_ref": CID}, b'{"size": 40}', ttl_seconds=60, task_id="t1")
    ate._account_ipfs_pin(state, WALLET, {"payload_ref": CID}, b'{"size": 40}', ttl_seconds=120, task_id="t2")
    assert state["ipfs_usage"][WALLET] == 40
    assert state["ipfs_pins"][CID]["expires_at"] > time.time() + 100
    assert state["ipfs_pins"][CID]["task_id"] == "t2"
