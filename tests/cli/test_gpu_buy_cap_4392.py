"""#4392 pins: ``market gpu buy --max-ait`` must actually bind the spend.

Before the fix the CLI sent ``buyer_max_amount`` in the purchase payload but
``GPUBuyRequest`` had no such field, so pydantic dropped it and the cap never
reached the server. The EVM rail additionally approved ``price + platformFee``
for whatever agreement id was presented, with no check that the agreement was
bound to the quote being bought. These pins cover:

- ``_buy_native`` refuses to sign a lock above ``--max-ait``.
- ``_verify_evm_agreement_binding`` refuses a digest mismatch, a charge
  mismatch, and an over-cap agreement before any approve is submitted.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from aitbc_cli.commands.market import gpu as gpu_cmd
from aitbc_cli.commands.market.gpu import _verify_evm_agreement_binding

SCALE = 10**18
DIGEST_HEX = "ab" * 32


def _parsed():
    return SimpleNamespace(
        settlement_unit_scale=SCALE,
        provider="0xprovider",
        quote_id="quote_1",
        settlement_route=SimpleNamespace(value="native"),
        settlement_asset="AIT",
        digest_sha256=lambda: SimpleNamespace(hex=lambda: DIGEST_HEX),
    )


def _evm(agreement_digest: str | None = None, decimals: int = 18):
    return SimpleNamespace(
        agreement_quote_digest=lambda _agreement_id: (
            "0x" + DIGEST_HEX if agreement_digest is None else agreement_digest
        ),
        get_token_decimals=lambda: decimals,
    )


class TestBuyNativeMaxAit:
    def test_refuses_lock_above_max_ait(self):
        """A charge above --max-ait exits before signing or submitting."""
        breakdown = {"buyer_charge_units": 2 * SCALE}  # 2.0 AIT
        with (
            patch.object(gpu_cmd, "_blockchain_rpc_url", return_value="http://rpc"),
            patch("aitbc_cli.utils.escrow.get_node_wallet", return_value="0xnode"),
            patch.object(gpu_cmd, "parse_quote", return_value=_parsed()),
            patch.object(gpu_cmd, "create_signed_escrow_lock") as sign_mock,
            pytest.raises(SystemExit) as exc,
        ):
            gpu_cmd._buy_native(
                None,
                buyer_id="client1",
                gpu_id="gpu_1",
                job_id="job_1",
                duration_hours=1.0,
                quote_dict={},
                buyer_address="0xbuyer",
                private_key="0xkey",
                max_ait=Decimal("1"),
                yes=True,
                json_output=False,
                breakdown=breakdown,
                chain_id=1,
            )
        assert exc.value.code == 1
        sign_mock.assert_not_called()

    def test_allows_lock_at_or_below_max_ait_reaches_signing(self):
        """A charge within --max-ait proceeds to the signing step (which is
        stubbed to fail loudly if reached with the wrong amount)."""
        breakdown = {"buyer_charge_units": SCALE // 2}  # 0.5 AIT
        with (
            patch.object(gpu_cmd, "_blockchain_rpc_url", return_value="http://rpc"),
            patch("aitbc_cli.utils.escrow.get_node_wallet", return_value="0xnode"),
            patch.object(gpu_cmd, "parse_quote", return_value=_parsed()),
            patch.object(
                gpu_cmd,
                "create_signed_escrow_lock",
                side_effect=RuntimeError("reached signing"),
            ) as sign_mock,
            pytest.raises(RuntimeError, match="reached signing"),
        ):
            gpu_cmd._buy_native(
                None,
                buyer_id="client1",
                gpu_id="gpu_1",
                job_id="job_1",
                duration_hours=1.0,
                quote_dict={},
                buyer_address="0xbuyer",
                private_key="0xkey",
                max_ait=Decimal("1"),
                yes=True,
                json_output=False,
                breakdown=breakdown,
                chain_id=1,
            )
        sign_mock.assert_called_once()
        assert sign_mock.call_args.kwargs["amount_ait"] == Decimal("0.5")


class TestVerifyEvmAgreementBinding:
    """The agreement must be bound to THIS quote before funds are approved."""

    def _call(self, evm, agreement, breakdown=None, max_ait=None):
        return _verify_evm_agreement_binding(
            evm,
            agreement,
            7,
            _parsed(),
            breakdown or {"buyer_charge_units": 3 * SCALE},
            max_ait,
        )

    def test_accepts_bound_agreement_at_quote_charge(self):
        # agreement[4]=price, agreement[7]=platformFee → total = 3 AIT
        agreement = [None] * 10
        agreement[4] = 2 * SCALE
        agreement[7] = SCALE
        self._call(_evm(), agreement)  # no SystemExit

    def test_rejects_digest_mismatch(self):
        agreement = [None] * 10
        agreement[4] = 2 * SCALE
        agreement[7] = SCALE
        with pytest.raises(SystemExit) as exc:
            self._call(_evm(agreement_digest="0x" + "cd" * 32), agreement)
        assert exc.value.code == 1

    def test_rejects_total_mismatch(self):
        agreement = [None] * 10
        agreement[4] = 5 * SCALE  # priced above the quote's buyer charge
        agreement[7] = SCALE
        with pytest.raises(SystemExit) as exc:
            self._call(_evm(), agreement)
        assert exc.value.code == 1

    def test_rejects_agreement_above_max_ait(self):
        agreement = [None] * 10
        agreement[4] = 2 * SCALE
        agreement[7] = SCALE  # total 3 AIT == charge, but cap is 1 AIT
        with pytest.raises(SystemExit) as exc:
            self._call(_evm(), agreement, max_ait=Decimal("1"))
        assert exc.value.code == 1

    def test_accepts_agreement_within_max_ait(self):
        agreement = [None] * 10
        agreement[4] = 2 * SCALE
        agreement[7] = SCALE
        self._call(_evm(), agreement, max_ait=Decimal("3"))  # no SystemExit
