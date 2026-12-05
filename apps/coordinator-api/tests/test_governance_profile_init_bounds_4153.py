"""#4153 pins: ``initial_voting_power`` is bounded server-side on profile init.

``POST /v1/governance/profiles`` accepted any float — negative, NaN and
infinite values could seed a governance profile. The request model now
carries the same ``ge=0`` / ``allow_inf_nan=False`` bound as
``VotingPowerRequest``; these pins prove FastAPI rejects the bad shapes
with 422 before the service layer runs.
"""

from __future__ import annotations

import json

import pytest
from aitbc.auth import create_access_token

_ADMIN = {"Authorization": f"Bearer {create_access_token('gov-admin-4153', 'admin')}"}


def _post_profile(client, payload: dict):
    return client.post(
        "/v1/governance/profiles",
        content=json.dumps(payload),
        headers={**_ADMIN, "Content-Type": "application/json"},
    )


@pytest.mark.parametrize("bad_power", [-1.0, -0.5, float("nan"), float("inf"), float("-inf")])
def test_profile_init_rejects_invalid_voting_power(client, bad_power):
    resp = _post_profile(client, {"user_id": f"bad-{bad_power}", "initial_voting_power": bad_power})
    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize("good_power", [0.0, 0.5, 42.5, 1e6])
def test_profile_init_accepts_valid_voting_power(client, db_session, good_power):
    resp = _post_profile(client, {"user_id": f"good-{good_power}", "initial_voting_power": good_power})
    assert resp.status_code == 200, resp.text
    assert resp.json()["voting_power"] == pytest.approx(good_power)
