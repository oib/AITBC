"""#5213 — an unreadable attestation_round_locks.json must not open the signing path.

Pre-fix ``_load_round_locks`` logged a warning and continued with no locks,
``_round_locks_loaded`` already set — never retried. The audit reproduced the
attester signing block B at the same height right after signing A, with the
intact lock file on disk. Wanted: while the file exists but cannot be read,
the attester retries and signs nothing until it has been read or until the
lock time since the start has passed; the never-resign memory is additionally
rebuilt from attestation_signed.json.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
import pytest
from aitbc_chain.config import settings
from aitbc_chain.consensus import remote_attestation as ra_module
from aitbc_chain.consensus.remote_attestation import RemoteAttestationService

PARENT_TS = datetime(2026, 1, 1, tzinfo=UTC)
ROUND_SECONDS = 60


@pytest.fixture(autouse=True)
def _round_lock_on(monkeypatch):
    monkeypatch.setattr(settings, "attestation_round_lock_enabled", True)
    monkeypatch.setattr(settings, "consensus_proposer_round_seconds", ROUND_SECONDS)
    monkeypatch.setattr(settings, "attestation_round_unlock_window_seconds", 16.0)
    monkeypatch.setattr(settings, "attestation_header_max_age_seconds", 0.0)
    monkeypatch.setattr(settings, "attestation_header_future_skew_seconds", 3600.0)
    monkeypatch.setattr(settings, "consensus_require_signed_attest_request", False)
    monkeypatch.setattr(settings, "consensus_enforce_proposer_schedule", False)
    yield


def _keys():
    from eth_keys import keys

    our_key = "0x" + "11" * 32
    proposer_key = "0x" + "22" * 32
    our_addr = keys.PrivateKey(bytes.fromhex(our_key[2:])).public_key.to_checksum_address()
    proposer_addr = keys.PrivateKey(bytes.fromhex(proposer_key[2:])).public_key.to_checksum_address()
    return our_addr, our_key, proposer_addr


def _block_ts(round_: int) -> datetime:
    return PARENT_TS + timedelta(seconds=round_ * ROUND_SECONDS + 1)


def _header(height: int, block_hash: str, proposer: str, round_: int, chain_id: str = "test-chain") -> dict:
    return {
        "header": {
            "chain_id": chain_id,
            "height": height,
            "hash": block_hash,
            "parent_hash": "0xparent",
            "proposer": proposer,
            "state_root": "0xroot",
            "bridge_state_root": "",
            "timestamp": _block_ts(round_).isoformat(),
            "round": round_,
        },
        "timestamp": time.time(),
    }


class _StubBroker:
    def __init__(self):
        self.published: list[tuple[str, dict]] = []

    async def publish(self, topic: str, message: dict):
        self.published.append((topic, message))


def _service(monkeypatch, our_addr: str, our_key: str, proposer_addr: str, tmp_path, chain_id: str = "test-chain"):
    monkeypatch.setattr(
        settings,
        "validator_set",
        json.dumps([{"address": our_addr}, {"address": proposer_addr}]),
    )
    broker = _StubBroker()
    monkeypatch.setattr(ra_module, "gossip_broker", broker)
    svc = RemoteAttestationService(chain_id, {our_addr: our_key})
    svc._round_locks_path = tmp_path / "locks.json"
    svc._signed_attestations_path = tmp_path / "signed.json"
    svc._local_head = lambda: (99, "0xparent")  # type: ignore[method-assign]
    svc._canonical_hash_at = lambda h: {99: "0xparent", 100: "0xaaaa"}.get(h)  # type: ignore[method-assign]
    svc._parent_timestamp = lambda p: PARENT_TS if p == "0xparent" else None  # type: ignore[method-assign]
    return svc, broker


def _break_reads(monkeypatch, svc):
    """Every read of the lock file raises — the audit's 'too many open files'.
    Returns the mutable state dict; setting state['broken'] = False heals."""
    from pathlib import Path

    real = Path.read_text
    state = {"broken": True}

    def guarded(self, *a, **k):
        if self == svc._round_locks_path and state["broken"]:
            raise OSError("too many open files")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", guarded)
    return state


class TestUnreadableFileGatesigning:
    @pytest.mark.asyncio
    async def test_failed_read_refuses_the_rival_signature(self, monkeypatch, tmp_path):
        """The audit repro: signed A, restart, one failed read — B must not be signed."""
        our_addr, our_key, proposer_addr = _keys()
        svc, broker = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        await svc._handle_request(_header(100, "0xaaaa", proposer_addr, 0))
        assert len(broker.published) == 1  # A signed

        # restart: new service, same files, but every read of the lock file fails
        svc2, broker2 = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        _break_reads(monkeypatch, svc2)
        await svc2._handle_request(_header(100, "0xbbbb", proposer_addr, 1))
        assert not broker2.published, "with the lock file present but unreadable the attester must sign nothing"

    @pytest.mark.asyncio
    async def test_read_is_retried_until_the_file_reads(self, monkeypatch, tmp_path):
        """The retry: a transient failure heals, the locks come back, the rival is refused."""
        our_addr, our_key, proposer_addr = _keys()
        svc, broker = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        await svc._handle_request(_header(100, "0xaaaa", proposer_addr, 0))
        assert len(broker.published) == 1

        svc2, broker2 = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        state = _break_reads(monkeypatch, svc2)
        # the first load attempt happens while the file is broken — pre-fix
        # this latches 'loaded' forever and the retry below never happens
        svc2._ensure_round_locks_loaded()
        # heal; the retry on the next access must pick the file up
        state["broken"] = False
        await svc2._handle_request(_header(100, "0xbbbb", proposer_addr, 1))
        assert not broker2.published, "the healed lock file must still refuse the rival"

    @pytest.mark.asyncio
    async def test_half_written_file_is_cannot_read_too(self, monkeypatch, tmp_path):
        """A half-written file never parses — same gate, within the grace."""
        our_addr, our_key, proposer_addr = _keys()
        svc, broker = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        await svc._handle_request(_header(100, "0xaaaa", proposer_addr, 0))
        assert len(broker.published) == 1

        (tmp_path / "locks.json").write_text('{"v": 1, "chain_id": "test-chain", "rec')
        svc2, broker2 = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        await svc2._handle_request(_header(100, "0xbbbb", proposer_addr, 1))
        assert not broker2.published, "a half-written lock file must gate exactly like a failed read"

    @pytest.mark.asyncio
    async def test_signing_resumes_once_the_grace_has_passed(self, monkeypatch, tmp_path):
        """Liveness boundary: the file never heals, but one lock lapse after the
        start the locks it held would have expired anyway — signing resumes."""
        our_addr, our_key, proposer_addr = _keys()
        svc, broker = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        await svc._handle_request(_header(100, "0xaaaa", proposer_addr, 0))
        assert len(broker.published) == 1

        svc2, broker2 = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        _break_reads(monkeypatch, svc2)
        # push monotonic past the lapse window: the service's start was 'now',
        # and 2x the lapse has passed since.
        from aitbc_chain.consensus.remote_attestation_crypto import _lock_lapse_seconds

        real_mono = time.monotonic
        lapse = _lock_lapse_seconds() + 5.0
        monkeypatch.setattr(ra_module.time, "monotonic", lambda: real_mono() + lapse)
        await svc2._handle_request(_header(100, "0xbbbb", proposer_addr, 1))
        assert broker2.published, "after the grace the attester must resume — the locks would be expired"


class TestJournalRebuild:
    @pytest.mark.asyncio
    async def test_signed_once_survives_lock_file_loss_via_journal(self, monkeypatch, tmp_path):
        """attestation_signed.json still knows what was signed: a restart with a
        lost lock file must still refuse to re-sign the same hash after expiry."""
        our_addr, our_key, proposer_addr = _keys()
        svc, broker = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        await svc._handle_request(_header(100, "0xaaaa", proposer_addr, 0))
        assert len(broker.published) == 1

        # the lock file is lost entirely; the journal survives on the same disk
        (tmp_path / "locks.json").unlink()
        svc2, _broker2 = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        svc2._ensure_round_locks_loaded()
        assert svc2._signed_once_contains(100, "0xaaaa", None), (
            "the journal must rebuild the never-resign memory even when the lock file is gone"
        )


class TestControlsUnaffected:
    @pytest.mark.asyncio
    async def test_clean_restart_refuses_the_rival(self, monkeypatch, tmp_path):
        """Control: a readable file keeps the pre-fix protection exactly."""
        our_addr, our_key, proposer_addr = _keys()
        svc, broker = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        await svc._handle_request(_header(100, "0xaaaa", proposer_addr, 0))
        assert len(broker.published) == 1

        svc2, broker2 = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        await svc2._handle_request(_header(100, "0xbbbb", proposer_addr, 1))
        assert not broker2.published

    @pytest.mark.asyncio
    async def test_missing_file_signs_normally(self, monkeypatch, tmp_path):
        """Control: the missing-file case is the accepted #2190 risk — no gate."""
        our_addr, our_key, proposer_addr = _keys()
        svc, broker = _service(monkeypatch, our_addr, our_key, proposer_addr, tmp_path)
        assert not (tmp_path / "locks.json").exists()
        await svc._handle_request(_header(100, "0xaaaa", proposer_addr, 0))
        assert len(broker.published) == 1
