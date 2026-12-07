"""#4171: POST /v1/grants/{id}/disburse wired to a treasury-signed TRANSFER.

Pins the payout leg ordering: milestone APPROVED -> DISBURSING reservation
(+ grant headroom) before submit, PAID + tx hash only after seal, released
reservation on provable submit failure, and a held DISBURSING reservation
when the tx is submitted but unsealed.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from aitbc.auth import create_access_token
from aitbc.exceptions import AITBCError, AmbiguousRequestError, NetworkError
from coordinator_api.contexts.developer.domain.developer import Developer
from coordinator_api.contexts.governance.domain.grant import (
    GrantMilestone,
    GrantProposal,
    GrantStatus,
    MilestoneStatus,
)
from coordinator_api.contexts.governance.routers.grants import get_grant_payout_service
from coordinator_api.contexts.governance.services.grant_payout import (
    GrantPayoutAmbiguousSubmit,
    GrantPayoutError,
    GrantPayoutService,
)
from coordinator_api.main import app

BASE = "/v1/grants"
WALLET = "0x" + "ab" * 20
TREASURY = "0x" + "cd" * 20


def _admin() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token('admin-a', 'admin')}"}


def _seed(session: Session) -> tuple[GrantProposal, GrantMilestone]:
    dev = Developer(wallet_address=WALLET, name="Grantee")
    session.add(dev)
    session.commit()
    grant = GrantProposal(
        developer_id=dev.id,
        title="Payout grant",
        description="desc",
        requested_amount=Decimal("100"),
        approved_amount=Decimal("100"),
        status=GrantStatus.APPROVED,
    )
    session.add(grant)
    session.commit()
    milestone = GrantMilestone(
        grant_id=grant.id,
        title="M1",
        description="milestone",
        amount=Decimal("40"),
        status=MilestoneStatus.APPROVED,
    )
    session.add(milestone)
    session.commit()
    return grant, milestone


class _FakePayout:
    """Stand-in for GrantPayoutService — no chain, scripted outcomes."""

    def __init__(
        self,
        *,
        configured: bool = True,
        seal: bool = True,
        submit_exc: Exception | None = None,
        reconcile: tuple[str, str | None] = ("absent", None),
    ):
        self.configured = configured
        self.treasury_address = TREASURY if configured else ""
        self._seal = seal
        self._submit_exc = submit_exc
        self._reconcile = reconcile
        self.submitted: list[dict[str, Any]] = []
        self.reconciled: list[dict[str, Any]] = []

    async def submit_transfer(self, **kwargs: Any) -> str:
        self.submitted.append(kwargs)
        if self._submit_exc is not None:
            raise self._submit_exc
        return "0x" + "11" * 32

    async def find_submitted_transfer(self, **kwargs: Any) -> str | None:
        return None

    async def reconcile_ambiguous_submit(self, **kwargs: Any) -> tuple[str, str | None]:
        self.reconciled.append(kwargs)
        return self._reconcile

    async def wait_for_seal(self, tx_hash: str) -> bool:
        return self._seal


def _override_payout(payout: _FakePayout):
    app.dependency_overrides[get_grant_payout_service] = lambda: payout


@pytest.fixture
def payout_client(client: TestClient, db_session: Session):
    yield client, db_session
    app.dependency_overrides.pop(get_grant_payout_service, None)


@pytest.mark.unit
def test_disburse_requires_milestone_id(payout_client) -> None:
    client, session = payout_client
    grant, _ = _seed(session)
    _override_payout(_FakePayout())
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"amount": "1"}, headers=_admin())
    assert resp.status_code == 400
    assert "milestone_id" in resp.json()["detail"]


@pytest.mark.unit
def test_disburse_unconfigured_treasury_501(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override_payout(_FakePayout(configured=False))
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 501
    session.expire_all()
    assert session.get(GrantMilestone, milestone.id).status == MilestoneStatus.APPROVED


@pytest.mark.unit
def test_disburse_sealed_marks_paid_with_tx_hash(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    fake = _FakePayout()
    _override_payout(fake)
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 200, resp.text
    assert Decimal(resp.json()["disbursed_amount"]) == Decimal("40")
    session.expire_all()
    fresh_m = session.get(GrantMilestone, milestone.id)
    assert fresh_m.status == MilestoneStatus.PAID
    assert fresh_m.evidence["disbursement"]["tx_hash"] == "0x" + "11" * 32
    fresh_g = session.get(GrantProposal, grant.id)
    assert fresh_g.disbursed_amount == Decimal("40")
    assert fresh_g.payout_reserved_amount == Decimal("0")
    # The payout leg saw the milestone amount and the grantee wallet.
    assert fake.submitted[0]["to_address"] == WALLET
    assert fake.submitted[0]["amount_ait"] == Decimal("40")


@pytest.mark.unit
def test_disburse_submit_failure_releases_reservation(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override_payout(_FakePayout(submit_exc=GrantPayoutError("rpc down")))
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 502
    session.expire_all()
    assert session.get(GrantMilestone, milestone.id).status == MilestoneStatus.APPROVED
    assert session.get(GrantProposal, grant.id).payout_reserved_amount == Decimal("0")


@pytest.mark.unit
def test_disburse_ambiguous_submit_sealed_probe_recovers(payout_client) -> None:
    """#4382: ambiguous submit + sealed probe hit -> recovered hash, normal flow."""
    client, session = payout_client
    grant, milestone = _seed(session)
    recovered = "0x" + "22" * 32
    _override_payout(
        _FakePayout(
            submit_exc=GrantPayoutAmbiguousSubmit("timeout after send"),
            reconcile=("sealed", recovered),
        )
    )
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 200, resp.text
    session.expire_all()
    fresh_m = session.get(GrantMilestone, milestone.id)
    assert fresh_m.status == MilestoneStatus.PAID
    assert fresh_m.evidence["disbursement"]["tx_hash"] == recovered


