"""AUDIT-GOV-REFUSED-EXECUTE-SHOWN-EXECUTED-1 (#5252): an execution the
chain refused is reported as executed.

The chain can seal a GOVERNANCE_EXECUTE transaction while declining the
execution at apply time — every decline path in the chain-side handler is
a silent early-return (payload unparseable, the proposal not sealed in a
strictly-earlier block under v13, the already-executed refusal), and a
validly-formed tx seals regardless. Before this row:

- the sealed-proposal endpoint's ``executed`` flag read bare transaction
  EXISTENCE, not apply-truth — so a sealed-but-declined EXECUTE flipped
  it to true, and the cross-chain reconcile (whose design comment says
  "the chain's word, never the pool's") marked the chain executed on the
  strength of it;
- even with a truthful ``executed`` flag, the reconcile treated the
  recorded hash's confirmed-sealed answer as live and kept the record —
  the chain stranded in ``skipped_already_executed`` forever with nothing
  executed.

Post-fix the endpoint recomputes apply-truth from canonical chain data
(the decline conditions are deterministic at the execute's block height),
and the reconcile treats confirmed-sealed + truthfully-not-executed as
what it is: a dead execution, dropped and sent again — the same recovery
shape as #5233's rejected verdict, safe because the chain-side poison fix
in this row makes the resend able to actually apply.

Composition note: this file re-pins #5233's p4 onto the real world. That
pin scripted ``executed=False`` beside a confirmed tx — a shape the
pre-fix chain could never produce (the flag was tx-existence, so a
confirmed EXECUTE always read executed=true). Post-fix the shape is real
and means exactly one thing: declined at apply. Its control intent
(rejected-specific logic must not over-fire) survives here as p3/p6.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

import pytest
from eth_keys import keys
from eth_utils import keccak
from fastapi.testclient import TestClient

from governance_service.main import app

PRIVKEY = "0x" + "22" * 32
ADDR = keys.PrivateKey(bytes.fromhex(PRIVKEY.removeprefix("0x"))).public_key.to_checksum_address()
CHAIN = "ait-side-1"
HASH = "0x" + "ab" * 32


def _sign_body(private_key: str, payload: dict[str, Any]) -> str:
    msg = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    pk = keys.PrivateKey(bytes.fromhex(private_key.removeprefix("0x")))
    return pk.sign_msg_hash(keccak(msg)).to_hex()


def _signed(body: dict[str, Any]) -> dict[str, Any]:
    out = dict(body)
    out["caller_address"] = ADDR
    out["timestamp"] = time.time()
    out["signature"] = _sign_body(PRIVKEY, {k: v for k, v in out.items() if k != "signature"})
    return out


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def _cleanup_own_rows(test_database_path):
    yield
    conn = sqlite3.connect(test_database_path)
    try:
        conn.execute("DELETE FROM proposals WHERE proposer_id = ?", (ADDR,))
        conn.execute("DELETE FROM governance_profiles WHERE user_id = ?", (ADDR,))
        conn.commit()
    finally:
        conn.close()


_PAST_VOTING_END = "2020-01-01T00:00:00+00:00"


def _create_succeeded(client: TestClient, test_database_path) -> str:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    body = _signed(
        {
            "proposer_address": ADDR,
            "title": "refused execute reported executed",
            "description": "pin",
            "category": "general",
            "proposal_type": "general",
            "voting_starts": now.isoformat(),
            "voting_ends": (now + timedelta(days=8)).isoformat(),
        }
    )
    r = client.post("/v1/governance/proposals", json=body)
    assert r.status_code == 200, r.text
    pid = r.json()["proposal_id"]
    conn = sqlite3.connect(test_database_path)
    try:
        conn.execute(
            "UPDATE proposals SET status=?, block_height=?, voting_ends_block=?, voting_ended_height=?, voting_ends=?, proposal_value=? WHERE proposal_id=?",
            ("succeeded", 100, 100, 100, _PAST_VOTING_END, json.dumps({"target_chains": [CHAIN]}), pid),
        )
        conn.commit()
    finally:
        conn.close()
    return pid


def _exec_tx(proposal_id: str, chain_id: str) -> dict[str, Any]:
    return {
        "from": ADDR,
        "to": ADDR,
        "amount": 0,
        "fee": 1,
        "nonce": 0,
        "type": "GOVERNANCE_EXECUTE",
        "chain_id": chain_id,
        "payload": {
            "proposal_id": proposal_id,
            "executor": ADDR,
            "chain_id": chain_id,
            "execution_payload": {"action": "general"},
        },
        "signature": "0x" + "ef" * 65,
    }


# The post-fix truthful answer for a sealed-but-declined EXECUTE: the tx
# confirms (it sealed — the chain never unseals), and the sealed view says
# nothing executed. Pre-fix the endpoint could not produce this pair: its
# executed flag read tx-existence.
CONFIRMED_SEALED_TX = {
    "tx_hash": HASH,
    "status": "confirmed",
    "block_height": 104,
}


class _ChainProbe:
    """Same shape as the #5233 probe. ``executed`` is the sealed view's
    apply-truth answer post-fix; ``tx`` the hash lookup."""

    def __init__(self, *, executed: bool = False, tx: dict | None = None, tx_error: bool = False):
        self.executed = executed
        self.tx = tx
        self.tx_error = tx_error

    def install(self, monkeypatch) -> None:
        from governance_service.clients.blockchain import BlockchainClient

        probe = self

        async def _sealed(client, proposal_id, chain_id=None):
            return {
                "executed": probe.executed,
                "execution_payload": {"action": "general"},
                "execute_tx_hash": HASH if probe.executed else None,
                "execute_block_height": 100 if probe.executed else None,
            }

        async def _tx(client, tx_hash, chain_id=None):
            if probe.tx_error:
                raise ConnectionError("node unreachable")
            return probe.tx

        async def _head(client, chain_id=None):
            return 10**9

        monkeypatch.setattr(BlockchainClient, "get_sealed_governance_proposal", _sealed)
        monkeypatch.setattr(BlockchainClient, "get_transaction", _tx)
        monkeypatch.setattr(BlockchainClient, "get_block_height", _head)


def _patch_submit(monkeypatch, submitted: list[dict]) -> None:
    from governance_service.clients.blockchain import BlockchainClient

    async def _submit_signed(self, signed_tx):
        submitted.append(signed_tx)
        return {"transaction_hash": HASH}

    monkeypatch.setattr(BlockchainClient, "submit_signed_governance_tx", _submit_signed)


def _call(client: TestClient, pid: str) -> dict:
    r = client.post(
        f"/v1/governance/proposals/{pid}/execute-cross-chain",
        json=_signed({"signed_txs": {CHAIN: _exec_tx(pid, CHAIN)}}),
    )
    assert r.status_code == 200, r.text
    return r.json()


def _record(test_database_path, pid: str) -> dict:
    conn = sqlite3.connect(test_database_path)
    try:
        row = conn.execute("SELECT proposal_metadata FROM proposals WHERE proposal_id=?", (pid,)).fetchone()
        meta = json.loads(row[0] or "{}")
        return (meta.get("cross_chain_executions") or {}).get(CHAIN) or {}
    finally:
        conn.close()


def test_p1_declined_at_apply_is_sent_again_and_never_reported_executed(client, monkeypatch, test_database_path):
    """The done-when verbatim: the chain sealed the EXECUTE but declined
    the execution at apply — the next call sends it again, and the chain
    is never reported as executed."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx=CONFIRMED_SEALED_TX).install(monkeypatch)
    first = _call(client, pid)
    assert len(submitted) == 1
    assert first["executed_on"] == [CHAIN]
    second = _call(client, pid)
    assert len(submitted) == 2, (
        f"a sealed-but-declined EXECUTE must be sent again — sent {len(submitted)} total; "
        "the confirmed seal is terminal and nothing executed, so the hash is as dead as a rejected one"
    )
    assert CHAIN not in second["skipped_already_executed"], f"nothing was executed on {CHAIN}: {second}"
    assert _record(test_database_path, pid).get("status") != "executed"


