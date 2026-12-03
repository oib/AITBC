"""EDGE-UNREGISTER-1/#3926: POST /rpc/edge/deregister reaches status='deactivated'.

The schema modeled ``active, deactivated`` but nothing could write the
latter — register's upsert always flips back to active. The route is a
node-local volatile write like register, under the same
EDGE-REG-CONSENSUS-1/#361 committed-table guard, and must leave
``registered_by`` (first-registrant state) untouched.
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.rpc import gpu_resources as gpu_routes
from aitbc_chain.state.gpu_resources import EdgeNodeRegistration
from fastapi import HTTPException
from sqlmodel import Session, create_engine, select

CHAIN = "edge-deregister-fixture"


def _engine():
    engine = create_engine("sqlite:///:memory:")
    chain_metadata.create_all(engine)
    return engine


def _bind_session_scope(monkeypatch, engine) -> None:
    @contextmanager
    def scope(chain_id: str = ""):
        with Session(engine) as session:
            yield session

    monkeypatch.setattr("aitbc_chain.database.session_scope", scope)


def _pin_next_version(monkeypatch, version: int) -> None:
    monkeypatch.setattr(
        "aitbc_chain.state.state_transition.get_block_version_for_height",
        lambda height: version,
    )


def _seed(engine, node_id: str, chain_id: str = CHAIN, **over) -> None:
    with Session(engine) as session:
        session.add(
            EdgeNodeRegistration(
                chain_id=chain_id,
                node_id=node_id,
                endpoint="https://edge.invalid",
                region="eu-west",
                gpu_count=1,
                total_vram=24,
                capabilities=["inference"],
                registered_by="0x" + "aa" * 20,
                **over,
            )
        )
        session.commit()


def _row(engine, node_id: str = "edge-1", chain_id: str = CHAIN) -> EdgeNodeRegistration | None:
    with Session(engine) as session:
        return session.exec(
            select(EdgeNodeRegistration).where(
                EdgeNodeRegistration.chain_id == chain_id,  # type: ignore[arg-type]
                EdgeNodeRegistration.node_id == node_id,  # type: ignore[arg-type]
            )
        ).first()


def _deregister(node_id: str = "edge-1") -> gpu_routes.EdgeNodeDeregisterRequest:
    return gpu_routes.EdgeNodeDeregisterRequest(node_id=node_id)


@pytest.mark.asyncio
async def test_deregister_flips_status_and_preserves_first_registrant(monkeypatch):
    engine = _engine()
    _bind_session_scope(monkeypatch, engine)
    _pin_next_version(monkeypatch, 15)
    _seed(engine, "edge-1")

    result = gpu_routes.deregister_edge_node(_deregister(), chain_id=CHAIN)

    assert result["status"] == "deactivated"
    assert result["already_deactivated"] is False
    row = _row(engine)
    assert row is not None and row.status == "deactivated"
    # First-registrant state is immutable by design — deregister must not touch it.
    assert row.registered_by == "0x" + "aa" * 20
    assert row.endpoint == "https://edge.invalid"


@pytest.mark.asyncio
async def test_deregister_is_idempotent(monkeypatch):
    engine = _engine()
    _bind_session_scope(monkeypatch, engine)
    _pin_next_version(monkeypatch, 15)
    _seed(engine, "edge-1", status="deactivated")

    result = gpu_routes.deregister_edge_node(_deregister(), chain_id=CHAIN)

    assert result["status"] == "deactivated"
    assert result["already_deactivated"] is True


@pytest.mark.asyncio
async def test_deregister_unknown_node_404(monkeypatch):
    engine = _engine()
    _bind_session_scope(monkeypatch, engine)
    _pin_next_version(monkeypatch, 15)

    with pytest.raises(HTTPException) as exc:
        gpu_routes.deregister_edge_node(_deregister("ghost"), chain_id=CHAIN)

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_deregister_refused_while_table_committed(monkeypatch):
    """Same #361 guard as register: no node-local write while the table is
    inside the committed set for the version the next block will carry."""
    engine = _engine()
    _bind_session_scope(monkeypatch, engine)
    _pin_next_version(monkeypatch, 14)
    _seed(engine, "edge-1")

    with pytest.raises(HTTPException) as exc:
        gpu_routes.deregister_edge_node(_deregister(), chain_id=CHAIN)

    assert exc.value.status_code == 400
    assert "edge_node_registration" in exc.value.detail
    assert "#361" in exc.value.detail
    assert _row(engine).status == "active"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_reregister_after_deregister_flips_back_active(monkeypatch):
    """The documented recovery path: /edge/register upsert re-activates."""
    engine = _engine()
    _bind_session_scope(monkeypatch, engine)
    _pin_next_version(monkeypatch, 15)
    _seed(engine, "edge-1")

    gpu_routes.deregister_edge_node(_deregister(), chain_id=CHAIN)
    gpu_routes.register_edge_node(
        gpu_routes.EdgeNodeRegistrationRequest(
            node_id="edge-1",
            endpoint="https://edge.invalid",
            registered_by="0x" + "bb" * 20,
        ),
        chain_id=CHAIN,
    )

    row = _row(engine)
    assert row is not None and row.status == "active"
    # registered_by still records the FIRST registrant — the re-register
    # payload's different address must not overwrite it.
    assert row.registered_by == "0x" + "aa" * 20
