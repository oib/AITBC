"""#5353 — the trusted-maker list must compare canonically at save/import.
The audit (this row's comments): since #5341 the voting side accepts a block
whose maker is written in any spelling — but `sync_validator.py` compared the
proposer against `TRUSTED_PROPOSERS` as raw text at import, so a correctly
decided block was refused at save and the chain stalled at the height; no
restart helps, the same block is decided again and refused again. Both
directions are broken pre-fix: a lower-case maker against a normal-spelled
list, and — the honest-network shape — a normal maker against a lower-case
list (since #5334 a node writes its own name canonically, so an all-lowercase
network stops at its first post-update block).
The fix: the trusted set is canonical-keyed at ingestion (constructor,
add/remove) and the proposer's lookup key is canonicalized at the comparison —
the audit's "canonical_address on both sides". The proposer text inside the
block is never rewritten; it is part of what the signature covers. The
`genesis` literal is unchanged: `canonical_address` passes non-addresses
through lowercased and it is already lowercase.
Harness: the decided-block half runs on four real PBFTConsensus engines (the
#5340 precedent) — the maker's lowercase-authored proposal is wire-injected,
signed with its real key, because a correct local engine writes canonically
since #5334; everything after — prepare/commit voting, quorum arithmetic —
is real engine behavior. The import half is the real `ChainSync.import_block`
into a real per-node chain database, exactly the audit's measurement shape.
Pins:
- p1  lower-case maker, normal-spelled list: the block is voted through by
      real engines AND saved at import — pre-fix the import refused it;
- p2  normal maker, lower-case list: the inverse direction, the honest
      all-lowercase network — saved at import;
- p3  parity/scope control: a maker outside the list is still refused in
      every spelling — the fix widens spelling, never membership; and the
      `genesis` literal survives ingestion unchanged.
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

CHAIN = "tl5353"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEYS = ["0x" + f"{i:02x}" * 32 for i in (1, 2, 3, 4)]
ADDRS = sorted(derive_ethereum_address(k) for k in KEYS)
KEY_OF = {derive_ethereum_address(k): k for k in KEYS}
CLIENT_KEY = "0x" + "77" * 32
CLIENT = derive_ethereum_address(CLIENT_KEY)
CLIENT2 = derive_ethereum_address("0x" + "88" * 32)
HEIGHT = 1


class Bus:
    """In-process gossip — the #5292/#5340 shape, synchronous delivery."""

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


def _make_consensus(session_factory=None) -> MultiValidatorPoA:
    mv = MultiValidatorPoA(CHAIN, load_state=False, chain_state_session_factory=session_factory)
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


def _version_at(height: int) -> int:
    from aitbc_chain.state.state_transition_txmeta import get_block_version_for_height

    return get_block_version_for_height(height)


def _correct_roots(db_engine, txs, height=HEIGHT):
    """The state/aux roots a correct block carries — the #5327 idiom."""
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


