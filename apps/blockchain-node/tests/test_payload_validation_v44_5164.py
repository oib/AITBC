"""v44 validation pins (#5164 part 2) — strict typing + storage-domain bounds
for the four AUDIT-BC-PAYLOAD-BLOCK-DROP-1 fields.

At or above v44 validation refuses:
  AGENT_SESSION_GRANT expires_at_height — non-int / out of int64 / non-positive
  AGENT_SESSION_GRANT agent_id          — non-str / lone surrogate / > 128 chars
  GPU_REGISTER memory_gb                — non-int (incl. bool) / out of int64 / negative
  GPU_REGISTER model                    — non-str / lone surrogate / > 128 chars / empty

Pre-rung (v43) the same shapes validate clean — replay byte-identical — and
die in apply exactly as the audit reproduced; part 1 contains that death to
the one transaction. The boundary pins lock the exact int64 edge and the
bool/float/numeric-string coercion the pre-rung verdicts perform.
"""

from __future__ import annotations

import hashlib

import pytest
from sqlmodel import Session, create_engine

from aitbc_chain.base_models import Account
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.state.agent_spend import agent_spend_verdict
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
AGENT = PROVIDER
OTHER = derive_ethereum_address(OTHER_KEY)
OWNER_KEY = BUYER_KEY

INT64_PLUS = 2**63
INT64_MAX = 2**63 - 1
LONE_SURROGATE = "bad\ud800text"
HEIGHT = 1000


def _engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'v44.db'}")
    chain_metadata.create_all(engine)
    return engine


def _seed(session):
    session.add(Account(chain_id=CHAIN, address=OWNER, balance=10**12, nonce=0))
    session.commit()


def _h(*parts):
    return "0x" + hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def _signed(tx_type, signer_key, payload, nonce=0, value=0, sender=None, recipient=None):
    tx = _tx(sender or OWNER, recipient or OTHER, value, tx_type, payload or {})
    tx["nonce"] = nonce
    return _attach_sender_sig(tx, signer_key)


def _grant_tx(**payload_overrides):
    payload = {
        "session_id": "sess-v44",
        "agent_id": "agent-x",
        "agent_address": AGENT,
        "daily_cap": 10**9,
        "ops": ["wallet.execute"],
    }
    payload.update(payload_overrides)
    return _signed("AGENT_SESSION_GRANT", OWNER_KEY, payload)


def _gpu_tx(**payload_overrides):
    payload = {
        "gpu_id": "gpu-v44",
        "miner_id": OWNER,
        "model": "A100",
        "memory_gb": 80,
        "cuda_version": "12.1",
        "region": "eu",
        "capabilities": [],
        "price_per_hour": "1.0",
    }
    payload.update(payload_overrides)
    return _signed("GPU_REGISTER", OWNER_KEY, payload)


def _validate(st, session, tx, tag, version, height=HEIGHT):
    return st.validate_transaction(session, CHAIN, tx, _h(tag, version), block_version=version, block_height=height)


# ---- v44 refuses the audit's poison shapes --------------------------------


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("expires_at_height", INT64_PLUS, "expires_at_height out of range"),
        ("agent_id", LONE_SURROGATE, "agent_id must be UTF-8 encodable"),
    ],
)
def test_v44_grant_poison_refused(tmp_path, field, value, reason):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        overrides = {field: value}
        if field == "expires_at_height":
            pass
        ok, msg = _validate(st, session, _grant_tx(**overrides), ("grant", field), 44)
        assert ok is False, f"v44 accepted {field}={value!r}: {msg}"
        assert reason in msg, msg


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("memory_gb", INT64_PLUS, "memory_gb out of range"),
        ("model", LONE_SURROGATE, "model must be UTF-8 encodable"),
    ],
)
def test_v44_gpu_poison_refused(tmp_path, field, value, reason):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _gpu_tx(**{field: value}), ("gpu", field), 44)
        assert ok is False, f"v44 accepted {field}={value!r}: {msg}"
        assert reason in msg, msg


# ---- pre-rung the same shapes validate clean (replay byte-identical) -------


@pytest.mark.parametrize("field,value", [("expires_at_height", INT64_PLUS), ("agent_id", LONE_SURROGATE)])
def test_v43_grant_poison_still_validates(tmp_path, field, value):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _grant_tx(**{field: value}), ("grant43", field), 43)
        assert ok is True, f"v43 must still accept {field}={value!r} pre-rung: {msg}"


@pytest.mark.parametrize("field,value", [("memory_gb", INT64_PLUS), ("model", LONE_SURROGATE)])
def test_v43_gpu_poison_still_validates(tmp_path, field, value):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _gpu_tx(**{field: value}), ("gpu43", field), 43)
        assert ok is True, f"v43 must still accept {field}={value!r} pre-rung: {msg}"


# ---- boundary shapes at v44 ------------------------------------------------


def test_v44_expiry_int64_max_accepted(tmp_path):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _grant_tx(expires_at_height=INT64_MAX), "exp-max", 44)
        assert ok is True, msg


