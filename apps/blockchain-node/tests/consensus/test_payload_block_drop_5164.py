"""AUDIT-BC-PAYLOAD-BLOCK-DROP-1 (#5164) pins.

One transaction whose payload field raises inside apply (oversized int,
lone surrogate) must not kill the whole block: the builder rejects that
transaction with a terminal status and keeps building — every other
drained transaction seals. Pre-fix the per-tx exception rolled back the
session and returned ``ok=False``: nothing sealed, the sender paid
nothing, and the poison could be re-broadcast forever.

Matrix replicated from the audit (identical at rule 33 and rule 39):
  AGENT_SESSION_GRANT expires_at_height = 2^63     -> OverflowError
  AGENT_SESSION_GRANT agent_id lone surrogate      -> UnicodeEncodeError
  GPU_REGISTER memory_gb = 2^63                    -> OverflowError
  GPU_REGISTER model lone surrogate                -> UnicodeEncodeError
  controls: normal grant, 2^63-1 expiry, normal gpu register -> applied
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aitbc.crypto.crypto import derive_ethereum_address  # noqa: E402
from aitbc_chain.base_models import Account, _to_ait_address  # noqa: E402
from aitbc_chain.consensus.poa import PoAProposer  # noqa: E402
from aitbc_chain.metadata import chain_metadata  # noqa: E402
from aitbc_chain.rpc.utils import sign_transaction_data  # noqa: E402
from sqlmodel import Session, create_engine  # noqa: E402

CHAIN = "blockdrop-fixture"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEY_SENDER = "0x" + "11" * 32
KEY_GRANTER = "0x" + "22" * 32
SENDER = derive_ethereum_address(KEY_SENDER)
RECIPIENT = derive_ethereum_address("0x" + "33" * 32)
GRANTER = derive_ethereum_address(KEY_GRANTER)
AGENT = derive_ethereum_address("0x" + "44" * 32)

INT64_PLUS = 2**63
INT64_MAX = 2**63 - 1
LONE_SURROGATE = "bad\ud800text"


def _engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chain.db'}")
    chain_metadata.create_all(engine)
    return engine


def _proposer() -> PoAProposer:
    proposer = PoAProposer.__new__(PoAProposer)
    proposer._config = SimpleNamespace(chain_id=CHAIN)
    proposer._logger = MagicMock()
    return proposer


def _sign(tx_hash: str, key: str, **content) -> SimpleNamespace:
    """Build a properly signed tx — v33+ verifies the signature in apply."""
    body: dict[str, Any] = {
        "amount": 5,
        "fee": 1,
        "nonce": 0,
        "type": "TRANSFER",
        "payload": {},
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    body.update(content)
    body["signature"] = sign_transaction_data(dict(body), key)
    return SimpleNamespace(tx_hash=tx_hash, content=body, received_at=0.0, fee=1, size_bytes=1)


def _transfer(tx_hash: str, nonce: int = 0) -> SimpleNamespace:
    return _sign(tx_hash, KEY_SENDER, **{"from": SENDER, "to": RECIPIENT, "nonce": nonce})


def _grant(tx_hash: str, nonce: int, **payload_overrides: Any) -> SimpleNamespace:
    payload: dict[str, Any] = {
        "session_id": "sess-" + tx_hash[2:10],
        "agent_address": AGENT,
        "daily_cap": 1000,
        "ops": ["wallet.execute"],
        "agent_id": "agent-1",
    }
    payload.update(payload_overrides)
    return _sign(
        tx_hash,
        KEY_GRANTER,
        **{
            "from": GRANTER,
            "to": RECIPIENT,
            "nonce": nonce,
            "type": "AGENT_SESSION_GRANT",
            "payload": payload,
            "amount": 0,
        },
    )


def _gpu_register(tx_hash: str, nonce: int, **payload_overrides: Any) -> SimpleNamespace:
    payload: dict[str, Any] = {
        "gpu_id": "gpu-" + tx_hash[2:10],
        "model": "A100",
        "memory_gb": 80,
        "cuda_version": "12.1",
        "region": "eu",
        "capabilities": [],
        "price_per_hour": "1.0",
        "miner_id": GRANTER,
    }
    payload.update(payload_overrides)
    return _sign(
        tx_hash,
        KEY_GRANTER,
        **{
            "from": GRANTER,
            "to": RECIPIENT,
            "nonce": nonce,
            "type": "GPU_REGISTER",
            "payload": payload,
            "amount": 0,
        },
    )


def _fund(engine) -> None:
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(SENDER), balance=10**9, nonce=0))
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(RECIPIENT), balance=0, nonce=0))
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(GRANTER), balance=10**9, nonce=0))
        session.commit()


def _drive(proposer, session, txs, accounts, next_height=1):
    rejected: list[tuple[Any, str]] = []
    processed, changed, ok = proposer._process_txs_sequential(
        session,
        txs,
        accounts,
        {},
        next_height=next_height,
        timestamp=T0,
        rejected=rejected,
    )
    return processed, changed, ok, rejected


def _accounts(session):
    out = {}
    for addr in (SENDER, RECIPIENT, GRANTER):
        canon = _to_ait_address(addr)
        acc = session.get(Account, (CHAIN, canon))
        if acc is not None:
            out[canon] = acc
    return out


@pytest.fixture(params=[33, 39])
def rule_version(request, monkeypatch):
    """The audit ran identical at rule 33 (live) and rule 39 (from 69000).
    Test blocks build at height 1, so setting the target rung's threshold
    to 1 selects it — higher rungs are unset in test settings and lower
    rungs lose to the highest match either way."""
    import aitbc_chain.state.state_transition_txmeta as txmeta

    monkeypatch.setattr(txmeta.settings, f"state_transition_v{request.param}_height", 1)
    return request.param


@pytest.mark.parametrize(
    "poison_kind",
    ["grant_overflow", "grant_surrogate", "gpu_overflow", "gpu_surrogate"],
)
def test_poison_tx_does_not_drop_the_block(tmp_path, rule_version, poison_kind):
    """The audit's central pin: one normal transfer plus one poison tx.
    Pre-fix neither seals (ok=False); post-fix the transfer seals and the
    poison is rejected with a terminal reason."""
    engine = _engine(tmp_path)
    _fund(engine)
    poison_builders = {
        "grant_overflow": lambda: _grant("0x" + "01" * 32, 0, expires_at_height=INT64_PLUS),
        "grant_surrogate": lambda: _grant("0x" + "02" * 32, 0, agent_id=LONE_SURROGATE),
        "gpu_overflow": lambda: _gpu_register("0x" + "03" * 32, 0, memory_gb=INT64_PLUS),
        "gpu_surrogate": lambda: _gpu_register("0x" + "04" * 32, 0, model=LONE_SURROGATE),
    }
    transfer = _transfer("0x" + "99" * 32, nonce=0)
    poison = poison_builders[poison_kind]()
    proposer = _proposer()
    with Session(engine) as session:
        processed, _changed, ok, rejected = _drive(proposer, session, [transfer, poison], _accounts(session))
        assert ok is True, "the block must build despite the poison tx"
        assert [t.tx_hash for t in processed] == [transfer.tx_hash], "the normal transfer must still seal"
        assert len(rejected) == 1 and rejected[0][0] is poison
        assert "processing exception" in rejected[0][1]
    engine.dispose()


def test_poisoned_sender_pays_nothing_but_chain_survives(tmp_path, rule_version):
    """State cleanliness: after the poison is contained, the granter's
    balance and nonce are unchanged (the failed apply left zero residue),
    while the transfer's sender paid exactly amount+fee."""
    engine = _engine(tmp_path)
    _fund(engine)
    transfer = _transfer("0x" + "99" * 32, nonce=0)
    poison = _grant("0x" + "01" * 32, 0, expires_at_height=INT64_PLUS)
    proposer = _proposer()
    with Session(engine) as session:
        accounts = _accounts(session)
        processed, _changed, ok, rejected = _drive(proposer, session, [transfer, poison], accounts)
        assert ok is True
        session.commit()
    # Read committed truth in a fresh session: at v24+ the apply path writes
    # balances in raw SQL, so objects preloaded into the first session's
    # identity map read stale — the chain's persisted state is what matters.
    with Session(engine) as fresh:
        granter = fresh.get(Account, (CHAIN, _to_ait_address(GRANTER)))
        sender = fresh.get(Account, (CHAIN, _to_ait_address(SENDER)))
        recipient = fresh.get(Account, (CHAIN, _to_ait_address(RECIPIENT)))
        assert granter.balance == 10**9, "failed apply must leave zero mutation"
        assert granter.nonce == 0, "failed apply must not consume the nonce"
        assert sender.balance == 10**9 - 6, "the good transfer must apply fully"
        assert recipient.balance == 5
    engine.dispose()