def _body(txs, height, state_root, aux, proposer_spelling: str, signing_key: str, ts=None) -> dict:
    """A correct block body except that the proposer text is exactly
    ``proposer_spelling`` — signed with the maker's real key over the body as
    written, so the signature is valid whatever the casing."""
    b = {
        "chain_id": CHAIN,
        "height": height,
        "parent_hash": "0x" + "00" * 32,
        "proposer": proposer_spelling,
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
    b["signature"] = sign_block_hash(b, signing_key)
    return b


def _wire_vote(vtype: str, sender_spelling: str, key: str, block_hash: str, sequence: int, view: int) -> dict:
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


def _wire_pre_prepare(sender_spelling: str, body: dict, sequence: int, view: int, key: str) -> dict:
    digest = hashlib.sha256(f"{body['hash']}:{sequence}:{view}".encode()).hexdigest()
    msg = {
        "message_type": "pre_prepare",
        "sender": sender_spelling,
        "view_number": view,
        "sequence_number": sequence,
        "digest": digest,
        "timestamp": time.time(),
        "block_hash": body["hash"],
        "block": body,
    }
    msg["signature"] = sign_consensus_message(pbft_vote_preimage(msg, CHAIN), key)
    return msg


class Fleet:
    def __init__(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(settings, "multi_validator_consensus_enabled", True, raising=False)
        monkeypatch.setattr(settings, "pbft_view_change_height", 1, raising=False)
        monkeypatch.setattr(settings, "attestation_post_state_height", 1, raising=False)
        monkeypatch.setattr(settings, "pbft_locked_cross_author_height", 1, raising=False)
        # the strict certificate era deliberately NOT armed: the trusted-list
        # comparison is era-independent (the audit measured the same stall with
        # the strict vote rule on and off), and the legacy attestation path is
        # what the wave fleet's imports exercise today
        monkeypatch.setattr(settings, "pbft_certificate_strict_height", None)
        monkeypatch.setattr(settings, "consensus_chain_slashing_enabled", False)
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


async def _vote_through(fleet: Fleet, maker: str, body: dict, maker_spelling: str) -> None:
    """Round 0 with the maker's proposal wire-injected in the exact spelling
    the scenario needs — a correct engine writes canonically since #5334, so
    the wire shape IS the realistic emission of a maker writing otherwise.
    The maker's prepare is wire-injected for the same reason (intake
    deliberately never prepares on a self-authored pre-prepare; production's
    pipeline emits it, no harness engine runs one)."""
    pp = _wire_pre_prepare(maker_spelling, body, HEIGHT, 0, KEY_OF[maker])
    await fleet.bus.publish(f"pbft.pre_prepare.{CHAIN}", pp)
    await fleet.engines[maker].handle_incoming_message(dict(pp))
    maker_prepare = _wire_vote("prepare", maker_spelling, KEY_OF[maker], body["hash"], HEIGHT, 0)
    await fleet.bus.publish(f"pbft.prepare.{CHAIN}", maker_prepare)
    await fleet.engines[maker].handle_incoming_message(dict(maker_prepare))


def _commit_quorum_reached(fleet: Fleet, height: int, view: int) -> bool:
    key = f"{height}:{view}"
    counts = []
    for eng in fleet.engines.values():
        msgs = eng.state.committed_messages.get(key, [])
        digests = {m.digest for m in msgs}
        counts.append(max((sum(1 for m in msgs if m.digest == d) for d in digests), default=0))
    required = fleet.engines[ADDRS[0]].required_messages
    return any(c >= required for c in counts)


def _import_into_fresh_db(tmp_path, block: dict, trusted: list[str]) -> tuple[bool, str]:
    """The real ChainSync.import_block into a fresh per-node chain database —
    the audit's measurement shape exactly."""
    from aitbc_chain.sync import ChainSync
    from aitbc_chain.sync_validator import ProposerSignatureValidator

    db = _chain_db(tmp_path / f"import-{uuid.uuid4().hex[:6]}.db")
    validator = ProposerSignatureValidator(trusted)
    sync = ChainSync(_factory_for(db), chain_id=CHAIN, validator=validator, validate_signatures=True)
    result = sync.import_block(dict(block), transactions=list(block.get("transactions") or []))
    ok = bool(getattr(result, "accepted", False))
    reason = str(getattr(result, "reason", "") or result)
    return ok, reason


async def _decided_block(tmp_path, monkeypatch, maker_spelling: str) -> dict:
    """Drive one real round: the scheduled maker's proposal in the given
    spelling, real voting, commit quorum — returns the decided block body
    with its attestation set attached exactly as production assembles it
    post-decision (the block hash never covers block_metadata, which is why
    the certificate can attach after the fact at all)."""
    fleet = Fleet(tmp_path, monkeypatch)
    maker = scheduled_proposer(ADDRS, HEIGHT, 0)
    txs = [_transfer("0x" + "aa" * 32)]
    root, aux = _correct_roots(fleet.dbs[maker], txs)
    body = _body(txs, HEIGHT, root, aux, maker_spelling, KEY_OF[maker])
    await _vote_through(fleet, maker, body, maker_spelling)
    deadline = time.time() + 8.0
    while time.time() < deadline:
        if _commit_quorum_reached(fleet, HEIGHT, 0):
            break
        await asyncio.sleep(0.2)
    assert _commit_quorum_reached(fleet, HEIGHT, 0), (
        "the vote half of the custody chain broke — post-#5341 engines must vote "
        "the spelling-variant block through; that is the behavior this row's import half must match"
    )
    # the decided block's certificate: every validator's attestation over the
    # block header, signed with its real key — the legacy-path attestation
    # shape the import validates
    attestations = [{"validator": a, "signature": sign_block_hash(body, KEY_OF[a])} for a in ADDRS]
    metadata = json.loads(body["block_metadata"])
    metadata["attestations"] = attestations
    body["block_metadata"] = json.dumps(metadata)
    return body


@pytest.mark.asyncio
async def test_p1_lowercase_maker_normal_list_is_saved(tmp_path, monkeypatch):
    """The wave-critical direction: a cheating (or laggard) maker writes its
    own name in lower case. The network votes the block through — decided,
    final, immutable consensus history — and the import must SAVE it: pre-fix
    the raw-text trusted comparison refused and the chain stalled at the
    height forever."""
    maker = scheduled_proposer(ADDRS, HEIGHT, 0)
    body = await _decided_block(tmp_path, monkeypatch, maker.lower())
    assert body["proposer"] == maker.lower()
    assert body["proposer"] != maker, "the pin must exercise a genuinely different spelling"
    ok, reason = _import_into_fresh_db(tmp_path, body, list(ADDRS))
    assert ok, f"decided but unsavable — the stall the audit measured: {reason}"


@pytest.mark.asyncio
async def test_p2_normal_maker_lowercase_list_is_saved(tmp_path, monkeypatch):
    """The honest-network direction: an all-lowercase network configures
    VALIDATOR_SET and TRUSTED_PROPOSERS in lower case; since #5334 the node
    writes its maker name canonically. Pre-fix this network's first
    post-update block refused at import — the chain stops at genesis."""
    maker = scheduled_proposer(ADDRS, HEIGHT, 0)
    body = await _decided_block(tmp_path, monkeypatch, maker)
    assert body["proposer"] == maker, "control: the normal spelling is the canonical one here"
    ok, reason = _import_into_fresh_db(tmp_path, body, [a.lower() for a in ADDRS])
    assert ok, f"the honest lowercase network cannot save its own blocks: {reason}"


def test_p3_membership_itself_unchanged():
    """Parity control: the fix widens spelling, never membership — a maker
    outside the trusted set is refused in every spelling, and the genesis
    literal passes ingestion unchanged."""
    from aitbc_chain.sync_validator import ProposerSignatureValidator

    v = ProposerSignatureValidator(list(ADDRS) + ["genesis"])
    assert "genesis" in v.trusted_proposers, "the genesis literal must survive ingestion unchanged"
    outsider = derive_ethereum_address("0x" + "99" * 32)
    assert canonical_address(outsider) not in v.trusted_proposers
    refusal = v._verify_proposer_auth({"signature": "", "height": 0}, outsider)
    assert refusal is not None and "not in trusted set" in refusal, "a non-member must still be refused"
    # and in its lower-case spelling too — membership is spelling-independent
    refusal_lower = v._verify_proposer_auth({"signature": "", "height": 0}, outsider.lower())
    assert refusal_lower is not None, "a non-member in lowercase is still a non-member"
    # the runtime mutation API is symmetric: an operator adding a validator in
    # lower case must add the SAME identity the vote side recognizes, and a
    # removal in a second spelling must remove it — pre-fix each spelling
    # filed or discarded its own raw-text entry
    v2 = ProposerSignatureValidator([])
    v2.add_trusted(ADDRS[0].lower())
    assert canonical_address(ADDRS[0]) in v2.trusted_proposers, "add_trusted must key the canonical identity"
    v2.remove_trusted("0x" + canonical_address(ADDRS[0])[2:].upper())
    assert canonical_address(ADDRS[0]) not in v2.trusted_proposers, "remove_trusted in any spelling must remove the identity"
