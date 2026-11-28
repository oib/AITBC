"""#3095: non-finite issued_at must return a refusal tuple, not raise
OverflowError/ValueError out of int() — and the node must not fall back to
the weaker inline validator on an SDK exception."""

import math

import pytest

from aitbc.market.job_request_signature import verify_jobs_request_signature
from aitbc.market.offer_registration import verify_offer_registration

ADDR = "0x" + "11" * 20
CHAIN = "11155111"


@pytest.mark.parametrize("bad", [math.inf, -math.inf, math.nan, 1e300])
def test_jobs_request_refuses_nonfinite_issued_at(bad):
    err, signer = verify_jobs_request_signature(
        ADDR,
        CHAIN,
        bad,
        "/v1/market/jobs",
        "0x" + "ab" * 65,
        expected_chain_id=CHAIN,
        now=1_700_000_000.0,
    )
    assert err is not None
    assert signer is None


@pytest.mark.parametrize("bad", [math.inf, -math.inf, math.nan, 1e300])
def test_offer_registration_refuses_nonfinite_issued_at(bad):
    err, signer = verify_offer_registration(
        {
            "plugin_id": "p",
            "provider_address": ADDR,
            "chain_id": CHAIN,
            "issued_at": bad,
            "signature": "0x" + "ab" * 65,
        },
        CHAIN,
        action="register",
        now=1_700_000_000.0,
    )
    assert err is not None
    assert signer is None


def test_huge_int_still_refused_by_clock_window():
    err, _ = verify_jobs_request_signature(
        ADDR,
        CHAIN,
        10**400,
        "/v1/market/jobs",
        "0x" + "ab" * 65,
        expected_chain_id=CHAIN,
        now=1_700_000_000.0,
    )
    assert err is not None