def test_p2_genuinely_executed_is_not_resent_control(client, monkeypatch, test_database_path):
    """Control: when the apply-truth probe says executed, the record keeps
    and nothing resends — the recovery logic must not over-fire."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=True, tx=CONFIRMED_SEALED_TX).install(monkeypatch)
    _call(client, pid)
    second = _call(client, pid)
    assert len(submitted) == 1, f"an executed proposal must not resend — sent {len(submitted)}"
    assert CHAIN in second["skipped_already_executed"], second


def test_p3_live_pending_resubmission_is_not_double_sent(client, monkeypatch, test_database_path):
    """The #2745 composition, preserved: a pooled resubmission reads as
    pending — live, never double-sent, even though nothing has executed."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx={"state": "pending"}).install(monkeypatch)
    _call(client, pid)
    _call(client, pid)
    assert len(submitted) == 1, f"a live resubmission must not be double-sent — sent {len(submitted)}"


def test_p4_unreadable_probe_never_resends(client, monkeypatch, test_database_path):
    """Fail-closed, preserved: the hash probe raising keeps the record —
    unknown is not dead, and a double-send is worse than a delayed recovery."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx_error=True).install(monkeypatch)
    _call(client, pid)
    _call(client, pid)
    assert len(submitted) == 1, f"an unreadable probe must never resend — sent {len(submitted)}"


def test_p5_declined_resend_converges_when_execution_applies(client, monkeypatch, test_database_path):
    """The realistic recovery sequence: declined at apply → resend → the
    resend seals and this time the chain applies it → the sealed view
    flips truthful-executed → no further resend. Recovery terminates."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    probe = _ChainProbe(executed=False, tx=CONFIRMED_SEALED_TX)
    probe.install(monkeypatch)
    _call(client, pid)
    _call(client, pid)
    assert len(submitted) == 2
    probe.executed = True
    third = _call(client, pid)
    assert len(submitted) == 2, f"a converged execution must not resend — sent {len(submitted)}"
    assert CHAIN in third["skipped_already_executed"], third
    assert _record(test_database_path, pid).get("status") == "executed"


