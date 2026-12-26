"""#5340 — one validator must count once whatever the spelling of its votes.
The audit (comments on the row): a validator key-holder signs its commit three
times, writing its own address in three spellings (canonical, lower case,
upper case) — every one a validly signed message, the sender text is part of
the signed preimage. Pre-fix the intake dedup compares raw sender text, and
`_digest_count` counts messages rather than distinct validators, so one node
counts three votes, believes the height decided, and never sends another
view-change: the two remaining honest nodes cannot reach the VC quorum and
the height wedges until restart. Safety holds throughout — the certificate
validation already counts canonically and refuses the false proof — this is
a pure liveness attack, needing only one fooled node.
The fix, per the audit's own guidance: compare and count by
`canonical_address(sender)` in the dedup, the quorum counting funnel, and
the equivocation evidence store — the sender text inside the message is
never rewritten, it is part of the signed text.
Harness: four real PBFTConsensus engines on one in-process gossip bus, each
with its own real MultiValidatorPoA and chain state — the #5292/#5327
precedent. The attacker's spelling-variant commits are wire-injected, signed
with its real key over each variant's own preimage: byte-indistinguishable
from the emission of a compromised validator host — a correct local engine
never emits them, so the wire shape IS the realistic adversary.
Pins:
- p1  the attack wedge is closed: after the three-spellings commit blast the
      victim's commit bucket holds ONE entry for the attacker (canonical
      dedup), `_certified_hash` reads no false decision, the victim joins
      the view-change round, and rotation completes the height on every
      honest node — the audit's "finishes in round 1" done-when;
- p2  a cross-spelling double-sign is recorded as evidence: two conflicting
      commits from one validator in different spellings trigger equivocation
      detection through the canonical-keyed store — pre-fix each spelling
      filed its own bucket and the conflict never compared;
- p3  parity control: distinct validators still count distinctly — the fix
      collapses spellings, not validators.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from sqlmodel import Session, create_engine, select

from aitbc.crypto.consensus_signing import sign_block_hash, sign_consensus_message
from aitbc.crypto.crypto import derive_ethereum_address
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.utils import DEFAULT_TX_FEE_UNITS
from aitbc_chain.base_models import Account, Block
from aitbc_chain.config import settings
from aitbc_chain.consensus.block_hash import compute_block_hash
from aitbc_chain.consensus.multi_validator_poa import MultiValidatorPoA, ValidatorRole
from aitbc_chain.consensus.pbft import PBFTConsensus
from aitbc_chain.consensus.pbft_view_change import scheduled_proposer
from aitbc_chain.consensus.pbft_vote_signature import pbft_vote_preimage
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc.utils import sign_transaction_data
from aitbc_chain.state.state_root_utils import compute_state_root_full

CHAIN = "vs5340"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEYS = ["0x" + f"{i:02x}" * 32 for i in (1, 2, 3, 4)]
ADDRS = sorted(derive_ethereum_address(k) for k in KEYS)
KEY_OF = {derive_ethereum_address(k): k for k in KEYS}
CLIENT_KEY = "0x" + "77" * 32
CLIENT = derive_ethereum_address(CLIENT_KEY)
CLIENT2 = derive_ethereum_address("0x" + "88" * 32)
HEIGHT = 1


class Bus:
    """In-process gossip — the #5292/#5327 shape. Delivery is synchronous, so
    the harness controls arrival order exactly; the partial pre-prepare
    delivery of the attack is done by direct injection, bypassing the bus."""

    def __init__(self) -> None:
        self.engines: dict[str, PBFTConsensus] = {}
        self.traffic: list[dict] = []
        self.drop_pred = None

    def attach(self, engine: PBFTConsensus, address: str) -> None:
        self.engines[address.lower()] = engine

    def detach(self, address: str) -> None:
        self.engines.pop(address.lower(), None)

    async def publish(self, topic: str, payload: dict) -> None:
        self.traffic.append({"topic": topic, "payload": dict(payload)})
        if self.drop_pred is not None and self.drop_pred(payload):
            return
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
    mv = MultiValidatorPoA(CHAIN, load_state=False, chain_state_session_factory=session_factory)
    for addr in ADDRS:
        mv.add_validator(addr)
        mv.validators[addr].role = ValidatorRole.VALIDATOR
    return mv


def _chain_db(path):
    """One node's chain state: genesis only — no removal markers here; the
    attack needs nothing but a correct chain."""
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
    """The state/aux roots a correct block carries — the #5327 idiom verbatim:
    apply through the real guarded transition against a throwaway session,
    read the committed fingerprint, roll back. The version is derived, never
    hardcoded — hardcoding is the version-height-coupling rot."""
    from aitbc_chain.state import side_root_shadow
    from aitbc_chain.state.state_transition import StateTransition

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


def _version_at(height: int) -> int:
    from aitbc_chain.state.state_transition_txmeta import get_block_version_for_height

    return get_block_version_for_height(height)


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


def _wire_vote(vtype: str, sender_spelling: str, key: str, block_hash: str, sequence: int, view: int) -> dict:
    """A vote at the wire level, signed with the real key over the preimage
    carrying exactly ``sender_spelling`` — a validly signed message whatever
    the casing, since the sender text is part of the signed payload. This is
    the exact emission a compromised validator host can produce and a correct
    engine never will."""
    digest = hashlib.sha256(f"{block_hash}:{sequence}:{view}".encode()).hexdigest()
    msg = {
        "message_type": vtype,
        "sender": sender_spelling,
        "view_number": view,
        "sequence_number": sequence,
        "digest": digest,
        "timestamp": time.time(),
        "block_hash": block_hash,
    }
    msg["signature"] = sign_consensus_message(pbft_vote_preimage(msg, CHAIN), key)
    return msg


def _wire_pre_prepare(sender: str, body: dict, sequence: int, view: int) -> dict:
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
    msg["signature"] = sign_consensus_message(pbft_vote_preimage(msg, CHAIN), KEY_OF[sender])
    return msg


class Fleet:
    def __init__(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True, raising=False)
        monkeypatch.setattr(settings, "pbft_view_change_height", 1, raising=False)
        monkeypatch.setattr(settings, "attestation_post_state_height", 1, raising=False)
        monkeypatch.setattr(settings, "pbft_locked_cross_author_height", 1, raising=False)
        monkeypatch.setattr(settings, "pbft_certificate_strict_height", 0)
        monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", False)
        monkeypatch.setattr(settings, "consensus_slashing_enabled", True, raising=False)
        monkeypatch.setattr(settings, "validator_set", json.dumps([{"address": a, "stake": "1000"} for a in ADDRS]))
        self.bus = Bus()
        self.engines: dict[str, PBFTConsensus] = {}
        self.executed: dict[str, list[str]] = {}
        self.dbs = {}
        for addr in ADDRS:
            db = _chain_db(tmp_path / f"chain-{addr[2:10]}-{uuid.uuid4().hex[:6]}.db")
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


@pytest.mark.asyncio
async def test_p1_three_spellings_attack_does_not_wedge(tmp_path, monkeypatch):
    """The audit's measured attack, end to end: the round-0 maker is the
    attacker; its pre-prepare reaches ONE victim only; the attacker is silent
    thereafter except for its commit in three spellings. Post-fix the victim
    counts the attacker once, joins the view-change round, and rotation
    completes the height on every honest node. Pre-fix the victim counted
    three, believed the height decided, and the round-change quorum never
    assembled — the wedge."""
    fleet = Fleet(tmp_path, monkeypatch)
    proposer_v0 = scheduled_proposer(ADDRS, HEIGHT, 0)
    proposer_v1 = scheduled_proposer(ADDRS, HEIGHT, 1)
    assert proposer_v0 != proposer_v1, "round-robin must rotate the slot"
    attacker = proposer_v0  # the maker of round 0 is the compromised key
    honest = [a for a in ADDRS if a != attacker]
    victim = honest[0]

    txs, good = fleet.correct_body(attacker)

    # -- round 0: the attacker's pre-prepare reaches the victim and ONLY the
    # victim (the audit's "sends its block to one node only") — direct
    # injection, since the bus fans out to everyone
    pp = _wire_pre_prepare(attacker, good, HEIGHT, 0)
    await fleet.engines[victim].handle_incoming_message(dict(pp))
    await asyncio.sleep(0.3)

    # -- the attacker's commit in three spellings hits the whole network,
    # each a validly signed message over its own sender text
    canon = canonical_address(attacker)
    variants = [canon, canon.lower(), "0x" + canon[2:].upper()]
    assert len(set(variants)) == 3, "the spelling variants must be three distinct wire texts"
    assert len({canonical_address(v) for v in variants}) == 1, "and one canonical identity — the test premise"
    for spelling in variants:
        wire = _wire_vote("commit", spelling, KEY_OF[attacker], good["hash"], HEIGHT, 0)
        await fleet.bus.publish(f"pbft.commit.{CHAIN}", wire)
        # the prepare phase is multiplied too — the done-when covers both
        # phases, and pre-fix the triple-spelled prepare inflates the prepare
        # quorum exactly as the commit inflates the decision
        wire_p = _wire_vote("prepare", spelling, KEY_OF[attacker], good["hash"], HEIGHT, 0)
        await fleet.bus.publish(f"pbft.prepare.{CHAIN}", wire_p)
    await asyncio.sleep(0.4)

    # -- the canonical-dedup pin: the victim's commit bucket holds the
    # attacker AT MOST ONCE, though three validly signed spelling variants
    # really hit the wire
    key = f"{HEIGHT}:0"
    for phase, table in (("commit", "committed_messages"), ("prepare", "prepared_messages")):
        bucket = getattr(fleet.engines[victim].state, table).get(key, [])
        attacker_entries = [m for m in bucket if canonical_address(str(m.sender)) == canon]
        assert len(attacker_entries) <= 1, (
            f"victim stored {len(attacker_entries)} spelling-variants of one validator's {phase} — "
            "the dedup still compares raw sender text"
        )

    # -- no false decision: distinct-validators counting never lets one
    # key-holder reach quorum alone
    assert fleet.engines[victim]._certified_hash(HEIGHT) is None, (
        "the victim believes the height decided on one validator's triple-spelled vote — "
        "it will never view-change again: the audit's wedge"
    )
    assert good["hash"] not in fleet.executed[victim]

    # -- the attacker goes silent; round timers fire on the honest nodes
    # (emulated, the one piece of production timing the harness controls).
    # The victim MUST join — pre-fix it believed the height decided and
    # stayed silent forever.
    fleet.bus.detach(attacker)
    for addr in honest:
        await fleet.engines[addr]._ensure_view_change_sent(HEIGHT, 1, None)
    await asyncio.sleep(0.8)
    vc_senders = {canonical_address(str(t["payload"].get("sender", ""))) for t in fleet.bus.view_changes(HEIGHT)}
    for addr in honest:
        assert canonical_address(addr) in vc_senders, (
            f"{addr[:10]} never view-changed — the fooled-node silence that wedges the round"
        )

    # -- rotation: the round-1 maker's fresh proposal at the wire, then real
    # voting. The height must complete on every honest node — the audit's
    # "finishes in round 1".
    txs1, body1 = fleet.correct_body(proposer_v1, ts=datetime(2026, 1, 1, 0, 1, 30, tzinfo=UTC))
    pp1 = _wire_pre_prepare(proposer_v1, body1, HEIGHT, 1)
    await fleet.bus.publish(f"pbft.pre_prepare.{CHAIN}", pp1)
    # the maker processes its own proposal locally in production (the engine
    # is built for looped-back self-delivery — the duplicate check owns the
    # overlap); the bus deliberately never loops back, so feed it directly.
    await fleet.engines[proposer_v1].handle_incoming_message(dict(pp1))
    # and the maker's prepare: intake deliberately never prepares on a
    # self-authored pre-prepare — in production that vote comes from the
    # maker's own proposal pipeline (`propose_and_wait`), which no harness
    # engine runs. Its faithful wire representation, signed with the real key:
    maker_prepare = _wire_vote("prepare", proposer_v1, KEY_OF[proposer_v1], body1["hash"], HEIGHT, 1)
    await fleet.bus.publish(f"pbft.prepare.{CHAIN}", maker_prepare)
    await fleet.engines[proposer_v1].handle_incoming_message(dict(maker_prepare))
    deadline = time.time() + 8.0
    while time.time() < deadline:
        if all(body1["hash"] in fleet.executed[a] for a in honest):
            break
        await asyncio.sleep(0.2)
    for addr in honest:
        assert fleet.executed[addr], f"{addr[:10]} executed nothing — the height wedged"
        # "finishes in round 1" exactly: the block that lands is the rotated
        # round's fresh body — never the attacker's round-0 block, which no
        # honest quorum ever voted
        assert body1["hash"] in fleet.executed[addr], (
            f"{addr[:10]} did not execute the round-1 body — the rotation is not what completed the height"
        )
        assert good["hash"] not in fleet.executed[addr], (
            f"{addr[:10]} executed the attacker's round-0 block — no honest quorum ever backed it"
        )


@pytest.mark.asyncio
async def test_p2_cross_spelling_double_sign_is_evidence(tmp_path, monkeypatch):
    """Two conflicting commits from one validator in DIFFERENT spellings must
    be recorded as equivocation evidence. Pre-fix each spelling filed its own
    raw-keyed bucket and the conflict scan never compared them."""
    monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True, raising=False)
    monkeypatch.setattr(settings, "validator_set", json.dumps([{"address": a, "stake": "1000"} for a in ADDRS]))
    mv = _make_consensus()
    val = ADDRS[0]
    canon = canonical_address(val)
    # same round, conflicting blocks, one per spelling — the auditor's exact case
    mv.record_commit(canon, "0x" + "aa" * 32, 0)
    mv.record_commit("0x" + canon[2:].upper(), "0x" + "bb" * 32, 0)
    store = mv.commit_messages
    canonical_keys = {canonical_address(k) for k in store}
    assert len(canonical_keys) == 1, (
        f"one validator filed under {len(canonical_keys)} canonical identities — the evidence store still keys raw spelling"
    )
    records = [r for k in store for r in store[k]]
    conflicting = [r for r in records if r.get("round") == 0]
    hashes = {r.get("block_hash") for r in conflicting}
    assert len(hashes) == 2, "both conflicting votes must be recorded under the one canonical identity"


def test_p4_digest_count_counts_distinct_validators():
    """The counting funnel pinned directly: three validly signed messages in
    three spellings of ONE key count once — whatever path inserted them into
    the bucket. The intake dedup is the first wall; this is the semantic one
    the quorum arithmetic actually reads."""
    from aitbc_chain.consensus.pbft import PBFTConsensus as _P

    class _M:
        def __init__(self, sender, digest):
            self.sender = sender
            self.digest = digest

    canon = canonical_address(ADDRS[0])
    digest = "abc"
    msgs = [_M(canon, digest), _M(canon.lower(), digest), _M("0x" + canon[2:].upper(), digest)]
    assert _P._digest_count(msgs, digest) == 1, "one key-holder in three spellings must count once"
    # a different digest in the mix is not this quorum's business
    msgs.append(_M(ADDRS[1], "other"))
    assert _P._digest_count(msgs, digest) == 1
    # but the same validator's other-digest message counts for ITS digest
    assert _P._digest_count(msgs, "other") == 1


def test_p3_distinct_validators_still_count_distinctly():
    """Parity control: the fix collapses spellings, never validators — two
    different validators' votes for one digest still count as two."""
    from aitbc_chain.consensus.pbft import PBFTConsensus as _P

    class _M:
        def __init__(self, sender, digest):
            self.sender = sender
            self.digest = digest

    digest = "abc"
    msgs = [_M(ADDRS[0], digest), _M(ADDRS[1], digest)]
    assert _P._digest_count(msgs, digest) == 2, "two distinct validators must count as two"
    # and the empty bucket is zero, not nonsense
    assert _P._digest_count([], digest) == 0
