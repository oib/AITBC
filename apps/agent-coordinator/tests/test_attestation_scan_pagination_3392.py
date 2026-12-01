"""#3392 pins: ``find_sealed_attestation`` must not treat a short first page
as proven absence.

The exploit: the buyer (or anyone able to seal ``GPU_MARKET`` txs carrying
the victim's ``job_id``) seals 50+ junk transactions *after* the real
attestation. The chain index returns newest-first, so the real record is
pushed out of the ``limit=50`` window. Unfixed code sees a full page with
no match... actually a *short-looking* answer and returns ``None`` — a
"proven absence" — so the expire sweep refunds an attested escrow and the
provider is never paid.

Arms pinned here:

1. An attestation sitting beyond page 1 (behind >50 newer junk rows) is
   still discovered — the scan pages with ``before_id`` until exhausted.
2. A probe that fails *mid-scan* is unknown (:class:`AttestationProbeError`),
   never absence — deferral, not refund.
3. Exceeding the page cap is unknown, never absence.
4. A full page containing rows with no usable ``transaction_id`` cursor is
   unknown — the scan cannot prove it paged past them.
5. Guards: the lock-position boundary still stops the scan early, and a
   match on page 1 stops paging immediately (older pages cannot win).
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from agent_app.services.attestation import (  # noqa: E402
    AttestationProbeError,
    find_sealed_attestation,
)

BUYER = "0xBuyer"
PROVIDER = "0xProvider"
TASK_ID = "atask_3392_paged"
JOB_TX = "0x" + "ab" * 32


def _attestation_row(tx_hash: str, task_id: str, *, height: int, tx_id: int) -> dict:
    return {
        "transaction_id": tx_id,
        "tx_hash": tx_hash,
        "block_height": height,
        "sender": BUYER,
        "type": "GPU_MARKET",
        "status": "confirmed",
        "payload": {
            "action": "software_job",
            "status": "completed",
            "job_id": task_id,
            "result_hash": "0x" + "cd" * 32,
            "buyer_address": BUYER,
            "provider_address": PROVIDER,
            "actual_cost": "1",
        },
    }


def _junk_row(tx_id: int, *, height: int = 9, task_id: str = TASK_ID) -> dict:
    """A sender-chosen GPU_MARKET row that matches the job_id filter but
    fails every attestation predicate (wrong action, wrong sender)."""
    return {
        "transaction_id": tx_id,
        "tx_hash": "0x" + f"{tx_id % 0xFFFFFF:06x}" + "00" * 29,
        "block_height": height,
        "sender": "0xJunkSender",
        "type": "GPU_MARKET",
        "status": "confirmed",
        "payload": {"action": "bid", "job_id": task_id},
    }


class _PagingRPC:
    """ChainEscrowClient stand-in honouring limit + before_id like the
    chain's ``/rpc/transactions`` (newest-first, id < before_id)."""

    def __init__(self, rows, *, fail_on_call: int | None = None, drop_ids: set[int] | None = None):
        self.rows = sorted(rows, key=lambda r: int(r["transaction_id"]), reverse=True)
        self.calls: list[int | None] = []
        self.fail_on_call = fail_on_call
        self.drop_ids = drop_ids or set()

    def list_transactions(self, *, transaction_type, job_id, chain_id=None, limit=50, before_id=None):
        assert transaction_type == "GPU_MARKET"
        self.calls.append(before_id)
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            return None
        eligible = [r for r in self.rows if (r.get("payload") or {}).get("job_id") == job_id]
        if before_id is not None:
            eligible = [r for r in eligible if int(r["transaction_id"]) < before_id]
        page = eligible[:limit]
        out = []
        for r in page:
            r = dict(r)
            if r.get("transaction_id") in self.drop_ids:
                del r["transaction_id"]
            out.append(r)
        return out


def _find(rpc, **over):
    kwargs = {"task_id": TASK_ID, "chain_id": "ait-test-chain", "buyer": BUYER, "provider": PROVIDER}
    kwargs.update(over)
    return find_sealed_attestation(rpc, **kwargs)