@pytest.mark.unit
def test_disburse_ambiguous_submit_pending_keeps_reservation(payout_client) -> None:
    """#4382: ambiguous submit + mempool hit -> 504, reservation stays DISBURSING."""
    client, session = payout_client
    grant, milestone = _seed(session)
    fake = _FakePayout(
        submit_exc=GrantPayoutAmbiguousSubmit("timeout after send"),
        reconcile=("pending", "0x" + "33" * 32),
    )
    _override_payout(fake)
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 504
    session.expire_all()
    fresh_m = session.get(GrantMilestone, milestone.id)
    assert fresh_m.status == MilestoneStatus.DISBURSING
    assert fresh_m.evidence["disbursement"]["tx_hash"] == "0x" + "33" * 32
    assert session.get(GrantProposal, grant.id).payout_reserved_amount == Decimal("40")
    assert fake.reconciled  # the reconcile probe actually ran


@pytest.mark.unit
def test_disburse_ambiguous_submit_unknown_keeps_reservation(payout_client) -> None:
    """#4382: ambiguous submit + unreadable probes -> 503, reservation kept."""
    client, session = payout_client
    grant, milestone = _seed(session)
    _override_payout(
        _FakePayout(
            submit_exc=GrantPayoutAmbiguousSubmit("timeout after send"),
            reconcile=("unknown", None),
        )
    )
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 503
    session.expire_all()
    fresh_m = session.get(GrantMilestone, milestone.id)
    assert fresh_m.status == MilestoneStatus.DISBURSING
    assert session.get(GrantProposal, grant.id).payout_reserved_amount == Decimal("40")


@pytest.mark.unit
def test_disburse_ambiguous_submit_absent_releases(payout_client) -> None:
    """#4382: ambiguous submit + both probes clean -> release, 502."""
    client, session = payout_client
    grant, milestone = _seed(session)
    _override_payout(
        _FakePayout(
            submit_exc=GrantPayoutAmbiguousSubmit("timeout after send"),
            reconcile=("absent", None),
        )
    )
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 502
    session.expire_all()
    assert session.get(GrantMilestone, milestone.id).status == MilestoneStatus.APPROVED
    assert session.get(GrantProposal, grant.id).payout_reserved_amount == Decimal("0")