def test_tx_after_poison_seals_with_correct_state(tmp_path, rule_version):
    """Order pin: transfer, then poison, then another valid grant — the
    trailing tx must seal on state uncontaminated by the poison."""
    engine = _engine(tmp_path)
    _fund(engine)
    transfer = _transfer("0x" + "99" * 32, nonce=0)
    poison = _gpu_register("0x" + "03" * 32, 0, memory_gb=INT64_PLUS)
    trailing = _grant("0x" + "07" * 32, 0)
    proposer = _proposer()
    with Session(engine) as session:
        processed, _changed, ok, rejected = _drive(proposer, session, [transfer, poison, trailing], _accounts(session))
        assert ok is True
        sealed = {t.tx_hash for t in processed}
        assert transfer.tx_hash in sealed
        assert trailing.tx_hash in sealed, "the tx after the poison must seal"
        assert len(rejected) == 1 and rejected[0][0] is poison
    engine.dispose()


def test_normal_grant_applies_control(tmp_path, rule_version):
    """Audit control: a normal grant must apply."""
    engine = _engine(tmp_path)
    _fund(engine)
    grant = _grant("0x" + "07" * 32, 0)
    proposer = _proposer()
    with Session(engine) as session:
        processed, _changed, ok, rejected = _drive(proposer, session, [grant], _accounts(session))
        assert ok is True
        assert [t.tx_hash for t in processed] == [grant.tx_hash]
        assert rejected == []
    engine.dispose()