def test_p6_statusless_answer_is_not_resent(client, monkeypatch, test_database_path):
    """Fail-direction, preserved: an answer carrying neither a pending
    state nor a seal verdict is not evidence of death — only the exact
    confirmed-seal-plus-truthful-nonexecution pair is."""
    pid = _create_succeeded(client, test_database_path)
    submitted: list[dict] = []
    _patch_submit(monkeypatch, submitted)
    _ChainProbe(executed=False, tx={"tx_hash": HASH}).install(monkeypatch)
    _call(client, pid)
    _call(client, pid)
    assert len(submitted) == 1, f"a statusless answer must not resend — sent {len(submitted)}"


# --- the direct execution path: the terminal stamp verifies apply-truth -------
#
# The cross-chain pins above cover the relay surface; the direct
# ``execute_proposal`` path is the worse half of the audit's verbatim —
# it stamps the proposal itself EXECUTED, terminally. Pre-fix the stamp
# read the tx seal alone.

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import update

from governance_service.domain.governance import Proposal, ProposalStatus
from governance_service.services.governance_service import GovernanceService
from governance_service.storage import get_session

PROPOSER_DIRECT = "0x" + "44" * 20


class _DirectChain:
    """Stub chain in the #4767 harness shape: scripted tx lookups, scripted
    sealed-view answers."""

    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []
        self.txs: dict[str, Any] = {}
        self.submit_result: dict[str, Any] = {"transaction_hash": "0xexec", "block_height": None}
        self.sealed: dict[str, Any] | None = None
        self.sealed_error: Exception | None = None

    async def submit_governance_tx(self, **kwargs: Any) -> dict[str, Any]:
        self.submitted.append(kwargs)
        return self.submit_result

    async def submit_signed_governance_tx(self, signed_tx: dict[str, Any]) -> dict[str, Any]:
        self.submitted.append({"signed_tx": signed_tx})
        return self.submit_result

    async def get_transaction(self, tx_hash, chain_id=None):
        return self.txs.get(tx_hash)

    async def get_block_height(self, chain_id=None):
        return 10**9

    async def get_sealed_governance_proposal(self, proposal_id, chain_id=None):
        if self.sealed_error is not None:
            raise self.sealed_error
        if callable(self.sealed):
            return self.sealed()  # a callable may itself raise — scripting phase-dependent failures
        return self.sealed

    async def get_block(self, height, chain_id=None):
        return {"timestamp": "2026-01-01T00:00:00"}

    async def get_voting_power(self, address, chain_id=None):
        return Decimal("0")

    async def get_circulating_supply(self, chain_id=None):
        return {"circulating_ait": "1000000", "height": 42}


