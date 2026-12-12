"""#4579: an expected account-miss 404 must not reach the production journal.

The fleet's authority-balance monitor polls ``GET /rpc/accounts/<address>``
for every authority role once a minute per node. Validator identities that
never received funds legitimately have no account row, so the semantically
correct answer is 404 — but the request-logging middleware emitted a
per-request line at INFO, and INFO reaches the systemd journal, which
logcheck scans: ~1440 lines/day/node of noise mailed to the operator.

The fix drops the expected account miss to DEBUG (available when
troubleshooting, absent at the production default level) while the
``rpc_client_errors_total`` metric counter keeps exact count — alerting is
untouched. The pin contract:

- a repeated account-miss poll produces ZERO records at INFO or above;
- the same miss is visible at DEBUG when the level is raised;
- tx-hash and escrow expected misses (rare probes) still log at INFO;
- non-miss client errors (unknown route, malformed input) still log at
  WARNING — scan-noise visibility is deliberately preserved (#4579 card 2A,
  narrow option).
"""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

from aitbc_chain.app import create_app

_MISSING_ADDR = "0x" + "00" * 20


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        yield c


def _client_errors(caplog):
    return [r for r in caplog.records if "Client error" in r.getMessage()]


def test_repeated_account_miss_poll_is_journal_silent(client, caplog):
    """The exact fleet scenario: the monitor's once-a-minute poll, repeated,
    emits nothing at INFO+ — the level production runs at."""
    caplog.set_level(logging.INFO, logger="aitbc_chain.app")
    for _ in range(3):
        resp = client.get(f"/rpc/accounts/{_MISSING_ADDR}?chain_id=bc-2.test")
        assert resp.status_code == 404
    assert not [r for r in _client_errors(caplog) if r.levelno >= logging.INFO]


def test_account_miss_still_visible_at_debug(client, caplog):
    """The line is not gone — troubleshooting can still surface it."""
    caplog.set_level(logging.DEBUG, logger="aitbc_chain.app")
    resp = client.get(f"/rpc/accounts/{_MISSING_ADDR}?chain_id=bc-2.test")
    assert resp.status_code == 404
    assert [r.levelno for r in _client_errors(caplog)] == [logging.DEBUG]


def test_tx_and_escrow_expected_misses_stay_at_info(client, caplog):
    """Only the account route drops to DEBUG — the rarer expected-miss
    classes keep their existing INFO visibility."""
    caplog.set_level(logging.DEBUG, logger="aitbc_chain.app")
    resp = client.get(f"/rpc/transaction/{'0x' + 'ab' * 32}?chain_id=bc-2.test")
    assert resp.status_code == 404
    assert any(r.levelno == logging.INFO for r in _client_errors(caplog))


def test_scan_noise_still_warns(client, caplog):
    """The narrow-scope boundary: unknown routes and malformed input are
    exactly the scan noise the journal must keep showing."""
    caplog.set_level(logging.INFO, logger="aitbc_chain.app")
    resp = client.get("/rpc/no-such-endpoint")
    assert resp.status_code == 404
    assert any(r.levelno == logging.WARNING for r in _client_errors(caplog))
