"""#4464 pins — _provider_listing_offer must only return the provider's OWN offers.

AUDIT-LAND-SHOP-OFFER-FALLBACK-PICKS-FOREIGN-PROVIDER-1: the #4450 fallback
kept every service_type-matching listing as a candidate, so when the chosen
provider listed nothing the token named a FOREIGN provider's offer — the
escrow still locked to the chosen provider and its gate 403'd after the
lock. The resolver now passes ``provider=`` to the listing and keeps only
exact canonical provider_address / node_id matches (``{}`` otherwise, so
the market's 422 aborts before the lock).
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

os.environ["AITBC_SKIP_ENV_FILES"] = "1"

from aitbc_cli.commands.market.jobs import _provider_listing_offer

PROVIDER = "0x" + "11" * 20
FOREIGN = "0x" + "22" * 20


def _offer(provider_address: str, *, node_id: str = "", model: str = "base", offer_id: str = "off") -> dict:
    return {
        "service_type": "whisper",
        "model": model,
        "offer_id": offer_id,
        "plugin_id": f"whisper-{model}",
        "provider_address": provider_address,
        "node_id": node_id,
        "status": "active",
    }


def _client(offers: list[dict], recorded: list[dict] | None = None):
    client = MagicMock()

    def _get(path, params=None):
        if recorded is not None:
            recorded.append({"path": path, "params": dict(params or {})})
        # Mirror the real endpoint's #2553 filter: case-sensitive substring
        # on provider_address, exact on node_id.
        prov = (params or {}).get("provider")
        if prov:
            return {
                "offers": [
                    o
                    for o in offers
                    if o.get("node_id") == prov or prov in str(o.get("provider_address") or "")
                ]
            }
        return {"offers": offers}

    client.get.side_effect = _get
    return client


def test_foreign_only_listings_resolve_to_nothing() -> None:
    """The audit case: chosen provider lists nothing -> {} so the market 422s."""
    client = _client([_offer(FOREIGN, offer_id="foreign-1"), _offer(FOREIGN, model="large", offer_id="foreign-2")])
    assert _provider_listing_offer(client, PROVIDER, "whisper", "base") == {}


def test_own_listing_wins_over_foreign() -> None:
    offers = [_offer(FOREIGN, offer_id="foreign"), _offer(PROVIDER, model="large", offer_id="own-large"), _offer(PROVIDER, offer_id="own-base")]
    result = _provider_listing_offer(_client(offers), PROVIDER, "whisper", "base")
    assert result["offer_id"] == "own-base"


def test_provider_param_is_sent_to_the_listing() -> None:
    recorded: list[dict] = []
    _provider_listing_offer(_client([_offer(PROVIDER)], recorded), PROVIDER, "whisper", "base")
    assert recorded[0]["params"].get("provider"), "provider= must reach GET /v1/market/offer"


def test_case_difference_still_matches() -> None:
    """Row stores lowercase, caller passes EIP-55 — the provider= param is
    checksummed so the case-sensitive server filter misses; the unfiltered
    retry + client canonical match must still pick the provider's own row."""
    checksummed = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
    offer = _offer(checksummed.lower(), offer_id="own")
    recorded: list[dict] = []
    result = _provider_listing_offer(_client([offer], recorded), checksummed, "whisper", "base")
    assert result["offer_id"] == "own"
    assert len(recorded) == 2, "expected provider= miss then unfiltered retry"


def test_node_id_exact_match_counts() -> None:
    """A provider identified by node_id (non-address) still matches exactly."""
    nid = "abc123node"
    offer = _offer(FOREIGN, node_id=nid, offer_id="own-nid")
    result = _provider_listing_offer(_client([offer]), nid, "whisper", "base")
    assert result["offer_id"] == "own-nid"


def test_substring_near_miss_does_not_match() -> None:
    """provider_address containing the provider string is NOT a match —
    the old `provider in op` substring leg admitted foreign rows."""
    near = "0x" + "11" * 19 + "ff"  # shares a long prefix, different address
    offer = _offer(near, offer_id="near-miss")
    result = _provider_listing_offer(_client([offer]), PROVIDER, "whisper", "base")
    assert result == {}


@pytest.fixture
def mock_config(monkeypatch):
    monkeypatch.setenv("CHAIN_ID", "ait-testchain.local")
    monkeypatch.setattr("aitbc_cli.commands.ai.get_buyer_nonce", lambda *a, **k: 0)
    config = SimpleNamespace(
        coordinator_api_url="http://127.0.0.1:8203",
        blockchain_rpc_url="http://127.0.0.1:8202",
        chain_id="ait-testchain.local",
    )
    monkeypatch.setattr("aitbc_cli.commands.ai.get_config", lambda: config)
    return config


@pytest.fixture
def mock_http_client(monkeypatch):
    calls = {"post": []}

    class FakeClient:
        def __init__(self, base_url=None, timeout=10, headers=None, **kwargs):
            self.base_url = base_url or "http://127.0.0.1:8203"

        def post(self, path, **kwargs):
            calls["post"].append((self.base_url, path, kwargs))
            return {"job_id": "coord-job-1", "payment_id": "pay-1"}

        def get(self, path, **kwargs):
            return {}

    monkeypatch.setattr("aitbc_cli.commands.ai.AITBCHTTPClient", FakeClient)
    return calls


@pytest.mark.unit
def test_paid_transcribe_foreign_offer_registers_offerless(mock_config, mock_http_client):
    """End-to-end (#4450 harness): foreign listings present but none for the
    chosen provider -> registration carries no offer -> market 422 path."""
    from tests.cli.test_ai_submit_shop_access_2316 import _PAID_ARGS, _invoke_transcribe

    foreign = _offer(FOREIGN, offer_id="foreign-1")
    fake_market = MagicMock()
    fake_market.get.return_value = {"offers": [foreign]}
    with (
        patch(
            "aitbc_cli.commands.market.jobs._register_paid_market_job",
            return_value=("ak", "sec"),
        ) as mock_register,
        patch("aitbc_cli.commands.market.jobs.AITBCHTTPClient", return_value=fake_market),
        patch(
            "aitbc_cli.commands.market.jobs.get_config",
            return_value=SimpleNamespace(hub_discovery_url="http://hub.local"),
        ),
    ):
        result = _invoke_transcribe(**_PAID_ARGS)

    assert result.exit_code == 0, result.output
    offer_arg = mock_register.call_args.args[2]
    assert offer_arg.get("offer_id", "") == ""