@pytest.mark.parametrize(
    "value,reason",
    [
        # shapes that pass the pre-rung checks — the v44 strictness is the
        # only thing that refuses them; these pins die if the rung goes inert
        (INT64_PLUS, "expires_at_height out of range"),
        ("12345", "expires_at_height must be an integer"),
        (str(INT64_MAX), "expires_at_height must be an integer"),
    ],
)
def test_v44_expiry_strict_typing(tmp_path, value, reason):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _grant_tx(expires_at_height=value), ("exp-strict", str(value)), 44)
        assert ok is False, f"v44 accepted expires_at_height={value!r}"
        assert reason in msg, msg


@pytest.mark.parametrize("value", [True, 1.5, 0, -5])
def test_v44_expiry_small_coerced_shapes_carry_the_prerung_verdict(tmp_path, value):
    """Ordered verdicts pin: int() coerces bool/float to small ints, which the
    pre-rung future-check refuses before v44 strictness is reached. The exact
    ordering is consensus-visible in the reason string, so pin it: refusal
    stands, the text is the pre-rung one, and any reordering fails loudly."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _grant_tx(expires_at_height=value), ("exp-pre", str(value)), 44)
        assert ok is False, f"v44 accepted expires_at_height={value!r}"
        assert "expires_at_height is not in the future" in msg, msg


@pytest.mark.parametrize("value", [0, 1, INT64_MAX])
def test_v44_memory_int64_range_accepted(tmp_path, value):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _gpu_tx(memory_gb=value), ("mem-ok", value), 44)
        assert ok is True, msg


@pytest.mark.parametrize(
    "value,reason",
    [
        (True, "memory_gb must be an integer"),
        (INT64_PLUS, "memory_gb out of range"),
        (-1, "memory_gb out of range"),
    ],
)
def test_v44_memory_strict_typing(tmp_path, value, reason):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _gpu_tx(memory_gb=value), ("mem-strict", str(value)), 44)
        assert ok is False, f"v44 accepted memory_gb={value!r}"
        assert reason in msg, msg


def test_v43_bool_memory_passes_isinstance_quirk(tmp_path):
    """The pre-rung isinstance check passes bool — pin the exact behavior the
    v44 strict typing closes, so the rung diff is reviewable."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _gpu_tx(memory_gb=True), "bool-mem43", 43)
        assert ok is True, f"v43 isinstance quirk changed: {msg}"


@pytest.mark.parametrize(
    "value,reason",
    [
        (5, "model must be a string"),
        ("x" * 129, "model must be at most 128 chars"),
    ],
)
def test_v44_model_strictness(tmp_path, value, reason):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _gpu_tx(model=value), ("model-strict", len(str(value))), 44)
        assert ok is False, f"v44 accepted model={value!r}"
        assert reason in msg, msg


def test_v44_empty_model_carries_the_prerung_verdict(tmp_path):
    """The pre-rung presence check (``payload must include model``) fires
    before v44 strictness — same ordered-verdicts pin as the expiry shapes."""
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _gpu_tx(model=""), "model-empty", 44)
        assert ok is False
        assert "payload must include model" in msg, msg


@pytest.mark.parametrize(
    "value,reason",
    [
        ("x" * 129, "agent_id must be a string <= 128 chars"),  # pre-rung length verdict fires first — ordered verdicts
        (5, "agent_id must be a string"),
    ],
)
def test_v44_agent_id_strictness(tmp_path, value, reason):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _grant_tx(agent_id=value), ("aid-strict", len(str(value))), 44)
        assert ok is False, f"v44 accepted agent_id={value!r}"
        assert reason in msg, msg


# ---- controls at v44 --------------------------------------------------------


def test_v44_normal_grant_accepted(tmp_path):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _grant_tx(expires_at_height=HEIGHT + 100), "grant-ctl", 44)
        assert ok is True, msg


def test_v44_normal_gpu_register_accepted(tmp_path):
    st = StateTransition()
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        ok, msg = _validate(st, session, _gpu_tx(), "gpu-ctl", 44)
        assert ok is True, msg


# ---- admission-shared verdict threading ------------------------------------


def test_agent_spend_verdict_threads_version(tmp_path):
    """The admission path and the validation path share agent_spend_verdict —
    pin that the version keyword actually reaches the strictness: v44 refuses,
    no-version (pre-rung callers) stays permissive exactly as before."""
    with Session(_engine(tmp_path)) as session:
        _seed(session)
        payload = {
            "session_id": "sess-thread",
            "agent_id": "agent-x",
            "agent_address": AGENT,
            "daily_cap": 10**9,
            "ops": ["wallet.execute"],
            "expires_at_height": INT64_PLUS,
        }
        strict = agent_spend_verdict(session, CHAIN, OWNER, "AGENT_SESSION_GRANT", payload, 0, HEIGHT, block_version=44)
        assert strict is not None and "out of range" in strict
        permissive = agent_spend_verdict(session, CHAIN, OWNER, "AGENT_SESSION_GRANT", payload, 0, HEIGHT)
        assert permissive is None
