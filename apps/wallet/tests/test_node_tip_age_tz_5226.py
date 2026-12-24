"""#5226 AUDIT-WALLET-NODE-AGE-LOCAL-TIME-1 — the node-tip age must read
block time as UTC whatever the host zone.

``_node_tip_block_age_s`` (#5151) feeds the write-off gate: a node whose
newest sealed block is young enough is a competent absence witness. The
node serves block timestamps zoneless and UTC — but the helper reads them
with ``parse_stored``, the ledger-row primitive that interprets naive
stamps as host-local. On a Europe/Vienna host every tip therefore reads
one hour older than it is (two in summer), the age always exceeds the
180s budget, every write-off refuses as "node behind", and a lock that is
genuinely gone can never be written off — the exact trap #5151 built the
gate to avoid, inverted into a permanent refusal.

Done-when: on a Vienna host, a fresh zoneless tip reads young (write-off
probe competence established), while a genuinely old tip still reads
stale — the protection is undiminished.
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta

import pytest

from wallet_app.bridge import sell_escrow_monitor as sellmon


@pytest.fixture
def vienna_tz(monkeypatch):
    """Run the test as if the host were Europe/Vienna — hub's real zone
    (the house pattern from #5195)."""
    old = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "Europe/Vienna")
    time.tzset()
    yield
    if old is None:
        monkeypatch.delenv("TZ", raising=False)
    else:
        monkeypatch.setenv("TZ", old)
    time.tzset()


def _naive_wire(dt: datetime) -> str:
    """The exact wire shape the node sends: UTC wall time, no tzinfo."""
    return dt.replace(tzinfo=None).isoformat()


def _install_tip(monkeypatch, timestamp: str) -> None:
    async def _height():
        return 5000

    async def _block(height):
        return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": timestamp}

    monkeypatch.setattr(sellmon, "_chain_height", _height)
    monkeypatch.setattr(sellmon, "_fetch_block_by_height", _block)


@pytest.mark.asyncio
async def test_p1_fresh_naive_tip_reads_young_on_vienna(vienna_tz, monkeypatch):
    """The audit verbatim: the tip sealed 30 seconds ago, served zoneless
    as the node really sends it. Truth: age ≈ 30s, well inside the 180s
    budget. Pre-fix on Vienna the age reads ≈ 3630s — the node 'always
    counts as behind' and every write-off refuses."""
    _install_tip(monkeypatch, _naive_wire(datetime.now(UTC) - timedelta(seconds=30)))
    age = await sellmon._node_tip_block_age_s()
    assert age is not None, "a parseable tip must yield an age"
    assert age < sellmon._NODE_TIP_MAX_BLOCK_AGE_S, (
        f"a 30-second-old tip is a competent witness — got age {age:.0f}s "
        "(pre-fix reads +3600s on Vienna, so write-offs never fire)"
    )


@pytest.mark.asyncio
async def test_p2_genuinely_stale_tip_still_reads_stale_on_vienna(vienna_tz, monkeypatch):
    """Control: the protection is undiminished — a tip that really is ten
    minutes old must still read as behind, host zone notwithstanding."""
    _install_tip(monkeypatch, _naive_wire(datetime.now(UTC) - timedelta(minutes=10)))
    age = await sellmon._node_tip_block_age_s()
    assert age is not None
    assert age >= sellmon._NODE_TIP_MAX_BLOCK_AGE_S, f"a 10-minute-old tip is behind — got {age:.0f}s"


@pytest.mark.asyncio
async def test_p3_aware_tip_unaffected_control(vienna_tz, monkeypatch):
    """Control: an aware timestamp carries its own truth — young stays
    young on either implementation."""
    aware = (datetime.now(UTC) - timedelta(seconds=20)).isoformat()
    _install_tip(monkeypatch, aware)
    age = await sellmon._node_tip_block_age_s()
    assert age is not None
    assert age < sellmon._NODE_TIP_MAX_BLOCK_AGE_S, f"aware young tip — got {age:.0f}s"


@pytest.mark.asyncio
async def test_p4_unparseable_tip_still_fails_closed(vienna_tz, monkeypatch):
    """Control: the unreadable shape keeps the fail-closed contract — None,
    never a fabricated age."""
    _install_tip(monkeypatch, "not-a-timestamp")
    assert await sellmon._node_tip_block_age_s() is None


@pytest.mark.asyncio
async def test_p5_release_gate_scan_era_reads_block_time_as_utc(vienna_tz, monkeypatch):
    """Same primitive, one door down: the first-release restore scan's era
    input is the burn block's chain-seal time. Pre-fix on Vienna the era
    reads one hour off the truth; the pin drives the gate with the naive
    wire shape and checks the epoch the scan receives."""
    from decimal import Decimal

    from wallet_app.bridge import bridge_release_gate as gate
    from wallet_app.bridge import sell_escrow_settlement as ses

    truth = datetime.now(UTC) - timedelta(hours=3)
    monkeypatch.setattr(
        gate,
        "get_withdrawal_by_ait_tx_hash",
        lambda h: {"created_at": (datetime.now(UTC) - timedelta(hours=4)).isoformat(), "ait_block_height": 5000},
    )

    async def _block(height):
        return {"height": height, "hash": "0x" + "bb" * 32, "timestamp": _naive_wire(truth)}

    monkeypatch.setattr(ses, "_fetch_block_by_height", _block)
    monkeypatch.setattr(gate, "_first_release_exclusion_set", lambda h: frozenset())

    captured: dict = {}

    async def _scan(rpc, **kwargs):
        captured.update(kwargs)
        return {"verdict": "clean"}

    monkeypatch.setattr(gate, "scan_first_release_evidence", _scan)

    async def _eth_rpc(method, params):
        return hex(100)

    import wallet_app.bridge.bridge_withdraw_monitor as wdm

    monkeypatch.setattr(wdm, "_eth_rpc", _eth_rpc)
    monkeypatch.setattr(wdm, "ETH_WALLET_ADDRESS", "0x" + "33" * 20, raising=False)

    await gate._first_release_restore_gate("0x" + "aa" * 32, "0x" + "44" * 20, Decimal("0.5"))
    assert "sale_seal_ts" in captured, "the scan must receive the era input"
    assert captured["sale_seal_ts"] == pytest.approx(truth.timestamp(), abs=2), (
        f"the era must be the burn's true UTC seal time — got {captured['sale_seal_ts']} vs {truth.timestamp()}"
    )
