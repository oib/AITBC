"""#5164 part 3 — the every-field fuzz harness (test-only).

The audit's durable demand: "a test that feeds oversized numbers and lone
surrogates into every payload field of every type" — because a bound per
field did not catch the four audit fields, and new types will bring new
fields.

Mechanism: for every registered (tx_type, canonical payload) the canonical
must validate AND apply clean at v44 (the control — a type whose control
cannot apply has a meaningless fixture and the harness says so loudly).
Then every scalar payload field is mutated with every hostile value —
int64-overflowing ints, negative magnitudes, lone surrogates, over-length
strings, wrong types, containers, None — and the mutant is validated at v44:

- validation refuses  -> correct, done
- validation accepts  -> apply must not raise. Any exception out of apply
  is the audit's defect class unfixed, and the harness fails naming the
  exact type, field, and hostile value.

The registry is deliberately explicit: a type joins with a proven control,
so coverage is reviewable rather than magical.
"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import Account
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.state_transition import StateTransition

from .test_apply_parity import (
    CHAIN,
    PROVIDER,
    BUYER,
    BUYER_KEY,
    OTHER_KEY,
    _attach_sender_sig,
    _tx,
    derive_ethereum_address,
)

OWNER = BUYER
OTHER = derive_ethereum_address(OTHER_KEY)
HEIGHT = 1000
VERSION = 44

INT64_PLUS = 2**63
LONE_SURROGATE = "bad\ud800text"

HOSTILES: list[tuple[str, Any]] = [
    ("2^63", INT64_PLUS),
    ("2^63+1", INT64_PLUS + 1),
    ("-(2^63)", -(2**63)),
    ("lone-surrogate", LONE_SURROGATE),
    ("overlength-200", "x" * 200),
    ("bool", True),
    ("float", 1.5),
    ("dict", {"nested": "dict"}),
    ("list", ["list"]),
    ("none", None),
]


def _engine(tmp_path, tag):
    engine = create_engine(f"sqlite:///{tmp_path / ('fuzz-' + tag + '.db')}")
    chain_metadata.create_all(engine)
    return engine


def _seed(session):
    for addr in (OWNER, PROVIDER, OTHER):
        session.add(Account(chain_id=CHAIN, address=addr, balance=10**12, nonce=0))
    session.commit()


def _h(*parts):
    return "0x" + hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def _signed(tx_type, key, payload, nonce=0, value=0, sender=None, recipient=None):
    tx = _tx(sender or OWNER, recipient or OTHER, value, tx_type, payload or {})
    tx["nonce"] = nonce
    return _attach_sender_sig(tx, key)


def _canonical(tx_type):
    """One valid payload per registered type. Every entry must validate and
    apply clean at v44 in the harness — that is what the control pins."""
    payloads = {
        "MESSAGE": {"text": "hello"},
        "AGENT_SESSION_GRANT": {
            "session_id": "fuzz-sess-1",
            "agent_address": PROVIDER,
            "agent_id": "agent-x",
            "daily_cap": 1000,
            "ops": ["wallet.execute"],
        },
        "GPU_REGISTER": {
            "gpu_id": "fuzz-gpu-1",
            "miner_id": OWNER,
            "model": "A100",
            "memory_gb": 80,
            "cuda_version": "12.1",
            "region": "eu",
            "capabilities": [],
            "price_per_hour": "1.0",
        },
    }
    return dict(payloads[tx_type])


def _control_applies(st, tmp_path, tx_type):
    """The control: canonical validates and applies without raising at v44."""
    with Session(_engine(tmp_path, f"ctl-{tx_type}")) as session:
        _seed(session)
        tx = _signed(tx_type, BUYER_KEY, _canonical(tx_type))
        ok, msg = st.validate_transaction(session, CHAIN, tx, _h("ctl", tx_type), block_version=VERSION, block_height=HEIGHT)
        assert ok, f"{tx_type} canonical must validate at v44 — fixture broken: {msg}"
    with Session(_engine(tmp_path, f"ctlap-{tx_type}")) as session:
        _seed(session)
        tx = _signed(tx_type, BUYER_KEY, _canonical(tx_type))
        ok, msg = st.apply_transaction(session, CHAIN, tx, _h("ctlap", tx_type), block_version=VERSION, block_height=HEIGHT)
        assert ok, f"{tx_type} canonical must apply at v44 — fixture broken: {msg}"


def _scalar_fields(payload):
    for key, value in payload.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            yield key


@pytest.mark.parametrize("tx_type", ["MESSAGE", "AGENT_SESSION_GRANT", "GPU_REGISTER"])
def test_every_field_every_hostile_never_raises_in_apply(tmp_path, tx_type):
    st = StateTransition()
    _control_applies(st, tmp_path, tx_type)
    failures: list[str] = []
    canonical = _canonical(tx_type)
    for field in _scalar_fields(canonical):
        for hostile_name, hostile in HOSTILES:
            if hostile == canonical.get(field):
                continue  # the mutation must actually mutate
            payload = _canonical(tx_type)
            payload[field] = hostile
            tag = f"{tx_type[:4]}-{field[:8]}-{hostile_name[:6]}"
            try:
                with Session(_engine(tmp_path, tag)) as session:
                    _seed(session)
                    tx = _signed(tx_type, BUYER_KEY, payload)
                    ok, _msg = st.validate_transaction(
                        session, CHAIN, tx, _h("fz", tag), block_version=VERSION, block_height=HEIGHT
                    )
            # blind catch deliberate: the harness's whole point is that ANY exception type out of validation is a failure
            except Exception as e:  # noqa: BLE001
                failures.append(f"{tx_type}.{field}={hostile_name}: VALIDATION raised {type(e).__name__}: {e}")
                continue
            if not ok:
                continue  # cleanly refused — correct
            try:
                with Session(_engine(tmp_path, tag + "-ap")) as session:
                    _seed(session)
                    tx = _signed(tx_type, BUYER_KEY, payload)
                    st.apply_transaction(session, CHAIN, tx, _h("fzap", tag), block_version=VERSION, block_height=HEIGHT)
                    session.commit()
            # same deliberate blindness: the defect class is any exception escaping apply, regardless of type
            except Exception as e:  # noqa: BLE001
                failures.append(
                    f"{tx_type}.{field}={hostile_name}: validation ACCEPTED, then apply raised {type(e).__name__}: {e}"
                )
    assert not failures, "hostile payloads reached apply and raised:\n" + "\n".join(failures)


def test_registry_covers_the_audit_types():
    """The audit's four fields live on AGENT_SESSION_GRANT and GPU_REGISTER —
    both must be registered or the harness has silently lost its purpose."""
    for tx_type in ("AGENT_SESSION_GRANT", "GPU_REGISTER"):
        assert _canonical(tx_type), f"{tx_type} missing from the fuzz registry"
