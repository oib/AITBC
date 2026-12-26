"""#5341 AUDIT-CONS-LOWERCASE-MAKER-REFUSED-AFTER-5334-1 — case-insensitive maker comparisons.

#5334 canonicalized validator addresses to EIP-55 checksum form at ingestion.
That fixed the turn-list/round-change divergence, but three maker comparisons
still read raw text: a network whose blocks carry lower-case makers — because
it ran a lower-case VALIDATOR_SET — has every block refused after the update,
on import (``_validate_proposer_schedule`` → ``validate_block``), on the live
schedule check, and on the pbft proposal gate. The block is correctly signed
by the right maker; only upper/lower case differs.

The pins drive the audit's exact table: lower-case maker in the block,
validator set canonical at ingestion — the block must be accepted at all
three sites, while a lower-case maker that is not the scheduled validator
stays refused (case-insensitivity must not widen acceptance beyond case).

Real secp256k1 keys throughout — the derived checksum addresses naturally
carry mixed case, so a lower-cased spelling is a genuine case difference.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from aitbc_chain.config import settings
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.models import Block
from aitbc.crypto.signature_recovery import canonical_address

from .test_pbft_certificate_1940 import ADDR1, ADDR2, ADDR3, ADDR4

PARENT = datetime(2026, 9, 2, 12, 0, 0, tzinfo=UTC)
MEMBERS = [ADDR1, ADDR2, ADDR3, ADDR4]


@pytest.fixture(autouse=True)
def _round_seconds(monkeypatch):
    monkeypatch.setattr(settings, "consensus_proposer_round_seconds", 120, raising=False)


def _consensus() -> MultiValidatorPoA:
    """A consensus instance as a lower-case VALIDATOR_SET network runs it post-#5334:
    whatever the operator's spelling, ingestion stores the EIP-55 canonical form."""
    consensus = MultiValidatorPoA("test-case-5341")
    for addr in MEMBERS:
        consensus.add_validator(addr.lower(), 1000.0)
    for v in consensus.validators.values():
        v.role = ValidatorRole.PROPOSER
    consensus._require_block_signatures = False
    return consensus


def _block(height: int, proposer: str, offset_seconds: int = 10) -> Block:
    return Block(
        chain_id="test-case-5341",
        height=height,
        hash="0x" + "11" * 32,
        parent_hash="0x" + "00" * 32,
        proposer=proposer,
        timestamp=PARENT + timedelta(seconds=offset_seconds),
        tx_count=0,
        state_root="0x" + "22" * 32,
    )


def test_ingestion_canonicalizes_so_the_fixture_is_a_real_case_difference():
    consensus = _consensus()
    stored = sorted(consensus.validators)
    assert stored == sorted(canonical_address(a) for a in MEMBERS)
    # The checksum form of at least one fixture address must differ from its
    # lower-case spelling — otherwise the exercise below proves nothing.
    assert any(canonical_address(a) != a.lower() for a in MEMBERS)


def test_validate_block_accepts_a_lowercase_maker_on_its_turn():
    consensus = _consensus()
    height = 100
    scheduled = consensus.select_proposer(height, 0)
    assert consensus.validate_block(_block(height, scheduled.lower()), scheduled.lower(), parent_timestamp=PARENT)


def test_validate_block_accepts_a_lowercase_maker_without_a_parent_timestamp():
    consensus = _consensus()
    height = 100
    scheduled = consensus.select_proposer(height, 0)
    assert consensus.validate_block(_block(height, scheduled.lower()), scheduled.lower())


def test_validate_block_still_refuses_a_lowercase_maker_off_its_turn():
    """Case-insensitivity must not widen acceptance: the wrong validator stays
    wrong in any spelling."""
    consensus = _consensus()
    height = 100
    scheduled = consensus.select_proposer(height, 0)
    others = [a for a in MEMBERS if canonical_address(a) != canonical_address(scheduled)]
    off_turn = canonical_address(others[0]).lower()
    assert not consensus.validate_block(_block(height, off_turn), off_turn, parent_timestamp=PARENT)


def test_validate_block_still_refuses_a_lowercase_non_validator():
    consensus = _consensus()
    outsider = "0x" + "deadbeef" * 5
    assert not consensus.validate_block(_block(100, outsider), outsider, parent_timestamp=PARENT)


def test_pbft_scheduled_proposer_gate_accepts_a_lowercase_sender():
    """Site 3: the live pbft proposal gate compares the sender against the
    schedule in raw text — a lower-case sender on its own turn must pass."""

    from aitbc_chain.consensus.pbft import PBFTConsensus

    consensus = _consensus()
    pbft = object.__new__(PBFTConsensus)
    pbft.consensus = consensus
    height = 100
    scheduled = consensus.select_proposer(height, 0)
    assert pbft._is_scheduled_proposer(scheduled.lower(), height, 0)