@pytest.mark.unit
def test_disburse_unsealed_keeps_disbursing_reservation(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override_payout(_FakePayout(seal=False))
    resp = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert resp.status_code == 504
    assert "0x" + "11" * 32 in resp.json()["detail"]
    session.expire_all()
    fresh_m = session.get(GrantMilestone, milestone.id)
    assert fresh_m.status == MilestoneStatus.DISBURSING
    assert fresh_m.evidence["disbursement"]["tx_hash"] == "0x" + "11" * 32
    # Headroom stays reserved — the tx may still land.
    assert session.get(GrantProposal, grant.id).payout_reserved_amount == Decimal("40")


@pytest.mark.unit
def test_disburse_paid_milestone_rejected(payout_client) -> None:
    client, session = payout_client
    grant, milestone = _seed(session)
    _override_payout(_FakePayout())
    first = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert first.status_code == 200
    second = client.post(f"{BASE}/{grant.id}/disburse", json={"milestone_id": milestone.id}, headers=_admin())
    assert second.status_code == 400
    assert "already paid" in second.json()["detail"].lower()


@pytest.mark.unit
def test_claim_reserves_headroom_and_blocks_overspend(db_session: Session) -> None:
    from coordinator_api.contexts.governance.services.grant_service import GrantService

    grant, milestone = _seed(db_session)
    svc = GrantService(db_session)
    claimed_grant, claimed_m = svc.claim_milestone_for_payout(grant.id, milestone.id)
    assert claimed_m.status == MilestoneStatus.DISBURSING
    assert claimed_grant.payout_reserved_amount == Decimal("40")
    # A second milestone for 70 would exceed approved-disbursed-reserved (60).
    big = GrantMilestone(grant_id=grant.id, title="M2", description="d", amount=Decimal("70"), status=MilestoneStatus.APPROVED)
    db_session.add(big)
    db_session.commit()
    with pytest.raises(ValueError, match="approved balance"):
        svc.claim_milestone_for_payout(grant.id, big.id)
    small = GrantMilestone(
        grant_id=grant.id, title="M3", description="d", amount=Decimal("60"), status=MilestoneStatus.APPROVED
    )
    db_session.add(small)
    db_session.commit()
    svc.claim_milestone_for_payout(grant.id, small.id)
    svc.release_milestone_payout(grant.id, small.id)
    assert db_session.get(GrantMilestone, small.id).status == MilestoneStatus.APPROVED


@pytest.mark.unit
def test_payout_service_unconfigured_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GRANT_TREASURY_ADDRESS", raising=False)
    monkeypatch.delenv("GRANT_TREASURY_PRIVATE_KEY", raising=False)
    svc = GrantPayoutService()
    assert svc.configured is False


def _bare_payout_service() -> GrantPayoutService:
    svc = GrantPayoutService.__new__(GrantPayoutService)
    svc.treasury_address = TREASURY
    svc.treasury_private_key = "0x" + "01" * 32
    return svc


@pytest.mark.asyncio
async def test_submit_ambiguous_request_maps_to_ambiguous_submit_no_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4382: a post-send AmbiguousRequestError must surface as
    GrantPayoutAmbiguousSubmit and must NOT be retried (the tx may be pooled)."""
    svc = _bare_payout_service()
    calls = {"submit": 0}

    async def _nonce(_addr: str) -> int:
        return 7

    def _sign(_tx: dict[str, Any]) -> str:
        return "sig"

    async def _submit(_tx: dict[str, Any], _sig: str) -> str:
        calls["submit"] += 1
        raise AmbiguousRequestError("post-send timeout")

    monkeypatch.setattr(svc, "_get_nonce", _nonce)
    monkeypatch.setattr(svc, "_sign_tx", _sign)
    monkeypatch.setattr(svc, "_submit_tx", _submit)
    with pytest.raises(GrantPayoutAmbiguousSubmit):
        await svc._submit_with_nonce_retry({"nonce": 0})
    assert calls["submit"] == 1


@pytest.mark.asyncio
async def test_submit_definite_network_error_releases_as_plain_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4382: a definite pre-send NetworkError stays GrantPayoutError —
    the route releases the reservation without probing."""
    svc = _bare_payout_service()

    async def _nonce(_addr: str) -> int:
        return 7

    def _sign(_tx: dict[str, Any]) -> str:
        return "sig"

    async def _submit(_tx: dict[str, Any], _sig: str) -> str:
        raise NetworkError("connection refused")

    monkeypatch.setattr(svc, "_get_nonce", _nonce)
    monkeypatch.setattr(svc, "_sign_tx", _sign)
    monkeypatch.setattr(svc, "_submit_tx", _submit)
    with pytest.raises(GrantPayoutError) as excinfo:
        await svc._submit_with_nonce_retry({"nonce": 0})
    assert not isinstance(excinfo.value, GrantPayoutAmbiguousSubmit)


@pytest.mark.asyncio
async def test_submit_nonce_refusal_still_retries_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4382: nonce-refusal retry behaviour is unchanged — two refusals
    surface as a definite GrantPayoutError."""
    svc = _bare_payout_service()
    calls = {"submit": 0}

    async def _nonce(_addr: str) -> int:
        return calls["submit"] + 1

    def _sign(_tx: dict[str, Any]) -> str:
        return "sig"

    async def _submit(_tx: dict[str, Any], _sig: str) -> str:
        calls["submit"] += 1
        raise NetworkError("nonce slot already used")

    monkeypatch.setattr(svc, "_get_nonce", _nonce)
    monkeypatch.setattr(svc, "_sign_tx", _sign)
    monkeypatch.setattr(svc, "_submit_tx", _submit)
    with pytest.raises(GrantPayoutError, match="refused on nonce twice"):
        await svc._submit_with_nonce_retry({"nonce": 0})
    assert calls["submit"] == 2


# ---------------------------------------------------------------------------
# #4382 rework: reconcile_ambiguous_submit service-level pins — the fail-closed
# classification itself, with AITBCHTTPClient scripted per probe.
# ---------------------------------------------------------------------------

RECIPIENT = "0x" + "ee" * 20
RECONCILE_MILESTONE = "mile-4382"
RECONCILE_AMOUNT = Decimal("50")


def _reconcile_payout_service() -> GrantPayoutService:
    svc = _bare_payout_service()
    svc.blockchain_rpc_url = "http://chain.test"
    svc.chain_id = "test-chain"
    return svc


def _patch_chain_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    sealed: Any = None,
    mempool: Any = None,
    sealed_exc: Exception | None = None,
    mempool_exc: Exception | None = None,
) -> None:
    """Script the two reconcile probes: sealed via ``get_json`` on
    /rpc/transactions, pending via ``get`` on /mempool."""

    class _Client:
        def __init__(self, timeout: float | None = None) -> None:
            pass

        def get_json(self, url: str, params: dict | None = None) -> Any:
            if sealed_exc is not None:
                raise sealed_exc
            return [] if sealed is None else sealed

        def get(self, url: str, params: dict | None = None) -> Any:
            if mempool_exc is not None:
                raise mempool_exc
            return {"transactions": []} if mempool is None else mempool

    monkeypatch.setattr(
        "coordinator_api.contexts.governance.services.grant_payout.AITBCHTTPClient",
        _Client,
    )


def _units() -> int:
    from aitbc.utils.units import ait_to_units

    return ait_to_units(RECONCILE_AMOUNT)


def _sealed_row(tx_hash: str = "0xsealed1") -> dict[str, Any]:
    return {"tx_hash": tx_hash, "payload": {"milestone_id": RECONCILE_MILESTONE, "amount": _units()}}


def _mempool_row(tx_hash: str = "0xpending1") -> dict[str, Any]:
    return {
        "transactions": [
            {
                "type": "TRANSFER",
                "from": TREASURY,
                "tx_hash": tx_hash,
                "payload": {"milestone_id": RECONCILE_MILESTONE, "amount": _units()},
            }
        ]
    }


@pytest.mark.asyncio
async def test_reconcile_sealed_probe_error_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4382: a sealed-probe failure is 'unknown', never 'absent' — the
    mutation the validator ran (unknown->absent) must fail a pin."""
    svc = _reconcile_payout_service()
    _patch_chain_client(monkeypatch, sealed_exc=AITBCError("rpc down"))
    state, tx_hash = await svc.reconcile_ambiguous_submit(
        to_address=RECIPIENT, amount_ait=RECONCILE_AMOUNT, milestone_id=RECONCILE_MILESTONE
    )
    assert (state, tx_hash) == ("unknown", None)


@pytest.mark.asyncio
async def test_reconcile_sealed_malformed_body_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _reconcile_payout_service()
    _patch_chain_client(monkeypatch, sealed={"not": "a list"})
    state, tx_hash = await svc.reconcile_ambiguous_submit(
        to_address=RECIPIENT, amount_ait=RECONCILE_AMOUNT, milestone_id=RECONCILE_MILESTONE
    )
    assert (state, tx_hash) == ("unknown", None)


@pytest.mark.asyncio
async def test_reconcile_pending_hit_wins_over_sealed_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pooled tx is the strongest evidence the submit reached the node —
    it beats a clean sealed miss."""
    svc = _reconcile_payout_service()
    _patch_chain_client(monkeypatch, sealed=[], mempool=_mempool_row())
    state, tx_hash = await svc.reconcile_ambiguous_submit(
        to_address=RECIPIENT, amount_ait=RECONCILE_AMOUNT, milestone_id=RECONCILE_MILESTONE
    )
    assert (state, tx_hash) == ("pending", "0xpending1")


@pytest.mark.asyncio
async def test_reconcile_sealed_hit_returns_sealed(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _reconcile_payout_service()
    _patch_chain_client(monkeypatch, sealed=[_sealed_row()], mempool={"transactions": []})
    state, tx_hash = await svc.reconcile_ambiguous_submit(
        to_address=RECIPIENT, amount_ait=RECONCILE_AMOUNT, milestone_id=RECONCILE_MILESTONE
    )
    assert (state, tx_hash) == ("sealed", "0xsealed1")


@pytest.mark.asyncio
async def test_reconcile_both_probes_clean_empty_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a clean empty answer from BOTH probes proves the submit never
    landed — the one state allowed to release the reservation."""
    svc = _reconcile_payout_service()
    _patch_chain_client(monkeypatch, sealed=[], mempool={"transactions": []})
    state, tx_hash = await svc.reconcile_ambiguous_submit(
        to_address=RECIPIENT, amount_ait=RECONCILE_AMOUNT, milestone_id=RECONCILE_MILESTONE
    )
    assert (state, tx_hash) == ("absent", None)


@pytest.mark.asyncio
async def test_reconcile_mempool_probe_error_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    svc = _reconcile_payout_service()
    _patch_chain_client(monkeypatch, sealed=[], mempool_exc=AITBCError("mempool down"))
    state, tx_hash = await svc.reconcile_ambiguous_submit(
        to_address=RECIPIENT, amount_ait=RECONCILE_AMOUNT, milestone_id=RECONCILE_MILESTONE
    )
    assert (state, tx_hash) == ("unknown", None)


@pytest.mark.asyncio
async def test_reconcile_bad_recipient_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unparseable recipient can never be proven absent."""
    svc = _reconcile_payout_service()
    _patch_chain_client(monkeypatch)
    state, tx_hash = await svc.reconcile_ambiguous_submit(
        to_address="not-an-address", amount_ait=RECONCILE_AMOUNT, milestone_id=RECONCILE_MILESTONE
    )
    assert (state, tx_hash) == ("unknown", None)