@asynccontextmanager
async def _direct_svc(chain: _DirectChain):
    async with get_session() as session:
        yield GovernanceService(session, blockchain_client=chain)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _cleanup_direct_rows():
    yield
    from aitbc.constants import DATA_DIR

    db = DATA_DIR / "data" / "governance_service.db"
    con = sqlite3.connect(db)
    try:
        con.execute(
            "DELETE FROM proposal_execution_log WHERE proposal_id IN (SELECT proposal_id FROM proposals WHERE proposal_id LIKE 'prop_5252%')"
        )
        con.execute("DELETE FROM proposals WHERE proposal_id LIKE 'prop_5252%'")
        con.execute("DELETE FROM governance_profiles WHERE user_id = ?", (PROPOSER_DIRECT,))
        con.commit()
    finally:
        con.close()


async def _seed_direct_succeeded(svc: GovernanceService, proposal_id: str) -> None:
    created = await svc.create_proposal(
        {
            "proposal_id": proposal_id,
            "proposer_id": PROPOSER_DIRECT,
            "title": "t",
            "description": "d",
            "proposal_type": "general",
        }
    )
    await svc.session.execute(
        update(Proposal)
        .where(Proposal.proposal_id == proposal_id)
        .values(status=ProposalStatus.SUCCEEDED, voting_ends=datetime.now(UTC) - timedelta(hours=1))
    )
    await svc.session.commit()
    await svc.session.refresh(created)


async def _direct_row(proposal_id: str) -> Proposal | None:
    async with get_session() as session:
        from sqlalchemy import select as sa_select

        result = await session.execute(sa_select(Proposal).where(Proposal.proposal_id == proposal_id))
        return result.scalars().first()


@pytest.fixture
def _confirm_wait_enabled(monkeypatch):
    """The seal-confirm wait only runs when the timeout is armed — arm it
    short so the probe paths execute in-test."""
    from governance_service.config import settings as svc_settings

    monkeypatch.setattr(svc_settings, "execute_confirm_timeout_seconds", 2)
    monkeypatch.setattr(svc_settings, "execute_confirm_poll_seconds", 0.1)
    monkeypatch.setattr(svc_settings, "enable_onchain_submission", True)
    monkeypatch.setattr(svc_settings, "proposer_private_key", "0x" + "11" * 32)
    monkeypatch.setattr(svc_settings, "require_execution_timelock", False)


@pytest.mark.asyncio
async def test_p7_direct_sealed_but_declined_never_stamps_executed(_confirm_wait_enabled):
    """The verbatim direct-path half: the EXECUTE seals confirmed, the chain
    declined the execution at apply — pre-fix the terminal EXECUTED stamp
    read the seal alone. Post-fix the truthful non-execution raises like
    the rejected shape: the row reverts to succeeded, retryable, never
    a fabricated execution."""
    chain = _DirectChain()
    chain.txs["0xexec"] = {"tx_hash": "0xexec", "status": "confirmed", "block_height": 555}
    chain.sealed = {"executed": False, "execution_payload": {"action": "general"}}
    async with _direct_svc(chain) as svc:
        await _seed_direct_succeeded(svc, "prop_5252_declined")
        with pytest.raises(ValueError, match="declined the execution at apply"):
            await svc.execute_proposal("prop_5252_declined", executor_address="0xexecutor")
    row = await _direct_row("prop_5252_declined")
    assert row is not None
    assert row.status == "succeeded", "the claim reverts — retryable, never a terminal fabricated EXECUTED"


