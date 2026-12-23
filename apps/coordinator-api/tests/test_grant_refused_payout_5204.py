"""#5204: a refused grant payout must never set the milestone to paid.

The sealed scan matches rows by milestone+amount but never looked at the
transfer's status — and the node keeps refused transactions in the same
history list. A rejected/failed payout therefore read as "sealed": the
milestone went PAID, the counters moved, and the applicant got nothing —
permanently, since a paid milestone cannot be disbursed again.

The auditor's wants, pinned:

- only a confirmed transfer with a block height counts as paid;
- a refused transfer leads to a release once its nonce is used up — the
  slot is provably dead when a *different* confirmed treasury transfer
  occupies the same nonce (a monotonic witness, race-free); while the
  slot is unresolved the reservation stays, because a content-identical
  resubmission can still flip the row to confirmed (#2745);
- rows with refused/terminal statuses never count as payment.

Harness mirrors test_grant_disburse_payout_4171 — a param-aware mock
chain distinguishing the sender+recipient payout scan from the
sender-only nonce-witness scan.
"""

from decimal import Decimal
from typing import Any

import pytest

from coordinator_api.contexts.governance.services.grant_payout import GrantPayoutService

TREASURY = "0x" + "cd" * 20
RECIPIENT = "0x" + "ee" * 20
MILESTONE = "mile-5204"
AMOUNT = Decimal("40")


def _units() -> int:
    from aitbc.utils.units import ait_to_units

    return ait_to_units(AMOUNT)


def _service() -> GrantPayoutService:
    svc = GrantPayoutService.__new__(GrantPayoutService)
    svc.blockchain_rpc_url = "http://chain.test"
    svc.chain_id = "test-chain"
    svc.treasury_address = TREASURY
    return svc


def _match_row(tx_hash: str, *, status: str, block_height: int | None, nonce: int) -> dict[str, Any]:
    return {
        "transaction_id": 1000,
        "tx_hash": tx_hash,
        "status": status,
        "block_height": block_height,
        "nonce": nonce,
        "payload": {"milestone_id": MILESTONE, "amount": _units()},
    }


def _occupant_row(tx_hash: str, *, nonce: int) -> dict[str, Any]:
    """A confirmed treasury transfer to some other recipient at ``nonce``."""
    return {
        "transaction_id": 1001,
        "tx_hash": tx_hash,
        "status": "confirmed",
        "block_height": 500,
        "nonce": nonce,
        "payload": {"milestone_id": "other-milestone", "amount": _units()},
    }


def _patch_chain(monkeypatch: pytest.MonkeyPatch, *, payout_rows: list, sender_rows: list) -> None:
    """Param-aware mock: the payout scan queries sender+recipient, the
    nonce-witness scan queries sender only."""

    class _Client:
        def __init__(self, timeout: float | None = None) -> None:
            pass

        def get_json(self, url: str, params: dict | None = None) -> Any:
            params = params or {}
            if params.get("recipient"):
                return list(payout_rows)
            return list(sender_rows)

        def get(self, url: str, params: dict | None = None) -> Any:
            return {"transactions": [], "raw_window_truncated": False}

    monkeypatch.setattr(
        "coordinator_api.contexts.governance.services.grant_payout.AITBCHTTPClient",
        _Client,
    )


@pytest.mark.asyncio
async def test_confirmed_transfer_with_block_height_counts_as_paid(monkeypatch):
    """Control — the audit's first table row keeps its meaning."""
    svc = _service()
    _patch_chain(
        monkeypatch,
        payout_rows=[_match_row("0xpaid", status="confirmed", block_height=500, nonce=7)],
        sender_rows=[],
    )
    state, found = await svc.reconcile_ambiguous_submit(to_address=RECIPIENT, amount_ait=AMOUNT, milestone_id=MILESTONE)
    assert (state, found) == ("sealed", "0xpaid")


@pytest.mark.asyncio
async def test_rejected_transfer_never_counts_as_paid(monkeypatch):
    """Attack pin — the audit's third table row: a rejected transfer must
    NOT pay the milestone out. While its nonce slot is unresolved the
    reservation is kept — a content-identical resubmission can still seal
    (#2745), so releasing here would be the double payment."""
    svc = _service()
    _patch_chain(
        monkeypatch,
        payout_rows=[_match_row("0xrefused", status="rejected", block_height=None, nonce=7)],
        sender_rows=[],
    )
    state, _found = await svc.reconcile_ambiguous_submit(to_address=RECIPIENT, amount_ait=AMOUNT, milestone_id=MILESTONE)
    assert state != "sealed", "a refused transfer counted as paid"
    assert state != "absent", "released while the nonce slot is still live — the resubmission can still seal"