class TestAttestationBeyondFirstPage:
    def test_attestation_behind_60_junk_rows_is_found(self):
        """Headline: 60 post-lock junk rows push the real attestation out of
        the newest-50 window. Unfixed returns None (proven absence) → the
        expire sweep would refund an attested escrow."""
        rows = [_attestation_row(JOB_TX, TASK_ID, height=5, tx_id=1)]
        rows += [_junk_row(i) for i in range(2, 62)]  # ids 2..61, all newer
        rpc = _PagingRPC(rows)
        found = _find(rpc, not_before=(1, 0))
        assert found is not None and found.tx_hash == JOB_TX
        assert len(rpc.calls) == 2  # page 1 (junk) + page 2 (attestation)
        assert rpc.calls[1] == 12  # cursor = lowest id seen on page 1

    def test_match_on_page_one_stops_paging(self):
        """Guard: once the newest possible winner is found, older pages
        cannot displace it — no extra RPC calls."""
        rows = [_attestation_row(JOB_TX, TASK_ID, height=9, tx_id=100)]
        rows += [_junk_row(i) for i in range(1, 100)]
        rpc = _PagingRPC(rows)
        found = _find(rpc, not_before=(1, 0))
        assert found is not None and found.tx_hash == JOB_TX
        assert len(rpc.calls) == 1


class TestMidScanFailuresAreUnknown:
    def test_failed_second_page_raises_probe_error(self):
        """Page 1 is a full page of post-lock junk; the attestation is on
        page 2 but the probe fails there. Unknown must defer the refund —
        unfixed code never asked for page 2 and returned absence."""
        rows = [_attestation_row(JOB_TX, TASK_ID, height=5, tx_id=1)]
        rows += [_junk_row(i) for i in range(2, 52)]  # exactly 50 junk rows
        rpc = _PagingRPC(rows, fail_on_call=2)
        with pytest.raises(AttestationProbeError):
            _find(rpc, not_before=(1, 0))
        assert len(rpc.calls) == 2

    def test_page_cap_is_unknown_never_absent(self):
        """>20 full pages of post-lock junk and still no boundary: the scan
        cannot prove absence, so it must raise — not return None."""
        rows = [_junk_row(i) for i in range(1, 1201)]  # 24 pages worth
        rpc = _PagingRPC(rows)
        with pytest.raises(AttestationProbeError):
            _find(rpc, not_before=(1, 0))
        assert len(rpc.calls) == 20

    def test_unpageable_full_page_is_unknown(self):
        """A full page containing a row with no transaction_id cannot be
        paged past reliably — unknown, not absent."""
        # 60 junk rows; the NEWEST (id 60) comes back without its cursor,
        # landing inside the full first page with 10 rows still behind it.
        rows = [_junk_row(i) for i in range(1, 61)]
        rpc = _PagingRPC(rows, drop_ids={60})
        with pytest.raises(AttestationProbeError):
            _find(rpc, not_before=(1, 0))
        assert len(rpc.calls) == 1


class TestBoundaryStillApplies:
    def test_pre_lock_junk_stops_scan_at_boundary(self):
        """Guard: rows sealed BEFORE the lock can never match — once a
        page's oldest row is pre-lock, every older row is too, so the scan
        proves absence without paging the job's whole history."""
        # 30 post-lock junk rows (ids 171..200, height 9) newest, then 170
        # pre-lock junk rows (ids 1..170, height 3 — pos always < (5,1)).
        rows = [_junk_row(i, height=3) for i in range(1, 171)] + [_junk_row(i, height=9) for i in range(171, 201)]
        rpc = _PagingRPC(rows)
        assert _find(rpc, not_before=(5, 1)) is None
        # Page 1 = ids 200..151; its oldest row (id 151, pos (3,151) <=
        # (5,1)) proves everything older is pre-lock → exactly 1 call.
        assert len(rpc.calls) == 1

    def test_proven_absence_still_returns_none(self):
        """Guard: a genuinely exhausted scan with no match is still a
        proven absence (None), not an error."""
        rows = [_junk_row(i) for i in range(1, 30)]
        rpc = _PagingRPC(rows)
        assert _find(rpc, not_before=(1, 0)) is None
        assert len(rpc.calls) == 1