def test_pbft_scheduled_proposer_gate_still_refuses_the_wrong_sender_in_lowercase():
    from aitbc_chain.consensus.pbft import PBFTConsensus

    consensus = _consensus()
    pbft = object.__new__(PBFTConsensus)
    pbft.consensus = consensus
    height = 100
    scheduled = consensus.select_proposer(height, 0)
    others = [a for a in MEMBERS if canonical_address(a) != canonical_address(scheduled)]
    assert not pbft._is_scheduled_proposer(canonical_address(others[0]).lower(), height, 0)


# ---------------------------------------------------------------------------
# The import-level pin (the done-when): the sync-import proposer check itself
# ---------------------------------------------------------------------------


def _import_setup(tmp_path, monkeypatch):
    """The audit's exact network: a lower-case VALIDATOR_SET, importer armed."""
    import json

    from sqlmodel import Session

    from aitbc_chain.sync_block_import import BlockImportMixin

    from .test_validator_deactivation_1198 import _engine

    monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True)
    monkeypatch.setattr(settings, "validator_set", json.dumps([{"address": a.lower()} for a in MEMBERS]))
    monkeypatch.setattr(settings, "consensus_domain_separation_height", None, raising=False)

    importer = object.__new__(BlockImportMixin)
    importer._chain_id = "test-case-5341"
    session = Session(_engine(tmp_path))
    parent = Block(
        chain_id="test-case-5341",
        height=99,
        hash="0x" + "99" * 32,
        parent_hash="0x" + "88" * 32,
        proposer="0x" + "00" * 20,
        timestamp=PARENT,
        tx_count=0,
        state_root="0x" + "22" * 32,
    )
    session.add(parent)
    session.commit()
    return importer, session


def _signed_import_block(proposer_canonical: str, key: str, *, spelling: str) -> tuple[dict, Block]:
    """A height-100 block 10s after the parent (round 0), genuinely signed by
    ``key``, with the maker written in ``spelling``."""
    from aitbc.crypto.consensus_signing import sign_block_hash

    ts = PARENT + timedelta(seconds=10)
    header = {
        "chain_id": "test-case-5341",
        "height": 100,
        "hash": "0x" + "11" * 32,
        "parent_hash": "0x" + "99" * 32,
        "proposer": spelling,
        "state_root": "0x" + "22" * 32,
        "bridge_state_root": "0x" + "33" * 32,
    }
    signature = sign_block_hash(header, key)
    block = Block(
        chain_id=header["chain_id"],
        height=100,
        hash=header["hash"],
        parent_hash=header["parent_hash"],
        proposer=spelling,
        timestamp=ts,
        tx_count=0,
        state_root=header["state_root"],
        bridge_state_root=header["bridge_state_root"],
        signature=signature,
    )
    return {"parent_hash": header["parent_hash"]}, block


def _scheduled_at_100(monkeypatch) -> str:
    mv = MultiValidatorPoA.from_settings("test-case-5341")
    return mv.select_proposer(100, 0)


def test_import_check_accepts_a_block_with_a_lowercase_maker(tmp_path, monkeypatch):
    """The audit's first table row: lower-case VALIDATOR_SET network, block maker
    written in lower case, correctly signed by the rightful proposer — the import
    check must not raise."""
    importer, session = _import_setup(tmp_path, monkeypatch)
    scheduled = _scheduled_at_100(monkeypatch)
    from .test_pbft_certificate_1940 import SIGNS

    key = next(k for a, k in SIGNS.items() if a.lower() == scheduled.lower())
    block_data, block = _signed_import_block(scheduled, key, spelling=scheduled.lower())
    importer._validate_proposer_schedule(session, block_data, block)  # must not raise


def test_import_check_still_refuses_a_lowercase_maker_off_its_turn(tmp_path, monkeypatch):
    importer, session = _import_setup(tmp_path, monkeypatch)
    scheduled = _scheduled_at_100(monkeypatch)
    from .test_pbft_certificate_1940 import SIGNS

    others = [a for a in MEMBERS if a.lower() != scheduled.lower()]
    off_turn = others[0]
    key = SIGNS[off_turn] if off_turn in SIGNS else next(k for a, k in SIGNS.items() if a.lower() == off_turn.lower())
    block_data, block = _signed_import_block(off_turn, key, spelling=off_turn.lower())
    import pytest as _pytest

    with _pytest.raises(ValueError, match="not the scheduled/authorized proposer"):
        importer._validate_proposer_schedule(session, block_data, block)
