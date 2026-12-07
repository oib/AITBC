"""Shop-access credential pins for ``ai submit --type transcribe`` (#2316, #2321).

The miner's whisper call is gated by per-job tokens the market service
issues; the buyer-side CLI is the only party holding the user-tier key
that mints them. ``_attach_shop_access`` must embed the credential triple
in the coordinator job payload for *paid* transcribe submits — and must
not fire for job types that never reach a gated shop, nor for unpaid
submits whose jobs are still dispatchable (#2321).
"""

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

os.environ["AITBC_SKIP_ENV_FILES"] = "1"

from aitbc_cli.core.main import cli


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


def _invoke_transcribe(**extra):
    args = [
        "--api-key",
        "test-token",
        "ai",
        "submit",
        "--type",
        "transcribe",
        "--input",
        "https://example.com/audio.mp3",
        "--model",
        "base",
        "--coordinator-url",
        "http://127.0.0.1:8203",
    ]
    for flag, value in extra.items():
        args += [flag, str(value)]
    return CliRunner().invoke(cli, args)


_PAID_ARGS = {"--payment": "1.5", "--provider-address": "0x" + "11" * 20}


@pytest.mark.unit
def test_transcribe_submit_embeds_shop_access_triple(mock_config, mock_http_client):
    with patch(
        "aitbc_cli.commands.market.jobs._register_paid_market_job",
        return_value=("ak_testkey123", "as_testsecret456"),
    ) as mock_register:
        result = _invoke_transcribe(**_PAID_ARGS)

    assert result.exit_code == 0, result.output
    payload = mock_http_client["post"][0][2]["json"]["payload"]
    assert payload["type"] == "transcribe"
    # #2322: the CLI mints the creds itself (they must be in the payload
    # before submit); the market job row is registered afterwards.
    access_key = payload["access_key"]
    access_secret = payload["access_secret"]
    assert access_key and access_secret
    market_job_id = payload["market_job_id"]
    assert market_job_id.startswith("ai_job_")
    # The market job id is a token record, never the coordinator job id —
    # an alias would let pin-confirm resolve the coordinator escrow; the
    # real escrow key travels as escrow_job_id instead.
    assert market_job_id != "coord-job-1"
    assert mock_register.call_args.args[1] == market_job_id
    assert mock_register.call_args.args[5] == "whisper"
    assert mock_register.call_args.kwargs["access_key"] == access_key
    assert mock_register.call_args.kwargs["access_secret"] == access_secret
    assert mock_register.call_args.kwargs["escrow_job_id"] == "coord-job-1"


@pytest.mark.unit
def test_offer_bound_transcribe_submit_embeds_shop_access(mock_config, mock_http_client):
    """An --offer-id submit is priced from the offer quote server-side, so
    it is paid even without --payment and must still mint the token."""
    with patch(
        "aitbc_cli.commands.market.jobs._register_paid_market_job",
        return_value=("ak_testkey123", "as_testsecret456"),
    ) as mock_register:
        result = _invoke_transcribe(**{"--offer-id": "offer-1"})

    assert result.exit_code == 0, result.output
    mock_register.assert_called_once()
    payload = mock_http_client["post"][0][2]["json"]["payload"]
    # #2322: creds are minted locally pre-submit; the mock's return value is
    # not embedded — registration is deferred and carries them by kwargs.
    assert payload["access_key"]
    assert payload["access_secret"]
    assert payload["access_key"] != "ak_testkey123"


@pytest.mark.unit
def test_unpaid_transcribe_submit_mints_no_shop_access(mock_config, mock_http_client):
    """#2321: an unpaid transcribe job is dispatchable — minting a shop token
    for it would hand a free job a valid credential for the gated endpoint."""
    with patch("aitbc_cli.commands.market.jobs._register_paid_market_job") as mock_register:
        result = _invoke_transcribe()

    assert result.exit_code == 0, result.output
    mock_register.assert_not_called()
    payload = mock_http_client["post"][0][2]["json"]["payload"]
    assert payload["type"] == "transcribe"
    assert "access_key" not in payload
    assert "access_secret" not in payload
    assert "market_job_id" not in payload


