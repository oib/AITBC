"""#5292 — four-node integration test: a wrong-result proposal must not stop the chain.

The row's done-when: *a test with four nodes shows it*. Four validators on one
in-process gossip bus — three correct nodes running real ``PBFTConsensus``
engines, each with its own real ``MultiValidatorPoA`` and its own real chain
state, plus the view-0 proposer whose wrong-result block is emitted at the
wire level signed with its real key. The wire shape is identical whether the
emitter is adversarial or an honest laggard (the audit's scenario), and the
test subject is the correct nodes' behavior.

Exactly one piece of production timing is emulated by hand: the round timer.
When the view-0 proposal produces no certificate, correct nodes fire the
VIEW_CHANGE the production round timeout would fire. Everything else — probe
refusals, prepare/commit voting, NEW_VIEW assembly, rotation, the execute
decision — is real engine behavior over real messages.

Pins:
- p1 view 0: not one correct node broadcasts a prepare for the wrong-result
  block, and no commit/execute for it ever happens — the blind-vote path the
  audit indicted is closed end-to-end;
- p2 the height nevertheless completes: after rotation the correct block
  reaches commit quorum at view 1 and every correct node executes it — the
  liveness the rotation was built for, demonstrated with four nodes;
- p3 control: the same harness with the probe bypassed certifies the wrong
  block in view 0 — the audit's chain halt reproduced, proving the pins
  measure the probe and not some incidental harness property.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block
from aitbc_chain.consensus.block_hash import compute_block_hash
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.consensus.pbft import PBFTConsensus
from aitbc_chain.consensus.pbft_view_change import scheduled_proposer
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state import side_root_shadow
from aitbc_chain.state.state_root_utils import compute_state_root_full
from aitbc_chain.state.state_transition import StateTransition
from aitbc_chain.state.state_transition_txmeta import get_block_version_for_height as _ver
from sqlmodel import Session, create_engine, select

CHAIN = "fn5292"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEYS = ["0x" + f"{i:02x}" * 32 for i in (1, 2, 3, 4)]

from aitbc.crypto.crypto import derive_ethereum_address
from aitbc.crypto.consensus_signing import sign_block_hash, sign_consensus_message

ADDRS = sorted(derive_ethereum_address(k) for k in KEYS)
KEY_OF = {derive_ethereum_address(k): k for k in KEYS}
CLIENT_KEY = "0x" + "77" * 32
CLIENT = derive_ethereum_address(CLIENT_KEY)
CLIENT2 = derive_ethereum_address("0x" + "88" * 32)

HEIGHT = 1


class Bus:
    """In-process gossip: publish delivers to every *other* engine's intake
    (production gossip never reliably loops back — ``_send_to_validator``
    counts the local vote at emission for exactly that reason) and records
    all traffic for the spy assertions."""

    def __init__(self) -> None:
        self.engines: dict[str, PBFTConsensus] = {}
        self.traffic: list[dict] = []

    def attach(self, engine: PBFTConsensus, address: str) -> None:
        self.engines[address.lower()] = engine

    async def publish(self, topic: str, payload: dict) -> None:
        self.traffic.append({"topic": topic, "payload": dict(payload)})
        sender = str(payload.get("sender", "")).lower()
        deliveries = [engine.handle_incoming_message(dict(payload)) for addr, engine in self.engines.items() if addr != sender]
        if deliveries:
            results = await asyncio.gather(*deliveries, return_exceptions=True)
            for r in results:
                if isinstance(r, Exception):
                    raise r

    def votes_for(self, kind: str, block_hash: str) -> list[dict]:
        return [
            t
            for t in self.traffic
            if t["payload"].get("message_type") == kind and t["payload"].get("block_hash") == block_hash
        ]


def _make_consensus() -> MultiValidatorPoA:
    """One real MultiValidatorPoA per node — the durable VC/floor/proposal
    state it carries is node-local in production, so sharing one object
    across engines would fuse four nodes into one logical node."""
    mv = MultiValidatorPoA(CHAIN, load_state=False)
    for addr in ADDRS:
        mv.add_validator(addr)
        mv.validators[addr].role = ValidatorRole.VALIDATOR
    return mv


def _chain_db(path):
    engine = create_engine(f"sqlite:///{path}")
    chain_metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Account(chain_id=CHAIN, address=CLIENT, balance=10**9, nonce=0))
        session.add(
            Block(
                chain_id=CHAIN,
                height=0,
                hash="0x" + "00" * 32,
                parent_hash="0x00",
                proposer="genesis",
                timestamp=T0,
                tx_count=0,
            )
        )
        session.flush()
        genesis = session.exec(select(Block).where(Block.chain_id == CHAIN, Block.height == 0)).one()
        genesis.state_root = compute_state_root_full(session, CHAIN)
        session.commit()
    return engine


def _factory_for(db_engine):
    @contextmanager
    def factory():
        with Session(db_engine) as session:
            yield session
            session.commit()

    return factory


def _transfer(tx_hash: str, nonce: int = 0) -> dict:
    tx = {
        "from": CLIENT,
        "to": CLIENT2,
        "amount": 5,
        "value": 5,
        "fee": DEFAULT_TX_FEE_UNITS,
        "nonce": nonce,
        "payload": {},
        "type": "TRANSFER",
        "chain_id": CHAIN,
        "tx_hash": tx_hash,
    }
    tx["signature"] = sign_transaction_data(tx, CLIENT_KEY)
    return tx


def _correct_roots(db_engine, txs, height=HEIGHT):
    st = StateTransition()
    with Session(db_engine) as session:
        for tx in txs:
            data = dict(tx)
            data.setdefault("value", data.get("amount", 0))
            st.apply_transaction_guarded(
                session, CHAIN, data, data["tx_hash"], block_version=_ver(height), block_height=height
            )
        session.flush()
        root = compute_state_root_full(session, CHAIN)
        aux = side_root_shadow.committed_fingerprint(session.connection().connection, _ver(height))["fingerprint"]
        session.rollback()
    return root, aux


def _body(txs, height, state_root, aux, proposer: str) -> dict:
    b = {
        "chain_id": CHAIN,
        "height": height,
        "parent_hash": "0x" + "00" * 32,
        "proposer": proposer,
        "timestamp": T0.isoformat(),
        "tx_count": len(txs),
        "state_root": state_root,
        "aux_state_root": aux,
        "block_metadata": json.dumps({"state_transition_version": _ver(height)}),
        "transactions": txs,
    }
    b["hash"] = compute_block_hash(
        CHAIN,
        height,
        b["parent_hash"],
        str(b["timestamp"]),
        [t["tx_hash"] for t in txs],
        b["proposer"],
        b.get("state_root") or "",
        b.get("bridge_state_root") or "",
        b.get("aux_state_root") or "",
    )
    b["signature"] = sign_block_hash(b, KEY_OF[proposer])
    return b


class Fleet:
    def __init__(self, tmp_path, monkeypatch, probe_bypassed: bool = False):
        monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
        import aitbc_chain.state.state_transition_txmeta as txmeta
        from aitbc_chain.config import settings

        for version in txmeta.state_transition_rung_versions():
            if version >= 8:
                monkeypatch.setattr(txmeta.settings, f"state_transition_v{version}_height", 1)
        monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True, raising=False)
        monkeypatch.setattr(settings, "pbft_consensus_enabled", True, raising=False)
        monkeypatch.setattr(settings, "pbft_view_change_height", 1, raising=False)
        if not probe_bypassed:
            monkeypatch.setattr(settings, "attestation_post_state_height", 1, raising=False)
        else:
            # control: the gate never arms — the pre-#5292 world the audit ran on
            monkeypatch.setattr(settings, "attestation_post_state_height", None, raising=False)

        self.bus = Bus()
        self.adv = scheduled_proposer(list(ADDRS), HEIGHT, 0)
        self.proposer_v1 = scheduled_proposer(list(ADDRS), HEIGHT, 1)
        assert self.adv != self.proposer_v1, "round-robin must rotate the slot"

        self.engines: dict[str, PBFTConsensus] = {}
        self.executed: dict[str, list[str]] = {}
        self.dbs = {}
        for addr in ADDRS:
            db = _chain_db(tmp_path / f"chain-{addr[2:10]}.db")
            self.dbs[addr] = db
            mv = _make_consensus()
            eng = PBFTConsensus(
                mv,
                private_key=KEY_OF[addr],
                chain_id=CHAIN,
                local_validator=addr,
                chain_state_session_factory=_factory_for(db),
            )
            eng.set_gossip_backend(self.bus)
            self.executed[addr] = []

            async def _cb(block_hash, commits, _addr=addr):
                self.executed[_addr].append(block_hash)

            eng.set_on_execute(_cb)
            self.bus.attach(eng, addr)
            self.engines[addr] = eng

    def correct_bodies(self):
        txs = [_transfer("0x" + "aa" * 32)]
        root, aux = _correct_roots(self.dbs[self.proposer_v1], txs)
        good = _body(txs, HEIGHT, root, aux, self.proposer_v1)
        bad = dict(good)
        # the wrong-result block: same transactions, same author shape — but
        # the state root is not what the real importer produces. Recompute the
        # hash so the body is internally consistent: only the RESULT is wrong,
        # exactly the audit's laggard shape.
        bad["state_root"] = "0x" + "de" * 32
        bad["proposer"] = self.adv
        bad["hash"] = compute_block_hash(
            CHAIN,
            HEIGHT,
            bad["parent_hash"],
            str(bad["timestamp"]),
            [t["tx_hash"] for t in txs],
            bad["proposer"],
            bad.get("state_root") or "",
            bad.get("bridge_state_root") or "",
            bad.get("aux_state_root") or "",
        )
        bad["signature"] = sign_block_hash(bad, KEY_OF[self.adv])
        return txs, good, bad


def _wire_pre_prepare(sender: str, body: dict, sequence: int, view: int) -> dict:
    """The adversary's extended pre-prepare at the wire level, signed with its
    real key — byte-indistinguishable from a lagging honest node's emission."""
    import hashlib
    import time as _time

    digest = hashlib.sha256(f"{body['hash']}:{sequence}:{view}".encode()).hexdigest()
    msg = {
        "message_type": "pre_prepare",
        "sender": sender,
        "view_number": view,
        "sequence_number": sequence,
        "digest": digest,
        "timestamp": _time.time(),
        "block_hash": body["hash"],
        "block": body,
    }
    from aitbc_chain.consensus.pbft_vote_signature import pbft_vote_preimage

    msg["signature"] = sign_consensus_message(
        pbft_vote_preimage(
            {
                "message_type": "pre_prepare",
                "sender": sender,
                "view_number": view,
                "sequence_number": sequence,
                "digest": digest,
            },
            CHAIN,
        ),
        KEY_OF[sender],
    )
    return msg