@pytest.mark.asyncio
async def test_p8_direct_applied_execution_stamps_control(_confirm_wait_enabled):
    """Control: a genuinely applied execution stamps exactly as before —
    the truth probe must not over-fire."""
    chain = _DirectChain()
    chain.txs["0xexec"] = {"tx_hash": "0xexec", "status": "confirmed", "block_height": 555}

    def _sealed_answer() -> dict:
        # Truthfully dynamic: the flag flips when the execution applies — the
        # discriminator is an EXECUTE submission, never the PROPOSE the
        # seeding itself relays.
        applied = any(call.get("tx_type") == "GOVERNANCE_EXECUTE" for call in chain.submitted)
        return {
            "executed": applied,
            "execution_payload": {"action": "general"},
            "execute_tx_hash": "0xexec" if applied else None,
            "execute_block_height": 555 if applied else None,
        }

    chain.sealed = _sealed_answer
    async with _direct_svc(chain) as svc:
        await _seed_direct_succeeded(svc, "prop_5252_ok")
        proposal = await svc.execute_proposal("prop_5252_ok", executor_address="0xexecutor")
    assert proposal is not None
    assert proposal.status == "executed"
    assert proposal.execution_tx_hash == "0xexec"


@pytest.mark.asyncio
async def test_p9_direct_unreadable_truth_probe_never_stamps(_confirm_wait_enabled):
    """Fail-closed for the terminal write: the truth probe raising is
    unknown, never success — the claim reverts through the unconfirmed
    path (a genuinely executed proposal is picked up by the reconcile
    probe on a later read, which is what that path is for)."""
    chain = _DirectChain()
    chain.txs["0xexec"] = {"tx_hash": "0xexec", "status": "confirmed", "block_height": 555}

    def _sealed_answer() -> dict:
        # The realistic transient: the chain answers fine until the EXECUTE
        # is in flight (the consistency verification and the entry reconcile
        # need it) and becomes unreadable after — the post-seal truth probe
        # is the one that fails. The discriminator is the EXECUTE
        # submission, never the PROPOSE the seeding relays.
        if any(call.get("tx_type") == "GOVERNANCE_EXECUTE" for call in chain.submitted):
            raise ConnectionError("node unreachable")
        return {"executed": False, "execution_payload": {"action": "general"}}

    chain.sealed = _sealed_answer
    async with _direct_svc(chain) as svc:
        await _seed_direct_succeeded(svc, "prop_5252_unknown")
        await svc.execute_proposal("prop_5252_unknown", executor_address="0xexecutor")
    row = await _direct_row("prop_5252_unknown")
    assert row is not None
    assert row.status == "succeeded", "unknown is never a terminal stamp"
    assert row.execution_tx_hash == "0xexec", "the in-flight hash stays recorded for the reconcile"


@pytest.mark.asyncio
async def test_p10_direct_declined_then_retry_converges(_confirm_wait_enabled):
    """The recovery sequence end-to-end: declined at apply → ValueError +
    revert → retry re-sends → this time the chain applies → the stamp
    lands. Termination proof for the direct path."""
    chain = _DirectChain()
    chain.txs["0xexec"] = {"tx_hash": "0xexec", "status": "confirmed", "block_height": 555}
    chain.sealed = {"executed": False, "execution_payload": {"action": "general"}}
    async with _direct_svc(chain) as svc:
        await _seed_direct_succeeded(svc, "prop_5252_recovery")
        with pytest.raises(ValueError, match="declined the execution at apply"):
            await svc.execute_proposal("prop_5252_recovery", executor_address="0xexecutor")
        first_attempts = len(chain.submitted)
        chain.sealed = {
            "executed": True,
            "execution_payload": {"action": "general"},
            "execute_tx_hash": "0xexec",
            "execute_block_height": 555,
        }
        proposal = await svc.execute_proposal("prop_5252_recovery", executor_address="0xexecutor")
    assert len(chain.submitted) > first_attempts, "the retry re-sends the EXECUTE"
    assert proposal is not None
    assert proposal.status == "executed"