@pytest.mark.unit
def test_transcribe_submit_without_registration_aborts_before_escrow(mock_config, mock_http_client):
    """#4450 supersedes the #2321 degrade: a paid gated submit whose market
    registration fails gets NO escrow — the token can never verify, so the
    job would 403 at the shop with funds locked. The coordinator job is
    already accepted; it expires unpaid instead. Creds are still embedded
    pre-submit (#2322) — the payload assertion stays meaningful.
    """
    with patch(
        "aitbc_cli.commands.market.jobs._register_paid_market_job",
        return_value=None,
    ):
        result = _invoke_transcribe(**_PAID_ARGS)

    assert result.exit_code != 0, result.output
    payload = mock_http_client["post"][0][2]["json"]["payload"]
    assert payload["access_key"]
    assert payload["market_job_id"]


@pytest.mark.unit
def test_inference_submit_does_not_mint_shop_access(mock_config, mock_http_client):
    with patch("aitbc_cli.commands.market.jobs._register_paid_market_job") as mock_register:
        result = CliRunner().invoke(
            cli,
            [
                "--api-key",
                "test-token",
                "ai",
                "submit",
                "--type",
                "inference",
                "--prompt",
                "hi",
                "--coordinator-url",
                "http://127.0.0.1:8203",
            ],
        )

    assert result.exit_code == 0, result.output
    mock_register.assert_not_called()
    payload = mock_http_client["post"][0][2]["json"]["payload"]
    assert "access_key" not in payload


@pytest.mark.unit
def test_paid_transcribe_registers_with_resolved_offer(mock_config, mock_http_client):
    """#4450: the shop token must name the provider's whisper offer — verify
    answers provider_address/service_type/model from the offer's service
    row, so an offerless registration mints a token the gate 403s."""
    from unittest.mock import MagicMock

    offer = {
        "service_type": "whisper",
        "model": "base",
        "offer_id": "sw_offer_whisper",
        "plugin_id": "whisper-base",
        "provider_address": "0x" + "11" * 20,
        "status": "active",
    }
    fake_market = MagicMock()
    fake_market.get.return_value = {"offers": [offer]}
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
    assert offer_arg["offer_id"] == "sw_offer_whisper"
    assert offer_arg["plugin_id"] == "whisper-base"
    assert offer_arg["model"] == "base"


@pytest.mark.unit
def test_offer_bound_transcribe_registers_named_offer(mock_config, mock_http_client):
    """#4450: an --offer-id submit resolves THAT offer for the token, not a
    provider-listing guess."""
    from unittest.mock import MagicMock

    offer = {
        "service_type": "whisper",
        "model": "large-v3",
        "offer_id": "sw_offer_named",
        "plugin_id": "whisper-large-v3",
        "provider_address": "0x" + "22" * 20,
        "status": "active",
    }
    fake_market = MagicMock()
    fake_market.get.return_value = {"offers": [offer]}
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
        result = _invoke_transcribe(**{"--offer-id": "sw_offer_named"})

    assert result.exit_code == 0, result.output
    offer_arg = mock_register.call_args.args[2]
    assert offer_arg["offer_id"] == "sw_offer_named"
    assert offer_arg["plugin_id"] == "whisper-large-v3"
    assert offer_arg["model"] == "large-v3"


@pytest.mark.unit
def test_paid_transcribe_without_matching_offer_registers_offerless(mock_config, mock_http_client):
    """#4450: no matching provider offer -> the registration carries no
    offer and the market's 422 is the honest refusal (degraded token)."""
    from unittest.mock import MagicMock

    fake_market = MagicMock()
    fake_market.get.return_value = {"offers": []}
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