async def _drive(fleet: Fleet, bad_first: bool = True):
    """The four-node choreography: bad proposal at view 0, timeout-driven
    rotation, correct proposal at view 1 — everything between is real engine."""
    txs, good, bad = fleet.correct_bodies()

    # -- view 0: the wrong-result proposal reaches every correct node
    wire = _wire_pre_prepare(fleet.adv, bad, HEIGHT, 0)
    for addr, eng in fleet.engines.items():
        if addr != fleet.adv:
            await eng.handle_incoming_message(dict(wire))
    await asyncio.sleep(0.2)
    return txs, good, bad


@pytest.mark.asyncio
async def test_p1_wrong_result_gets_no_prepare_and_p2_height_completes(tmp_path, monkeypatch):
    fleet = Fleet(tmp_path, monkeypatch)
    txs, good, bad = await _drive(fleet)

    # p1 — not one correct node prepared the wrong-result block
    assert fleet.bus.votes_for("prepare", bad["hash"]) == []
    assert fleet.bus.votes_for("commit", bad["hash"]) == []
    for addr in fleet.executed:
        assert bad["hash"] not in fleet.executed[addr]

    # -- rotation: the round timer fires on correct nodes (the one piece of
    # production timing the harness emulates), then the view-1 proposer runs
    # the real proposal pipeline with the correct body
    for addr, eng in fleet.engines.items():
        if addr != fleet.adv:
            await eng._send_view_change(HEIGHT, 1)
    await asyncio.sleep(0.2)

    prop = fleet.engines[fleet.proposer_v1]
    result = await asyncio.wait_for(
        prop.propose_and_wait(
            fleet.proposer_v1,
            good["hash"],
            timeout=8.0,
            sequence=HEIGHT,
            view=1,
            block_payload=good,
        ),
        timeout=12.0,
    )
    assert result is True, "the correct block must complete the height after rotation"

    # p2 — every correct node executed the correct block; the adversary's
    # wrong-result block never executed anywhere
    for addr in fleet.engines:
        if addr != fleet.adv:
            assert good["hash"] in fleet.executed[addr], f"{addr[:10]} did not execute the correct block"
        assert bad["hash"] not in fleet.executed[addr]


