"""#5327 — real-engines regression: chain removal + switch-off + lost second votes,
and the height still gets its block (#5322 done-when 4).

The auditor's wedge measurement (#5322 comments 160472/160474): strict era on,
a validator removed on the chain, `CONSENSUS_CHAIN_SLASHING_ENABLED` off — if a
round breaks between the first and the second vote, 7 of 12 runs stuck after 9
rounds. The mechanism, end to end: the removed validator's prepare is ACCEPTED
at intake (pre-#5322 intake weighed node-local rows, which never shrink), the
commit-lock bundle freezes it in (`_lock_proof_msgs` packages the prepares
inside the quorum window at commit emission — and the removed validator was
a fast live voter, well inside that window), the round breaks, and the next
round's `verify_vc_lock_proof` refuses
the proof outright — one non-canonical voter poisons the whole certificate —
so NEW_VIEW never assembles and the height never gets a block.

Post-fix the intake refuses the removed validator's vote at the boundary, so
no lock proof can ever carry it: the scenario cannot arise. The parent row
proved that at mechanism level; this row proves it at network level — four
real PBFTConsensus engines on one in-process gossip bus, each with its own
real MultiValidatorPoA and its own real chain state, the #5292 harness
precedent. Exactly one piece of production timing is emulated by hand: the
round timer. The commit loss of the breaking round is emulated at the bus —
the one piece of network behavior the harness controls.

Scenario, verbatim from the row's done-when 1: removal on the chain, switch
off, the second votes of a round get lost, and the height still gets its block.

Pins:
- p1  the boundary holds at network level: not one correct node's prepare
      bucket carries the removed validator's vote, and no VIEW_CHANGE lock
      proof on the wire carries it either — the pollution path is closed
      end-to-end, not just at the function boundary;
- p2  liveness: after the round breaks (commits of view 0 lost at the bus)
      and the removed validator is switched off, rotation completes the
      height — every correct node executes the block;
- p3  mutation: with the strict-era intake derivation reverted to the
      pre-#5322 rows-based gate (everything else fixed), the same scenario
      wedges — the removed validator's vote pollutes the lock proofs, the
      next round refuses them, and no correct node executes within the round
      budget. Proves p1/p2 measure the intake fix itself.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block, ValidatorDeactivation
from aitbc_chain.config import settings
from aitbc_chain.consensus.block_hash import compute_block_hash
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.consensus.pbft import PBFTConsensus
from aitbc_chain.consensus.pbft_view_change import scheduled_proposer
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state import side_root_shadow
from aitbc_chain.state.state_root_utils import compute_state_root_full
from aitbc_chain.state.state_transition import StateTransition
from sqlmodel import Session, create_engine, select

CHAIN = "sr5327"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEYS = ["0x" + f"{i:02x}" * 32 for i in (1, 2, 3, 4)]

from aitbc.crypto.consensus_signing import sign_block_hash, sign_consensus_message
from aitbc.crypto.crypto import derive_ethereum_address

ADDRS = sorted(derive_ethereum_address(k) for k in KEYS)
KEY_OF = {derive_ethereum_address(k): k for k in KEYS}
CLIENT_KEY = "0x" + "77" * 32
CLIENT = derive_ethereum_address(CLIENT_KEY)
CLIENT2 = derive_ethereum_address("0x" + "88" * 32)

# The removed validator: highest sort-order address keeps the scenario
# deterministic across runs.
GHOST = ADDRS[-1]
CANONICAL = ADDRS[:-1]

HEIGHT = 1


class Bus:
    """In-process gossip, as in #5292, extended with a drop predicate — the
    one piece of network behavior (commit loss) the scenario controls."""

    def __init__(self) -> None:
        self.engines: dict[str, PBFTConsensus] = {}
        self.traffic: list[dict] = []
        self.drop_pred = None  # callable(payload) -> bool

    def attach(self, engine: PBFTConsensus, address: str) -> None:
        self.engines[address.lower()] = engine

    def detach(self, address: str) -> None:
        self.engines.pop(address.lower(), None)

    async def publish(self, topic: str, payload: dict) -> None:
        self.traffic.append({"topic": topic, "payload": dict(payload)})
        if self.drop_pred is not None and self.drop_pred(payload):
            return  # the lost second votes: recorded on the wire, never delivered
        sender = str(payload.get("sender", "")).lower()
        deliveries = [engine.handle_incoming_message(dict(payload)) for addr, engine in self.engines.items() if addr != sender]
        if deliveries:
            results = await asyncio.gather(*deliveries, return_exceptions=True)
            for r in results:
                if isinstance(r, Exception):
                    raise r

    def view_changes(self, sequence: int) -> list[dict]:
        return [
            t
            for t in self.traffic
            if t["payload"].get("message_type") == "view_change" and t["payload"].get("sequence_number") == sequence
        ]


def _make_consensus(session_factory=None) -> MultiValidatorPoA:
    """One real MultiValidatorPoA per node — wired to that node's OWN chain
    state, because the strict-era derivations read chain-carried markers and
    in production each node reads its own db. Sharing one object across
    engines would fuse four nodes into one logical node."""
    mv = MultiValidatorPoA(CHAIN, load_state=False, chain_state_session_factory=session_factory)
    for addr in ADDRS:
        mv.add_validator(addr)
        mv.validators[addr].role = ValidatorRole.VALIDATOR
    return mv


def _chain_db(path, ghost: str | None):
    """One node's chain state: genesis plus, when ``ghost`` is given, the
    chain-carried removal — a ValidatorDeactivation marker at height 0, i.e.
    in the parent state a block at HEIGHT=1 builds on. In production the
    marker arrives by block import; seeding it in every node's db is the
    post-import state the network converges to."""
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
        if ghost is not None:
            session.add(ValidatorDeactivation(chain_id=CHAIN, validator_address=ghost, block_height=0))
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


def _version_at(height: int) -> int:
    """The height-derived state-transition version — the same derivation the
    importer and the probe use. Hardcoding a version here is exactly the
    version-height-coupling rot that reddened the #5292 harness on main."""
    from aitbc_chain.state.state_transition_txmeta import get_block_version_for_height

    return get_block_version_for_height(height)