def test_max_int64_expiry_applies_control(tmp_path, rule_version):
    """Audit control: expires_at_height = 2^63-1 fits int64 and must apply."""
    engine = _engine(tmp_path)
    _fund(engine)
    grant = _grant("0x" + "08" * 32, 0, expires_at_height=INT64_MAX)
    proposer = _proposer()
    with Session(engine) as session:
        processed, _changed, ok, rejected = _drive(proposer, session, [grant], _accounts(session))
        assert ok is True
        assert [t.tx_hash for t in processed] == [grant.tx_hash]
        assert rejected == []
    engine.dispose()


def test_normal_gpu_register_applies_control(tmp_path, rule_version):
    """Audit control: a normal GPU registration must apply."""
    engine = _engine(tmp_path)
    _fund(engine)
    gpu = _gpu_register("0x" + "09" * 32, 0)
    proposer = _proposer()
    with Session(engine) as session:
        processed, _changed, ok, rejected = _drive(proposer, session, [gpu], _accounts(session))
        assert ok is True
        assert [t.tx_hash for t in processed] == [gpu.tx_hash]
        assert rejected == []
    engine.dispose()


def test_validation_refusals_still_reject_without_exception(tmp_path, rule_version):
    """Composition guard: the ordinary refusal path (insufficient balance)
    is untouched — rejected with its own reason, no exception machinery."""
    engine = _engine(tmp_path)
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=_to_ait_address(SENDER), balance=2, nonce=0))
        session.commit()
    poor_tx = _transfer("0x" + "99" * 32, nonce=0)
    proposer = _proposer()
    with Session(engine) as session:
        processed, _changed, ok, rejected = _drive(proposer, session, [poor_tx], _accounts(session))
        assert ok is True
        assert processed == []
        assert len(rejected) == 1
        assert "insufficient balance" in rejected[0][1]
    engine.dispose()


def test_outside_guard_exception_is_contained_by_the_pipeline_savepoint(tmp_path, rule_version, monkeypatch):
    """Whitebox mechanism pin: apply_transaction_guarded contains everything
    inside itself — but pipeline regions outside the guard (pre-registered
    stamping, gates, validation materialization) mutate too, and an exception
    there is beyond the guard's reach. The pipeline-level savepoint is the
    only containment for that region. Simulate it honestly: a helper mutated
    to write state and then raise before the guarded apply is ever entered.
    Without the pipeline savepoint the mutation leaks into the block."""
    engine = _engine(tmp_path)
    _fund(engine)
    proposer = _proposer()

    original = PoAProposer._seq_sender_state

    def mutating_then_raising(self, ctx, tx, sender):
        # mutation in the pipeline region outside the guarded apply —
        # stands in for the stamping/gate writes that happen there
        victim = ctx.session.get(Account, (CHAIN, _to_ait_address(GRANTER)))
        victim.balance = 42
        ctx.session.flush()
        raise RuntimeError("pipeline-region fault")

    monkeypatch.setattr(PoAProposer, "_seq_sender_state", mutating_then_raising)
    poison = _grant("0x" + "01" * 32, 0)  # normal grant — the fault is injected, not payload-driven
    with Session(engine) as session:
        accounts = _accounts(session)
        processed, _changed, ok, rejected = _drive(proposer, session, [poison], accounts)
        assert ok is True
        assert len(rejected) == 1 and "pipeline-region fault" in rejected[0][1]
        session.commit()
    with Session(engine) as fresh:
        granter = fresh.get(Account, (CHAIN, _to_ait_address(GRANTER)))
        assert granter.balance == 10**9, (
            "a mutation outside the guarded apply must not survive the tx's failure — "
            "the pipeline savepoint is the only containment there"
        )
    monkeypatch.setattr(PoAProposer, "_seq_sender_state", original)
    engine.dispose()