@pytest.mark.asyncio
async def test_p3_mutation_probe_bypassed_wrong_block_certifies(tmp_path, monkeypatch):
    """The mutation the row demands: probe bypassed → wrong-root votes must
    flow. The gate stays ARMED — every other armed-era check (schedule,
    binding, body signatures, NEW_VIEW permits) is live — and only the
    post-state probe is neutered. The wrong-result block must then collect
    the prepare quorum and certify in view 0: the audit's chain halt,
    reproduced in the same harness, proving p1/p2 measure the probe itself
    and no incidental armed-era gate."""
    fleet = Fleet(tmp_path, monkeypatch)

    async def _neutered(self, sequence, payload):
        return None

    monkeypatch.setattr(PBFTConsensus, "_vc_post_state_refusal", _neutered)
    txs, good, bad = await _drive(fleet)
    await asyncio.sleep(1.5)

    prepares = fleet.bus.votes_for("prepare", bad["hash"])
    commits = fleet.bus.votes_for("commit", bad["hash"])
    senders = {p["payload"]["sender"].lower() for p in prepares}
    correct_senders = {a.lower() for a in ADDRS if a != fleet.adv}
    assert correct_senders <= senders, (
        f"mutation failure: with the probe bypassed every correct node must prepare the wrong block, "
        f"got senders {sorted(s[:10] for s in senders)}"
    )
    assert len(commits) >= 3, (
        f"mutation failure: the wrong block must reach commit quorum with the probe bypassed, got {len(commits)}"
    )
    executed_bad = sum(1 for a in ADDRS if a != fleet.adv and bad["hash"] in fleet.executed.get(a, []))
    assert executed_bad >= 2, (
        f"mutation failure: correct nodes must execute the certified wrong block — the audit's halt shape — got {executed_bad}"
    )


@pytest.mark.asyncio
async def test_p4_control_gate_dormant_votes_flow(tmp_path, monkeypatch):
    """Secondary control: with the gate never armed (the pre-#5292 fleet shape)
    the same wrong-result proposal collects prepares — the world the audit
    ran on."""
    fleet = Fleet(tmp_path, monkeypatch, probe_bypassed=True)
    txs, good, bad = await _drive(fleet)
    await asyncio.sleep(1.5)

    prepares = fleet.bus.votes_for("prepare", bad["hash"])
    assert len(prepares) >= 2, f"control failure: without the probe the wrong block must collect prepares, got {len(prepares)}"