def _correct_roots(db_engine, txs, height=HEIGHT):
    version = _version_at(height)
    st = StateTransition()
    with Session(db_engine) as session:
        for tx in txs:
            data = dict(tx)
            data.setdefault("value", data.get("amount", 0))
            st.apply_transaction_guarded(session, CHAIN, data, data["tx_hash"], block_version=version, block_height=height)
        session.flush()
        root = compute_state_root_full(session, CHAIN)
        aux = side_root_shadow.committed_fingerprint(session.connection().connection, version)["fingerprint"]
        session.rollback()
    return root, aux


def _body(txs, height, state_root, aux, proposer: str, ts=None) -> dict:
    b = {
        "chain_id": CHAIN,
        "height": height,
        "parent_hash": "0x" + "00" * 32,
        "proposer": proposer,
        "timestamp": (ts or T0).isoformat(),
        "tx_count": len(txs),
        "state_root": state_root,
        "aux_state_root": aux,
        "block_metadata": json.dumps({"state_transition_version": _version_at(height)}),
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


def _wire_prepare(sender: str, block_hash: str, sequence: int, view: int) -> dict:
    """The removed validator's prepare at the wire level, signed with its real
    key — byte-indistinguishable from the emission of a laggard, non-upgraded
    or adversarial ghost node. Post-fix the ghost's own engine correctly
    refuses to self-vote, so the only way the vote can exist on the network
    at all is this wire shape — which is exactly what intake must refuse."""
    import hashlib

    digest = hashlib.sha256(f"{block_hash}:{sequence}:{view}".encode()).hexdigest()
    msg = {
        "message_type": "prepare",
        "sender": sender,
        "view_number": view,
        "sequence_number": sequence,
        "digest": digest,
        "timestamp": time.time(),
        "block_hash": block_hash,
    }
    from aitbc_chain.consensus.pbft_vote_signature import pbft_vote_preimage

    msg["signature"] = sign_consensus_message(pbft_vote_preimage(msg, CHAIN), KEY_OF[sender])
    return msg


def _wire_pre_prepare(sender: str, body: dict, sequence: int, view: int) -> dict:
    """A correct pre-prepare at the wire level, signed with the scheduled
    proposer's real key — the same shape production gossip carries (5292 idiom)."""
    import hashlib

    digest = hashlib.sha256(f"{body['hash']}:{sequence}:{view}".encode()).hexdigest()
    msg = {
        "message_type": "pre_prepare",
        "sender": sender,
        "view_number": view,
        "sequence_number": sequence,
        "digest": digest,
        "timestamp": time.time(),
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


class Fleet:
    """Four real engines. Strict era armed from genesis; the ghost removed on
    the chain in every node's state; when ``prefix_intake`` is set, the
    strict-era intake derivation is reverted to the pre-#5322 rows-based gate
    (the mutation leg)."""

    def __init__(self, tmp_path, monkeypatch, prefix_intake: bool = False):
        monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
        import aitbc_chain.state.state_transition_txmeta as txmeta

        for version in txmeta.state_transition_rung_versions():
            if version >= 8:
                monkeypatch.setattr(txmeta.settings, f"state_transition_v{version}_height", 1)
        monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True, raising=False)
        monkeypatch.setattr(settings, "pbft_consensus_enabled", True, raising=False)
        monkeypatch.setattr(settings, "pbft_view_change_height", 1, raising=False)
        # the locked-cross-author re-proposal gate: production rotation carries
        # a locked block into the next view under a different proposer exactly
        # through this path — the scenario's round break cannot complete without it
        monkeypatch.setattr(settings, "pbft_locked_cross_author_height", 1, raising=False)
        monkeypatch.setattr(settings, "attestation_post_state_height", 1, raising=False)
        # the strict era, armed from genesis — the audit's exact configuration —
        # with the slashing flag OFF (migration scaffolding, deliberately unused
        # in the strict derivation)
        monkeypatch.setattr(settings, "pbft_certificate_strict_height", 0)
        monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", False)
        monkeypatch.setattr(settings, "validator_set", json.dumps([{"address": a, "stake": "1000"} for a in ADDRS]))
        if prefix_intake:
            from aitbc.crypto.signature_recovery import canonical_address
            from aitbc_chain.consensus.pbft_intake import _IntakeMixin

            def _rows_based_membership(self, sequence):
                # The pre-#5322 intake, reproduced exactly: the node's accumulated
                # rows — the legacy participants read WITHOUT the strict-removal
                # subtraction. `get_consensus_participants()` itself is strict-aware
                # since #5336, so calling it here no longer reverts anything; the
                # legacy branch is inlined — the exact pre-#5336 method body.
                con = self.consensus
                head = con._current_head_height()
                deactivated = con._chain_deactivated_addresses(head)
                return [
                    v.address
                    for v in con.validators.values()
                    if v.is_active
                    and v.role in (ValidatorRole.PROPOSER, ValidatorRole.VALIDATOR)
                    and canonical_address(v.address) not in deactivated
                ]

            monkeypatch.setattr(_IntakeMixin, "_vote_membership_set", _rows_based_membership)

        self.bus = Bus()
        self.engines: dict[str, PBFTConsensus] = {}
        self.executed: dict[str, list[str]] = {}
        self.dbs = {}
        for addr in ADDRS:
            db = _chain_db(tmp_path / f"chain-{addr[2:10]}-{uuid.uuid4().hex[:6]}.db", ghost=GHOST)
            self.dbs[addr] = db
            mv = _make_consensus(session_factory=_factory_for(db))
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

    def correct_body(self, proposer: str, ts=None):
        txs = [_transfer("0x" + "aa" * 32)]
        root, aux = _correct_roots(self.dbs[proposer], txs)
        return txs, _body(txs, HEIGHT, root, aux, proposer, ts=ts)


def _prepare_senders(engine: PBFTConsensus, sequence: int, view: int) -> set[str]:
    key = f"{sequence}:{view}"
    out = set()
    for msg in engine.state.prepared_messages.get(key, []):
        out.add(str(msg.sender).lower())
    return out


async def _drive_round0(fleet: Fleet, proposer_v0: str, body: dict, ghost_wire: dict | None = None):
    """View 0: the scheduled proposer's pre-prepare reaches every engine at the
    wire level, signed with its real key — correct in every field. Everything
    after — prepare/commit voting, quorum arithmetic, lock formation — is real
    engine behavior (the #5292 choreography).

    When ``ghost_wire`` is given it is delivered to each non-ghost engine
    immediately after that engine's pre-prepare — the live-contemporaneous
    arrival order of the real incident, where the removed validator was a
    fast live voter and its prepare beat the quorum window. The bus delivers
    synchronously, so this ordering is deterministic: the vote lands inside
    the quorum window everywhere, which is exactly what the commit-lock
    bundle freezes in the rows-based (pre-fix) world — and exactly what the
    strict-era intake must refuse regardless of timing in the fixed world."""
    wire = _wire_pre_prepare(proposer_v0, body, HEIGHT, 0)
    if ghost_wire is not None:
        fleet.bus.traffic.append({"topic": "consensus", "payload": dict(ghost_wire)})
    for addr, eng in fleet.engines.items():
        await eng.handle_incoming_message(dict(wire))
        if ghost_wire is not None and addr.lower() != GHOST.lower():
            await eng.handle_incoming_message(dict(ghost_wire))
    await asyncio.sleep(1.5)

    class _Done:
        def done(self):
            return True

        def cancel(self):
            pass

    return _Done()


@pytest.mark.asyncio
async def test_p1_boundary_holds_and_p2_height_completes(tmp_path, monkeypatch):
    fleet = Fleet(tmp_path, monkeypatch)

    # the rotation the chain itself derives post-#5331: the strict-era active
    # set — the chain-removed ghost gets NO proposer turn regardless of the
    # slashing flag (the turn list and the vote list are one derivation now).
    proposer_v0 = scheduled_proposer(CANONICAL, HEIGHT, 0)
    proposer_v1 = scheduled_proposer(CANONICAL, HEIGHT, 1)
    assert proposer_v0 != proposer_v1, "round-robin must rotate the slot"
    assert GHOST not in (proposer_v0, proposer_v1), "the ghost never schedules in the strict era"

    txs, good = fleet.correct_body(proposer_v0)

    # -- view 0: real proposal, all four nodes live, prepares flow — and the
    # ghost's prepare hits the wire inside the quorum window (the
    # laggard/non-upgraded-node shape the audit measured; post-fix the
    # ghost's own fixed engine would correctly refuse to self-vote, so the
    # wire injection IS the realistic emission). Timing is the incident's
    # own: a fast live voter, well inside the window — the strict-era intake
    # boundary must hold regardless of timing.
    ghost_wire = _wire_prepare(GHOST, good["hash"], HEIGHT, 0)

    # -- the second votes of the round get lost: the loss is armed BEFORE the
    # round starts — every commit of view 0 dies at the bus
    fleet.bus.drop_pred = lambda p: p.get("message_type") == "commit" and p.get("view_number") == 0
    task = await _drive_round0(fleet, proposer_v0, good, ghost_wire=ghost_wire)

    # p1a — the boundary holds in the engine state: not one correct node's
    # prepare bucket carries the ghost's vote, though the vote really hit the wire
    ghost_prepares = [t for t in fleet.bus.traffic if str(t["payload"].get("sender", "")).lower() == GHOST.lower()]
    assert ghost_prepares, "championship of the scenario: the ghost's vote must really hit the wire"
    for addr in CANONICAL:
        senders = _prepare_senders(fleet.engines[addr], HEIGHT, 0)
        assert GHOST.lower() not in senders, (
            f"{addr[:10]} accepted the removed validator's prepare at intake — the pollution path"
        )

    await asyncio.sleep(1.2)
    if not task.done():
        task.cancel()
    for addr in CANONICAL:
        assert good["hash"] not in fleet.executed[addr], "round 0 must not complete — the scenario's premise"

    # -- switch off: the ghost leaves the network (the operator mitigation)
    fleet.bus.detach(GHOST)

    # -- the round breaks: round timers fire on correct nodes (emulated)
    for addr in CANONICAL:
        await fleet.engines[addr]._send_view_change(HEIGHT, 1)
    await asyncio.sleep(1.0)

    # p1b — no lock proof on the wire carries the ghost: every VIEW_CHANGE's
    # embedded proof is ghost-free, the pollution path closed end-to-end
    vcs = fleet.bus.view_changes(HEIGHT)
    assert vcs, "correct nodes must have sent view changes"
    for t in vcs:
        lock = t["payload"].get("lock") or {}
        for m in lock.get("msgs", []):
            assert str(m.get("sender", "")).lower() != GHOST.lower(), (
                "a lock proof carrying the removed validator reached the wire — the wedge ingredient"
            )

    # -- rotation: the view-1 proposer runs the real pipeline
    fleet.bus.drop_pred = None  # the network heals with the new round
    # rotation re-proposes the LOCKED view-0 body — correct nodes prepared it,
    # so PBFT continuity carries the same block (original proposer, original
    # timestamp, original signature) into view 1, exactly as production
    # rotation does when a lock exists. Import validation passes it at round 0
    # by its own timestamp — the view machinery is a voting-layer concept.
    prop1 = fleet.engines[proposer_v1]
    result = await asyncio.wait_for(
        prop1.propose_and_wait(
            proposer_v1,
            good["hash"],
            timeout=8.0,
            sequence=HEIGHT,
            view=1,
            block_payload=good,
        ),
        timeout=12.0,
    )

    # p2 — the height still gets its block: every correct node executed
    assert result is True, "rotation must complete the height after the lost-vote round"
    for addr in CANONICAL:
        assert good["hash"] in fleet.executed[addr], f"{addr[:10]} did not execute — liveness broken"


@pytest.mark.asyncio
async def test_p3_mutation_rows_based_intake_wedges_the_height(tmp_path, monkeypatch):
    """The pre-#5322 world in an otherwise-fixed tree: intake weighs the
    accumulated rows again. The ghost's prepare is accepted, the commit-locks
    bundle it, the next round refuses the poisoned proofs — the height must
    NOT complete within the round budget. This pin is the evidence that p1/p2
    measure the intake derivation and no incidental harness property."""
    fleet = Fleet(tmp_path, monkeypatch, prefix_intake=True)

    proposer_v0 = scheduled_proposer(CANONICAL, HEIGHT, 0)
    proposer_v1 = scheduled_proposer(CANONICAL, HEIGHT, 1)
    txs, good = fleet.correct_body(proposer_v0)

    ghost_wire = _wire_prepare(GHOST, good["hash"], HEIGHT, 0)
    fleet.bus.drop_pred = lambda p: p.get("message_type") == "commit" and p.get("view_number") == 0
    task = await _drive_round0(fleet, proposer_v0, good, ghost_wire=ghost_wire)

    # mutation premise: correct nodes DID accept the ghost's prepare
    accepted = any(GHOST.lower() in _prepare_senders(fleet.engines[a], HEIGHT, 0) for a in CANONICAL)
    assert accepted, "mutation failure: rows-based intake must accept the ghost's vote"

    await asyncio.sleep(1.2)
    if not task.done():
        task.cancel()
    fleet.bus.detach(GHOST)

    for addr in CANONICAL:
        await fleet.engines[addr]._send_view_change(HEIGHT, 1)
    await asyncio.sleep(1.0)

    # the wedge ingredient on the wire: at least one poisoned lock proof —
    # the exact artifact the auditor measured refusing rotation
    poisoned = False
    for t in fleet.bus.view_changes(HEIGHT):
        lock = t["payload"].get("lock") or {}
        if any(str(m.get("sender", "")).lower() == GHOST.lower() for m in lock.get("msgs", [])):
            poisoned = True
    assert poisoned, "mutation failure: the polluted lock proof must reach the wire pre-fix"

    fleet.bus.drop_pred = None
    prop1 = fleet.engines[proposer_v1]
    try:
        result = await asyncio.wait_for(
            prop1.propose_and_wait(
                proposer_v1,
                good["hash"],
                timeout=5.0,
                sequence=HEIGHT,
                view=1,
                block_payload=good,
            ),
            timeout=8.0,
        )
    except (asyncio.TimeoutError, asyncio.CancelledError):
        result = False

    executed_count = sum(1 for a in CANONICAL if good["hash"] in fleet.executed[a])
    assert result is not True or executed_count < len(CANONICAL), (
        "the mutation must wedge the height — the auditor's stuck shape reproduced"
    )
    assert executed_count < len(CANONICAL), (
        f"pre-fix the height must NOT complete network-wide; got {executed_count} executions"
    )
