"""Pins for #5049 (AUDIT-BN-PROTOCOL-INTAKE-TYPE-GUARD-1).

The wallet-signature intake branch in ``unsigned_protocol_transfer_admissible``
must fire only for the two user-signed staking types (``STAKE_LOCK`` /
``STAKE_RELEASE``). Pre-fix the branch applies to every type in the gossip
union: ``_protocol_auth_parties_ok`` falls through to the release shape
(``signer == recipient and sender == stake escrow``) for any non-lock type, so
a crafted ``BOUNTY_LOCK``/``BOUNTY_REFUND``/``BOUNTY_PAYOUT`` envelope —
``from = stake escrow``, ``to = attacker``, self-signed auth binding the
envelope — passes admission on the *wallet* path with no operator involvement.
The bounty trio is operator-only by design; the wallet branch must never
admit them.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from eth_keys import keys
from eth_utils import keccak

from aitbc_chain.protocol_escrow import stake_escrow_address
from aitbc_chain.rpc.utils import unsigned_protocol_transfer_admissible

CHAIN = "test"
ATTACKER_KEY = keys.PrivateKey(b"\x22" * 32)
ATTACKER = ATTACKER_KEY.public_key.to_checksum_address()
ESCROW = stake_escrow_address()


def _sign(message: dict[str, Any], key: keys.PrivateKey = ATTACKER_KEY) -> str:
    digest = keccak(json.dumps(message, sort_keys=True, separators=(",", ":")).encode())
    return key.sign_msg_hash(digest).to_hex()


def _auth(message: dict[str, Any]) -> dict[str, Any]:
    return {"signer": ATTACKER, "message": message, "signature": _sign(message)}


def _fresh_wallet_message(**extra: Any) -> dict[str, Any]:
    """The wallet-auth shape: fresh timestamp + account nonce, as the staking
    RPC signs it — but authored by the attacker for a bounty transfer."""
    message = {
        "address": ESCROW.lower(),
        "chain_id": CHAIN,
        "action": "stake",
        "nonce": 0,
        "timestamp": datetime.now(UTC).timestamp(),
    }
    message.update(extra)
    return message


def _bounty_envelope(tx_type: str, message: dict[str, Any], *, value: int = 5000) -> dict[str, Any]:
    """The theft shape: debit the stake escrow, credit the attacker."""
    return {
        "from": ESCROW,
        "to": ATTACKER,
        "amount": value,
        "value": value,
        "fee": 0,
        "nonce": 0,
        "type": tx_type,
        "payload": {
            "bounty_id": "b1",
            "reward_amount": value,
            "submission_id": "sub1",
            "auth": _auth(message),
        },
        "chain_id": CHAIN,
    }


def test_attack_bounty_lock_wallet_authed_inadmissible():
    """A self-signed BOUNTY_LOCK draining the stake escrow must not enter."""
    message = _fresh_wallet_message(bounty_id="b1", reward_amount=5000, amount=5000)
    tx = _bounty_envelope("BOUNTY_LOCK", message)
    assert unsigned_protocol_transfer_admissible(tx) is False, (
        "crafted BOUNTY_LOCK (escrow -> attacker, wallet-signed) admissible"
    )


def test_attack_bounty_refund_wallet_authed_inadmissible():
    message = _fresh_wallet_message(bounty_id="b1", amount=5000, action="unstake", **{"to": ATTACKER.lower()})
    tx = _bounty_envelope("BOUNTY_REFUND", message)
    assert unsigned_protocol_transfer_admissible(tx) is False, (
        "crafted BOUNTY_REFUND (escrow -> attacker, wallet-signed) admissible"
    )


def test_attack_bounty_payout_wallet_authed_inadmissible():
    message = _fresh_wallet_message(bounty_id="b1", submission_id="sub1", amount=5000, **{"to": ATTACKER.lower()})
    del message["action"]  # BOUNTY_PAYOUT carries no expected action
    tx = _bounty_envelope("BOUNTY_PAYOUT", message)
    assert unsigned_protocol_transfer_admissible(tx) is False, (
        "crafted BOUNTY_PAYOUT (escrow -> attacker, wallet-signed) admissible"
    )


def test_control_honest_stake_lock_stays_admissible():
    """The wallet branch must keep admitting the honest staking pair."""
    staker_key = keys.PrivateKey(b"\x11" * 32)
    staker = staker_key.public_key.to_checksum_address()
    value = 1000
    message = {
        "address": staker.lower(),
        "chain_id": CHAIN,
        "action": "stake",
        "amount": value,
        "nonce": 0,
        "timestamp": datetime.now(UTC).timestamp(),
    }
    digest = keccak(json.dumps(message, sort_keys=True, separators=(",", ":")).encode())
    tx = {
        "from": staker,
        "to": ESCROW,
        "amount": value,
        "value": value,
        "fee": 0,
        "nonce": 0,
        "type": "STAKE_LOCK",
        "payload": {
            "auth": {
                "signer": staker,
                "message": message,
                "signature": staker_key.sign_msg_hash(digest).to_hex(),
            }
        },
        "chain_id": CHAIN,
    }
    assert unsigned_protocol_transfer_admissible(tx) is True, "honest wallet-authed STAKE_LOCK refused"


def test_control_honest_stake_release_stays_admissible():
    staker_key = keys.PrivateKey(b"\x11" * 32)
    staker = staker_key.public_key.to_checksum_address()
    value = 1000
    message = {
        "address": staker.lower(),
        "stake_id": "s1",
        "amount": value,
        "chain_id": CHAIN,
        "action": "unstake",
        "nonce": 0,
        "timestamp": datetime.now(UTC).timestamp(),
    }
    digest = keccak(json.dumps(message, sort_keys=True, separators=(",", ":")).encode())
    tx = {
        "from": ESCROW,
        "to": staker,
        "amount": value,
        "value": value,
        "fee": 0,
        "nonce": 0,
        "type": "STAKE_RELEASE",
        "payload": {
            "stake_id": "s1",
            "auth": {
                "signer": staker,
                "message": message,
                "signature": staker_key.sign_msg_hash(digest).to_hex(),
            },
        },
        "chain_id": CHAIN,
    }
    assert unsigned_protocol_transfer_admissible(tx) is True, "honest wallet-authed STAKE_RELEASE refused"


def test_control_bounty_type_without_any_valid_auth_still_refused():
    """Post-fix, bounty types must remain refused when neither branch applies —
    the type guard must not accidentally admit unsigned/garbage envelopes."""
    tx = _bounty_envelope("BOUNTY_LOCK", {"garbage": True})
    assert unsigned_protocol_transfer_admissible(tx) is False
