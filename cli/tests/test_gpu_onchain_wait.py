"""Regression tests for gpu-onchain --wait result handling (#2404)."""

from unittest.mock import patch

from aitbc_cli.utils.gpu_onchain import apply_wait_result


def test_apply_wait_result_drops_stale_relay_warning_on_seal():
    """A sealed tx must not keep the submit-time fan-out warning (#2404)."""
    result = {
        "transaction_hash": "0xabc",
        "warning": "transaction relay outcome unknown (wait timed out); verify the tx seals",
        "peer_relay": {"status": "pending"},
    }
    with patch("aitbc_cli.utils.gpu_onchain.wait_for_tx", return_value={"block_height": 42}):
        out = apply_wait_result(result, "http://rpc", "0xabc")
    assert out["mined"] is True
    assert out["block_height"] == 42
    assert "warning" not in out
    assert out["peer_relay"] == {"status": "pending"}


def test_apply_wait_result_keeps_warning_on_timeout():
    """An unconfirmed tx keeps mined:false and the relay warning — both accurate."""
    result = {
        "transaction_hash": "0xabc",
        "warning": "transaction relay outcome unknown (wait timed out); verify the tx seals",
    }
    with patch("aitbc_cli.utils.gpu_onchain.wait_for_tx", return_value=None):
        out = apply_wait_result(result, "http://rpc", "0xabc")
    assert out["mined"] is False
    assert "warning" in out


def test_apply_wait_result_surfaces_rejection_reason():
    """#4829: a terminally rejected tx must not read as mined — carry the
    chain's rejected_reason and drop the now-stale submit-time relay warning."""
    result = {
        "transaction_hash": "0xabc",
        "warning": "transaction relay outcome unknown (wait timed out); verify the tx seals",
    }
    with patch(
        "aitbc_cli.utils.gpu_onchain.wait_for_tx",
        return_value={
            "tx_hash": "0xabc",
            "status": "rejected",
            "block_height": None,
            "rejected_reason": "Invalid nonce: expected 7, got 9",
        },
    ):
        out = apply_wait_result(result, "http://rpc", "0xabc")
    assert out["mined"] is False
    assert out["rejected_reason"] == "Invalid nonce: expected 7, got 9"
    assert "block_height" not in out
    assert "warning" not in out


def test_apply_wait_result_rejection_without_reason_still_not_mined():
    """A rejected row whose metadata carries no reason still reports
    mined:false — never mined:true with a null block height."""
    result = {"transaction_hash": "0xabc"}
    with patch(
        "aitbc_cli.utils.gpu_onchain.wait_for_tx",
        return_value={"tx_hash": "0xabc", "status": "rejected", "block_height": None},
    ):
        out = apply_wait_result(result, "http://rpc", "0xabc")
    assert out["mined"] is False
    assert "rejected_reason" not in out
    assert "block_height" not in out
