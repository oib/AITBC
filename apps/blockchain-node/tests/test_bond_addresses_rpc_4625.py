"""#4625: GET /rpc/bond/addresses exposes the node's bond escrow/burn addresses.

``BOND_ESCROW_ADDRESS`` is chain env config that was never exposed over RPC —
operators computed ``keccak("aitbc.bond.escrow")`` by hand to run
``aitbc bond lock-onchain``. The endpoint returns the same constants block
apply enforces, so the CLI can resolve ``--escrow-address`` itself.
"""

from __future__ import annotations

import pytest
from aitbc_chain.app import create_app
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    with TestClient(create_app()) as c:
        yield c


def test_bond_addresses_returns_escrow_and_burn(client: TestClient) -> None:
    from aitbc_chain.state.state_transition import _BOND_BURN_ADDRESS, _BOND_ESCROW_ADDRESS

    response = client.get("/rpc/bond/addresses")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["bond_escrow_address"] == _BOND_ESCROW_ADDRESS
    assert body["bond_burn_address"] == _BOND_BURN_ADDRESS


def test_bond_addresses_reads_live_constants(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The handler reports the facade constants as they stand at call time —
    a node started with ``BOND_ESCROW_ADDRESS`` set serves that override."""
    from aitbc_chain.state import state_transition

    monkeypatch.setattr(state_transition, "_BOND_ESCROW_ADDRESS", "0x" + "cd" * 20)
    monkeypatch.setattr(state_transition, "_BOND_BURN_ADDRESS", "0x" + "ef" * 20)

    body = client.get("/rpc/bond/addresses").json()

    assert body["bond_escrow_address"] == "0x" + "cd" * 20
    assert body["bond_burn_address"] == "0x" + "ef" * 20


def test_bond_id_route_still_serves(client: TestClient) -> None:
    """The literal /addresses route must not break /{bond_id} lookups."""
    response = client.get("/rpc/bond/definitely-not-a-real-bond-id")
    assert response.status_code == 404