@pytest.mark.asyncio
async def test_failed_transfer_never_counts_as_paid(monkeypatch):
    """Attack pin — the audit's fourth table row: status 'failed' same as
    'rejected'."""
    svc = _service()
    _patch_chain(
        monkeypatch,
        payout_rows=[_match_row("0xfailed", status="failed", block_height=None, nonce=7)],
        sender_rows=[],
    )
    state, _found = await svc.reconcile_ambiguous_submit(to_address=RECIPIENT, amount_ait=AMOUNT, milestone_id=MILESTONE)
    assert state != "sealed", "a failed transfer counted as paid"
    assert state != "absent", "released while the nonce slot is still live"


@pytest.mark.asyncio
async def test_refused_transfer_releases_once_nonce_dead(monkeypatch):
    """The auditor's second want: once the nonce is used up — a DIFFERENT
    confirmed treasury transfer occupies slot 7 — the refused envelope can
    never execute, so the reservation releases for a clean retry."""
    svc = _service()
    _patch_chain(
        monkeypatch,
        payout_rows=[_match_row("0xrefused", status="rejected", block_height=None, nonce=7)],
        sender_rows=[_occupant_row("0xother-spend", nonce=7)],
    )
    state, _found = await svc.reconcile_ambiguous_submit(to_address=RECIPIENT, amount_ait=AMOUNT, milestone_id=MILESTONE)
    assert state == "absent", f"nonce slot provably dead but no release: {state}"


@pytest.mark.asyncio
async def test_same_hash_occupant_is_not_a_death_witness(monkeypatch):
    """Guard: the wallet of death witnesses is the different hash — the same
    hash confirming is the payout itself, never a reason to release."""
    svc = _service()
    _patch_chain(
        monkeypatch,
        payout_rows=[_match_row("0xrefused", status="rejected", block_height=None, nonce=7)],
        sender_rows=[_occupant_row("0xrefused", nonce=7)],
    )
    state, _found = await svc.reconcile_ambiguous_submit(to_address=RECIPIENT, amount_ait=AMOUNT, milestone_id=MILESTONE)
    assert state != "absent", "the envelope's own hash must never witness its own death"


@pytest.mark.asyncio
async def test_confirmed_without_block_height_is_not_paid(monkeypatch):
    """The auditor's exact bar: confirmed WITH a block height. A row missing
    the height is anomalous — never payment evidence, and never a release
    either: the reservation stays."""
    svc = _service()
    _patch_chain(
        monkeypatch,
        payout_rows=[_match_row("0xoddrow", status="confirmed", block_height=None, nonce=7)],
        sender_rows=[],
    )
    state, found = await svc.reconcile_ambiguous_submit(to_address=RECIPIENT, amount_ait=AMOUNT, milestone_id=MILESTONE)
    assert state != "sealed", "confirmed without a block height counted as paid"
    assert state != "absent", "an anomalous possibly-live row must never release"


@pytest.mark.asyncio
async def test_unmatched_history_still_absent(monkeypatch):
    """Control — the audit's second table row: a genuinely absent submit
    still releases (the reconciler's reason to exist)."""
    svc = _service()
    _patch_chain(monkeypatch, payout_rows=[], sender_rows=[])
    state, _found = await svc.reconcile_ambiguous_submit(to_address=RECIPIENT, amount_ait=AMOUNT, milestone_id=MILESTONE)
    assert state == "absent"


@pytest.mark.asyncio
async def test_inline_request_path_ignores_refused_transfer(monkeypatch):
    """The request path after a lost answer reads the same search — the
    audit's 'same fault by reading'. A refused transfer must not answer it."""
    svc = _service()
    _patch_chain(
        monkeypatch,
        payout_rows=[_match_row("0xrefused", status="rejected", block_height=None, nonce=7)],
        sender_rows=[],
    )
    found = await svc.find_submitted_transfer(to_address=RECIPIENT, amount_ait=AMOUNT, milestone_id=MILESTONE)
    assert found is None, f"the inline path read a refused transfer as the payout: {found}"
