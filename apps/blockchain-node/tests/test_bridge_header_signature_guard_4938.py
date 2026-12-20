"""#4938 PLAYER-G3-STORE-HEADER-OVERWRITES-SIG-1 pins.

``store_block_header`` used to overwrite every signed field on an existing
(chain_id, height) row unconditionally. ``aitbc bridge store-header`` signs
the proof payload — not the canonical header message — so the signature it
posts recovers a foreign address; stored verbatim it fails
``_verify_block_header_signature`` and every proof anchored at that height
is rejected at step 5b, stranding pending locks until manual refund
(observed live: block 1902, 39 invalid-signer logs, 40-minute strand).

The update path now verifies the *result* before writing: an update that
would leave a currently-verifiable header unverifiable is rejected while
the row is intact, so the verified signature — and the locks it anchors —
survive. Rows that do not currently verify are untouched (nothing left to
protect; refusing their repair would deepen the strand).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from eth_account import Account as EthAccount
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from aitbc.bridge import build_verification_message
from aitbc.bridge.types import BridgeBlockHeader as VerificationHeader
from aitbc.crypto.consensus_signing import sign_consensus_message
from aitbc_chain.cross_chain.bridge import CrossChainBridge
from aitbc_chain.metadata import chain_metadata

# Sibling test-module import: only resolves under the app's own pyproject
# (pythonpath includes tests/). Under the repo-root pytest config the
# tests dir is not importable, so put it on sys.path explicitly (#1655).
_tests_dir = str(Path(__file__).resolve().parent)
if _tests_dir not in sys.path:
    sys.path.insert(0, _tests_dir)

from test_bridge_proof_signature_augmentation import (  # noqa: E402
    HEIGHT,
    SOURCE,
    TARGET,
    THRESHOLD,
    _lock,
    _seal,
)


@pytest.fixture
def engine():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    chain_metadata.create_all(engine)
    yield engine
    chain_metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def bridge(engine) -> CrossChainBridge:
    return CrossChainBridge(lambda: Session(engine))


@pytest.fixture
def proposer() -> EthAccount:
    return EthAccount.create()


@pytest.fixture
def validator_b() -> EthAccount:
    return EthAccount.create()


@pytest.fixture(autouse=True)
def _settings():
    with (
        patch("aitbc_chain.config.settings.supported_chains", f"{SOURCE},{TARGET}"),
        patch("aitbc_chain.config.settings.chain_id", SOURCE),
        patch("aitbc_chain.config.settings.block_scoped_preregistered_transactions", False),
        patch("aitbc_chain.config.settings.bridge_release_enabled", False),
        patch("aitbc_chain.config.settings.bridge_multisig_enabled", True),
        patch("aitbc_chain.config.settings.bridge_multisig_threshold", THRESHOLD),
        patch("aitbc_chain.config.settings.bridge_block_signature_required", True),
        patch("aitbc_chain.config.settings.bridge_lock_leaf_v2_height", None),
        patch("aitbc_chain.config.settings.validator_keys", ""),
        patch("aitbc_chain.config.settings.validator_set", ""),
        patch("aitbc_chain.config.settings.bridge_proof_attestation_timeout_seconds", 0.1),
        patch("aitbc_chain.config.settings.consensus_domain_separation_height", None),
        patch("aitbc_chain.config.settings.consensus_legacy_attestation_until_height", None),
    ):
        yield


def _register(bridge: CrossChainBridge, proposer: EthAccount, validator_b: EthAccount) -> None:
    bridge.register_validator(SOURCE, proposer.address.lower(), "0x", 0)
    bridge.register_validator(SOURCE, validator_b.address.lower(), "0x", 0)


def _stored(bridge: CrossChainBridge) -> Any:
    header = bridge._get_block_header(SOURCE, HEIGHT)
    assert header is not None
    return header


def _proof_shaped_update(block: Any, signer: EthAccount) -> dict[str, Any]:
    """What ``aitbc bridge store-header`` posts: a signature over the proof
    payload (not the header message), the admin's address as proposer, and
    a zeroed parent_hash — the exact strand from the incident."""
    proof_message = {"transfer_id": "tx-1", "amount": 100, "chain_id": SOURCE}
    return {
        "chain_id": SOURCE,
        "height": block.height,
        "hash": block.hash,
        "parent_hash": "0x" + "00" * 32,
        "proposer": signer.address,
        "state_root": block.state_root or "",
        "bridge_state_root": block.bridge_state_root or "",
        "signature": sign_consensus_message(proof_message, signer.key.hex()),
        "confirmation_count": 0,
        "finality_confirmed": False,
    }


def _resigned_update(block: Any, proposer: EthAccount, *, hash_: str, parent_hash: str) -> dict[str, Any]:
    """A legitimate fork-style update: new signed fields plus a valid
    header-message signature over exactly those fields."""
    message = build_verification_message(
        VerificationHeader(
            chain_id=SOURCE,
            height=block.height,
            hash=hash_,
            parent_hash=parent_hash,
            proposer=block.proposer,
            state_root=block.state_root or "",
            bridge_state_root=block.bridge_state_root or "",
        )
    )
    return {
        "chain_id": SOURCE,
        "height": block.height,
        "hash": hash_,
        "parent_hash": parent_hash,
        "proposer": block.proposer,
        "state_root": block.state_root or "",
        "bridge_state_root": block.bridge_state_root or "",
        "signature": sign_consensus_message(message, proposer.key.hex()),
    }


class TestVerifiedHeaderProtected:
    """The incident repro: a proof-shaped signature must not overwrite a
    verified header signature, and the pending lock must stay releasable."""

    def test_store_header_update_is_rejected_and_header_survives(
        self, bridge: CrossChainBridge, engine: Any, proposer: EthAccount, validator_b: EthAccount
    ) -> None:
        _register(bridge, proposer, validator_b)
        tid = _lock(bridge, engine)
        block = _seal(bridge, engine, proposer, [tid], attestations=[])
        assert bridge._verify_block_header_signature(_stored(bridge))

        with pytest.raises(ValueError, match="verified header signature"):
            bridge.store_block_header(_proof_shaped_update(block, validator_b))

        header = _stored(bridge)
        # Every signed field is untouched — the proof path (step 5b) still passes.
        assert header.signature == block.signature
        assert header.proposer == block.proposer
        assert header.parent_hash == block.parent_hash
        assert bridge._verify_block_header_signature(header)

    def test_pending_lock_stays_releasable_after_rejected_update(
        self, bridge: CrossChainBridge, engine: Any, proposer: EthAccount, validator_b: EthAccount
    ) -> None:
        """done_when proxy: the same verifies the release path runs still pass."""
        _register(bridge, proposer, validator_b)
        tid = _lock(bridge, engine)
        block = _seal(bridge, engine, proposer, [tid], attestations=[])
        with pytest.raises(ValueError):
            bridge.store_block_header(_proof_shaped_update(block, validator_b))

        with patch(
            "aitbc_chain.config.settings.validator_keys",
            json.dumps({validator_b.address: validator_b.key.hex()}),
        ):
            proof = bridge.build_proof(tid, source_chain=SOURCE)
        header = _stored(bridge)
        assert bridge._verify_block_header_signature(header)
        assert bridge._verify_threshold_signatures(proof, header=header)

    def test_unsigned_field_only_update_is_rejected_too(
        self, bridge: CrossChainBridge, engine: Any, proposer: EthAccount, validator_b: EthAccount
    ) -> None:
        """Changing signed fields while keeping the old signature must also
        fail — the old signature cannot cover the new message."""
        _register(bridge, proposer, validator_b)
        tid = _lock(bridge, engine)
        block = _seal(bridge, engine, proposer, [tid], attestations=[])
        update = _proof_shaped_update(block, validator_b)
        del update["signature"]  # keep existing.signature via .get fallback
        with pytest.raises(ValueError, match="verified header signature"):
            bridge.store_block_header(update)
        assert _stored(bridge).signature == block.signature


class TestUpdateStillAllowed:
    """The guard must not wedge legitimate updates."""

    def test_confirmation_only_update_passes_without_reverify(
        self, bridge: CrossChainBridge, engine: Any, proposer: EthAccount, validator_b: EthAccount
    ) -> None:
        _register(bridge, proposer, validator_b)
        tid = _lock(bridge, engine)
        block = _seal(bridge, engine, proposer, [tid], attestations=[])
        header = bridge.store_block_header(
            {
                "chain_id": SOURCE,
                "height": block.height,
                "hash": block.hash,
                "confirmation_count": 42,
            }
        )
        assert header.confirmation_count == 42
        assert header.signature == block.signature

    def test_valid_resign_of_changed_fields_passes(
        self, bridge: CrossChainBridge, engine: Any, proposer: EthAccount, validator_b: EthAccount
    ) -> None:
        """Fork repair (#1305) shape: new hash + parent + a signature that
        verifies over exactly those fields must still be stored."""
        _register(bridge, proposer, validator_b)
        tid = _lock(bridge, engine)
        block = _seal(bridge, engine, proposer, [tid], attestations=[])
        new_hash = "0x" + "ff" * 32
        new_parent = "0x" + "ee" * 32
        header = bridge.store_block_header(_resigned_update(block, proposer, hash_=new_hash, parent_hash=new_parent))
        assert header.hash == new_hash
        assert header.parent_hash == new_parent
        assert bridge._verify_block_header_signature(header)

    def test_unverified_row_still_accepts_updates(
        self, bridge: CrossChainBridge, engine: Any, proposer: EthAccount, validator_b: EthAccount
    ) -> None:
        """No validator set -> the stored header never verified, so a later
        update cannot downgrade it and must behave exactly as before."""
        tid = _lock(bridge, engine)
        block = _seal(bridge, engine, proposer, [tid], attestations=[])
        assert not bridge._verify_block_header_signature(_stored(bridge))
        header = bridge.store_block_header(_proof_shaped_update(block, validator_b))
        assert header.proposer == validator_b.address
        assert header.parent_hash == "0x" + "00" * 32
