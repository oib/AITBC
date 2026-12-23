"""#5133 pins — AUDIT-BN-FORFEIT-FLAG-TRUTHY-1.

At v35+ a withdraw during an emission shortfall requires the owner-signed
``payload.forfeit_fixed_apy`` consent — but the check is truthiness
(``not payload.get(...)``), so ANY non-empty value counts: the string
``"false"`` — which reads as refusal to anyone — consents and burns the
staker's remaining fixed APY. The audit's table (v35, empty emission, 30
AIT owed): unset/false/0 refuse correctly, ``true`` consents correctly, but
``"false"``/``"0"`` are accepted — stake closed, 30 AIT abandoned.

The fix (v43 rung, dormant): consent exists only when the value is exactly
the boolean ``True`` — every other type is treated as absent. Below the
rung the truthy semantics replay byte-identically (the hole is pre-rung
history's truth, however wrong). Rung-gated rather than strict-in-v35
because the strictness changes consensus verdicts: a validator deploying
after activation would fork on replay of any interim truthy-string
withdraw — the dormant rung makes deployment timing irrelevant to safety,
and pinning waits for uniform deployment like every rung before it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from aitbc_chain.base_models import _to_ait_address
from aitbc_chain.models import Account, LiquidityPool, LiquidityStake
from aitbc_chain.state.liquidity import pool_emission_address, pool_main_address, pool_treasury_address
from aitbc_chain.state.liquidity_transition import apply_liquidity_withdraw

CHAIN = "test-chain"
SENDER = "0x742d35Cc6634C0532925a3b844Bc9e7595f0bEb1"
T0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
STAKE_AMOUNT = 36_000_000
YEAR = 31_536_000
# emission empty: the full year accrual (4.32e6) is owed and uncoverable —
# the exact shortfall shape the audit tested.
EMISSION = 0


def _seed(session, *, emission_balance: int = EMISSION, created_at=T0) -> LiquidityStake:
    pool = LiquidityPool(
        pool_id="main",
        chain_id=CHAIN,
        token="AIT",
        total_staked=STAKE_AMOUNT,
        reward_per_share=Decimal("0"),
        status="active",
    )
    sender = Account(chain_id=CHAIN, address=_to_ait_address(SENDER), balance=100_000_000, nonce=0)
    stake = LiquidityStake(
        stake_id="liq_a",
        chain_id=CHAIN,
        pool_id="main",
        address=_to_ait_address(SENDER),
        amount=STAKE_AMOUNT,
        lock_days=30,
        locked_until=created_at,
        reward_per_share_at_stake=Decimal("0"),
        rewards_claimed=0,
        status="active",
        created_at=created_at,
    )
    session.add(sender)
    session.add(pool)
    session.add(stake)
    session.commit()
    for addr, bal in (
        (pool_main_address(), STAKE_AMOUNT),
        (pool_treasury_address(), 0),
        (pool_emission_address(), emission_balance),
    ):
        session.add(Account(chain_id=CHAIN, address=addr, balance=bal, nonce=0))
    session.commit()
    return stake


def _withdraw(session, when, *, version, forfeit=..., tag="bb"):
    tx = {"from": SENDER, "to": SENDER, "fee": 0, "payload": {"pool_id": "main", "stake_id": "liq_a"}}
    if forfeit is not ...:
        tx["payload"]["forfeit_fixed_apy"] = forfeit
    ok, msg = apply_liquidity_withdraw(session, CHAIN, tx, "0x" + tag * 32, None, block_version=version, block_time=when)
    session.flush()
    session.expire_all()
    stake = session.get(LiquidityStake, ("liq_a", CHAIN))
    return ok, msg, stake.status


WHEN = T0 + timedelta(seconds=YEAR)


class TestStrictConsentPostRung:
    """At version >= 43 only the exact boolean True consents."""

    def test_string_false_does_not_consent(self, session):
        """The audit's exact attack row: "false" reads as refusal, and after
        the rung it IS refusal — the withdraw refuses, the stake stays active,
        nothing is forfeited."""
        _seed(session)
        ok, msg, status = _withdraw(session, WHEN, version=43, forfeit="false")
        assert not ok, "a truthy string must no longer consent"
        assert status == "active", "the stake survives — nothing forfeited"
        assert "forfeit" in msg.lower()

    def test_string_zero_does_not_consent(self, session):
        _seed(session)
        ok, _msg, status = _withdraw(session, WHEN, version=43, forfeit="0")
        assert not ok
        assert status == "active"

    def test_numeric_one_does_not_consent(self, session):
        """Numbers are not booleans — type confusion in either direction is
        neutralized, the failure direction is safe (retry with true)."""
        _seed(session)
        ok, _msg, status = _withdraw(session, WHEN, version=43, forfeit=1)
        assert not ok
        assert status == "active"

    def test_string_true_does_not_consent(self, session):
        """Even the string "true" is not the boolean — payload builders must
        send real booleans, and a type-confused client fails safe."""
        _seed(session)
        ok, _msg, status = _withdraw(session, WHEN, version=43, forfeit="true")
        assert not ok
        assert status == "active"


class TestCorrectConsentControls:
    def test_boolean_true_consents(self, session):
        """The deliberate exit survives exactly as designed."""
        _seed(session)
        ok, _msg, status = _withdraw(session, WHEN, version=43, forfeit=True)
        assert ok
        assert status == "withdrawn"

    def test_boolean_false_and_absent_refuse(self, session):
        """The already-correct shapes stay correct."""
        _seed(session)
        ok1, _m1, status1 = _withdraw(session, WHEN, version=43, forfeit=False)
        assert not ok1 and status1 == "active"
        ok2, _m2, status2 = _withdraw(session, WHEN, version=43, tag="cc")
        assert not ok2 and status2 == "active"

    def test_no_shortfall_no_consent_needed(self, session):
        """Control: a fully-covered withdraw never engages the consent gate."""
        _seed(session, emission_balance=100_000_000)
        ok, _msg, status = _withdraw(session, WHEN, version=43, forfeit="false")
        assert ok, "consent only matters when the shortfall exists — a covered withdraw is unconditional"
        assert status == "withdrawn"


class TestPreRungReplay:
    def test_truthy_string_consents_below_the_rung(self, session):
        """Byte-identical replay: below v43 the loose truthiness is the
        historical truth — any sealed truthy-string withdraw must keep
        validating. This pin documents the hole the rung closes."""
        _seed(session)
        ok, _msg, status = _withdraw(session, WHEN, version=42, forfeit="false")
        assert ok, "pre-rung replay must stay byte-identical"
        assert status == "withdrawn"

    def test_boundary_exactness(self, session):
        """The boundary itself: 42 loose, 43 strict."""
        _seed(session)
        ok42, _m, s42 = _withdraw(session, WHEN, version=42, forfeit="0")
        assert ok42 and s42 == "withdrawn"

    def test_boundary_exactness_strict_side(self, session):
        _seed(session)
        ok43, _m, s43 = _withdraw(session, WHEN, version=43, forfeit="0")
        assert not ok43 and s43 == "active"


class TestCascadeResolution:
    """The wiring itself: v43 must participate in the version cascade — the
    ceiling in ``get_block_version_for_height`` is a hand-bumped range bound
    and the exact place a new rung silently never resolves."""

    def test_v43_resolves_when_pinned(self, monkeypatch):
        from aitbc_chain.state.state_transition_txmeta import get_block_version_for_height, settings

        monkeypatch.setattr(settings, "state_transition_v43_height", 100)
        assert get_block_version_for_height(100) == 43
        assert get_block_version_for_height(99) < 43

    def test_v43_dormant_is_invisible(self, monkeypatch):
        """Control: unset, the cascade skips it — byte-identical pre-rung
        resolution, the dormant-default contract."""
        from aitbc_chain.state.state_transition_txmeta import get_block_version_for_height, settings

        monkeypatch.setattr(settings, "state_transition_v43_height", None)
        monkeypatch.setattr(settings, "state_transition_v42_height", None)
        for v in range(35, 43):
            monkeypatch.setattr(settings, f"state_transition_v{v}_height", None)
        assert get_block_version_for_height(10**9) < 43
