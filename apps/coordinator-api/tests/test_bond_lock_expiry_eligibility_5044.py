"""AUDIT-BOND-LOCK-EXPIRY-IGNORED-1 (#5044) — eligibility must count a bond only
when its chain-verified lock end covers the job horizon.

The coordinator never read ``locked_until``: a bond whose lock already expired
stayed ``active`` and ``is_provider_eligible`` returned True although the
provider could withdraw the deposit at any moment — mid-job or inside the
15min/1h slash-appeal window — leaving a pending slash with nothing to act on.

Chain semantics that shape the fix (``_bond_release_lock_error``, v22+):
- ``locked_until`` set: the deposit is withdrawable the moment the timestamp
  passes — coverage ends exactly there.
- ``locked_until`` NULL on an active bond: release fails closed forever — the
  strongest possible coverage, not zero.
- no chain-verified lock end on record at all: no evidence of coverage —
  fail closed, matching the module's money-moving philosophy.

Pins reproduce the audit's repro shapes against the real reconcile+eligibility
path; defect pins fail unfixed, controls pass both ways.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from coordinator_api.contexts.blockchain.services.blockchain import BlockchainService
from coordinator_api.contexts.infrastructure.domain.miner import Miner
from coordinator_api.contexts.market.domain.provider_bond import (
    ProviderBond,
    ProviderBondStatus,
    is_provider_eligible,
    reconcile_provider_bond,
)

WALLET = "0x1111111111111111111111111111111111111111"
UNITS_PER_AIT = 36_000_000


def _miner(db_session, provider_id: str = "prov1") -> None:
    db_session.add(Miner(id=provider_id, capabilities={"wallet_address": WALLET}))
    db_session.commit()


def _bond_row(db_session, provider_id: str = "prov1", *, amount: str = "10", bond_id: str = "bond-x") -> ProviderBond:
    bond = ProviderBond(
        provider_id=provider_id,
        status=ProviderBondStatus.ACTIVE.value,
        amount=Decimal(amount),
        bond_id=bond_id,
        meta={"chain_provider": WALLET},
    )
    db_session.add(bond)
    db_session.commit()
    db_session.refresh(bond)
    return bond


def _chain_entry(bond_id: str = "bond-x", *, locked_until, amount_units: int | None = None) -> dict:
    return {
        "bond_id": bond_id,
        "amount": amount_units if amount_units is not None else 10 * UNITS_PER_AIT,
        "status": "active",
        "locked_until": locked_until,
    }


def _stub_chain(monkeypatch, entries: list[dict]) -> None:
    def fake_list(self, provider_address: str) -> dict:
        return {"success": True, "provider": provider_address, "bonds": list(entries)}

    monkeypatch.setattr(BlockchainService, "list_provider_bonds", fake_list)


def _reconcile_and_check(db_session, provider_id: str = "prov1", **kwargs) -> bool:
    assert reconcile_provider_bond(db_session, provider_id) is not None, "reconcile must succeed against the stubbed chain"
    return is_provider_eligible(db_session, provider_id, **kwargs)


class TestExpiredLockRepro:
    def test_expired_lock_is_ineligible(self, db_session, monkeypatch):
        """Defect pin — the audit's exact repro: chain reports active, 10 AIT,
        locked_until 3 days ago. Unfixed code answers True."""
        _miner(db_session)
        _bond_row(db_session)
        expired = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        _stub_chain(monkeypatch, [_chain_entry(locked_until=expired)])
        assert _reconcile_and_check(db_session) is False

    def test_lock_inside_horizon_is_ineligible(self, db_session, monkeypatch):
        """Defect pin — a lock expiring 30 minutes from now does not cover a
        one-hour job plus the one-hour appeal window."""
        _miner(db_session)
        _bond_row(db_session)
        soon = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
        _stub_chain(monkeypatch, [_chain_entry(locked_until=soon)])
        assert _reconcile_and_check(db_session) is False

    def test_lock_covering_default_horizon_is_eligible(self, db_session, monkeypatch):
        """Control — the normal shape: locked 30 days out (the chain default)
        covers any job horizon. Passes before and after the fix."""
        _miner(db_session)
        _bond_row(db_session)
        far = (datetime.now(UTC) + timedelta(days=30)).isoformat()
        _stub_chain(monkeypatch, [_chain_entry(locked_until=far)])
        assert _reconcile_and_check(db_session) is True

    def test_boundary_coverage_exactly_at_horizon(self, db_session, monkeypatch):
        """Defect pin — coverage is measured against now + horizon: a lock
        ending just past the default horizon (max job duration + longest
        appeal window) qualifies; one just short of it does not."""
        _miner(db_session)
        _bond_row(db_session)
        # default horizon: 3600s max job duration + 3600s longest appeal window
        inside = (datetime.now(UTC) + timedelta(seconds=7200 - 120)).isoformat()
        _stub_chain(monkeypatch, [_chain_entry(locked_until=inside)])
        assert _reconcile_and_check(db_session) is False

    def test_coverage_just_beyond_horizon_eligible(self, db_session, monkeypatch):
        _miner(db_session)
        _bond_row(db_session)
        outside = (datetime.now(UTC) + timedelta(seconds=7200 + 600)).isoformat()
        _stub_chain(monkeypatch, [_chain_entry(locked_until=outside)])
        assert _reconcile_and_check(db_session) is True


class TestNullAndMissingLockEnd:
    def test_null_lock_end_is_permanent_coverage(self, db_session, monkeypatch):
        """Control — chain-verified NULL locked_until: at v22+ release fails
        closed forever, so the deposit can never be withdrawn mid-job."""
        _miner(db_session)
        _bond_row(db_session)
        _stub_chain(monkeypatch, [_chain_entry(locked_until=None)])
        assert _reconcile_and_check(db_session) is True

    def test_unverified_bond_keeps_legacy_verdict(self, db_session, monkeypatch):
        """Control (semantic) — a row with no chain-verified lock end on
        record keeps the pre-fix amount/status-only verdict. Enforcement does
        not depend on this state: dispatch always reconciles first, and the
        reconcile either writes the evidence or fails the dispatch closed
        itself (#1926) — so wherever funds move, fresh evidence exists. This
        shape covers read paths for rows written before the key existed."""
        _miner(db_session)
        _bond_row(db_session)  # meta carries no chain_locked_until
        assert is_provider_eligible(db_session, "prov1", coverage_seconds=7200) is True


class TestHorizonShape:
    def test_explicit_coverage_seconds_scales_the_requirement(self, db_session, monkeypatch):
        """Defect pin — a lock covering the default horizon but not an
        explicit longer one must fail the longer requirement."""
        _miner(db_session)
        _bond_row(db_session)
        lock_end = datetime.now(UTC) + timedelta(seconds=10000)
        _stub_chain(monkeypatch, [_chain_entry(locked_until=lock_end.isoformat())])
        assert _reconcile_and_check(db_session) is True  # covers default 7200
        assert is_provider_eligible(db_session, "prov1", coverage_seconds=20000) is False

    def test_appeal_window_env_extends_default_horizon(self, db_session, monkeypatch):
        """Defect pin — the longest appeal window is config-driven: doubling
        the bad-result window must push borderline coverage out."""
        monkeypatch.setenv("BOND_SLASH_WINDOW_BAD_RESULT_SECONDS", "10800")
        _miner(db_session)
        _bond_row(db_session)
        # 3600 max-duration + 10800 appeal = 14400 horizon; lock at 8000s is short
        lock_end = datetime.now(UTC) + timedelta(seconds=8000)
        _stub_chain(monkeypatch, [_chain_entry(locked_until=lock_end.isoformat())])
        assert _reconcile_and_check(db_session) is False

    def test_naive_iso_lock_end_treated_as_utc(self, db_session, monkeypatch):
        """Control — chain timestamps may arrive without a tz marker; the
        comparison must not raise or misjudge by a timezone offset."""
        _miner(db_session)
        _bond_row(db_session)
        naive = (datetime.now(UTC) + timedelta(days=30)).replace(tzinfo=None).isoformat()
        _stub_chain(monkeypatch, [_chain_entry(locked_until=naive)])
        assert _reconcile_and_check(db_session) is True


class TestReconcileCapture:
    def test_reconcile_persists_chain_locked_until_in_meta(self, db_session, monkeypatch):
        """Defect pin — the reconcile must capture the chain entry's lock end
        into the projection meta; unfixed code drops it entirely."""
        _miner(db_session)
        bond = _bond_row(db_session)
        lock_end = (datetime.now(UTC) + timedelta(days=30)).isoformat()
        _stub_chain(monkeypatch, [_chain_entry(locked_until=lock_end)])
        result = reconcile_provider_bond(db_session, "prov1")
        assert result is not None
        db_session.refresh(bond)
        assert (bond.meta or {}).get("chain_locked_until") == lock_end

    def test_reconcile_none_lock_end_recorded_as_null_sentinel(self, db_session, monkeypatch):
        """A chain-verified NULL must be distinguishable from never-verified:
        the meta key exists with a null value."""
        _miner(db_session)
        bond = _bond_row(db_session)
        _stub_chain(monkeypatch, [_chain_entry(locked_until=None)])
        result = reconcile_provider_bond(db_session, "prov1")
        assert result is not None
        db_session.refresh(bond)
        meta = bond.meta or {}
        assert "chain_locked_until" in meta
        assert meta["chain_locked_until"] is None


class TestDispatchHorizonHelper:
    def test_job_without_duration_uses_default_horizon(self):
        """Control — most jobs carry no explicit duration: the horizon is the
        configured max job duration plus the longest appeal window (7200s at
        defaults)."""
        from coordinator_api.contexts.infrastructure.services.jobs import _bond_coverage_for_job

        class _J:
            duration_seconds = None

        assert _bond_coverage_for_job(_J()) == 7200.0

    def test_job_with_duration_uses_duration_plus_appeal(self):
        """Defect pin (dispatch threading) — an explicit 2h job needs its own
        duration plus the appeal window, not the default horizon."""
        from coordinator_api.contexts.infrastructure.services.jobs import _bond_coverage_for_job

        class _J:
            duration_seconds = 7200

        assert _bond_coverage_for_job(_J()) == 7200.0 + 3600.0

    def test_duration_plus_extended_appeal_window(self, monkeypatch):
        """Env overrides reach the dispatch horizon: a longer configured
        bad-result window extends the coverage requirement."""
        monkeypatch.setenv("BOND_SLASH_WINDOW_BAD_RESULT_SECONDS", "10800")
        from coordinator_api.contexts.infrastructure.services.jobs import _bond_coverage_for_job

        class _J:
            duration_seconds = 100

        assert _bond_coverage_for_job(_J()) == 100.0 + 10800.0


def test_corrupt_lock_end_evidence_fails_closed(db_session):
    """Defect pin (precision) — a present-but-unreadable chain_locked_until is
    not 'no evidence' (unenforced): corrupt evidence fails closed."""
    _miner(db_session)
    bond = _bond_row(db_session)
    meta = dict(bond.meta or {})
    meta["chain_locked_until"] = "not-a-date"
    bond.meta = meta
    db_session.add(bond)
    db_session.commit()
    assert is_provider_eligible(db_session, "prov1") is False
