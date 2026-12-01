"""Router tests for the retired /v1/ml-zk proof endpoints."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

BASE = "/v1/ml-zk"


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/prove/training", {"inputs": {}}),
        ("/prove/modular", {"inputs": {}}),
        ("/verify/training", {"proof": {}, "public_signals": ["1"]}),
        ("/verify/inference", {"proof": {}, "public_signals": ["1"]}),
    ],
)
def test_retired_ml_proof_posts_return_410(client: TestClient, path: str, payload: dict) -> None:
    resp = client.post(BASE + path, json=payload)
    assert resp.status_code == 410
    assert "do not bind" in resp.json()["detail"]


def test_list_ml_circuits_is_empty(client: TestClient) -> None:
    resp = client.get(f"{BASE}/circuits")
    assert resp.status_code == 200
    assert resp.json() == {"circuits": [], "count": 0}
