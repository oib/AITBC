"""Pins for AUDIT-EXCHANGE-REGISTRY-SEED-INSERT-OR-IGNORE-SKIPS-ROTATED-ADDRESS-1 (#3237).

``_seed_node_registry`` ran ``INSERT OR IGNORE`` against the UNIQUE label:
when ``DEFAULT_WALLETS`` rotated a fleet address, the new address was
silently never seeded — the label kept the stale address, the rotated node
could not register (registration requires the seeded address+label), and
init logged nothing.

Pins:

- a still-'seeded' row whose address differs is UPDATED to the fleet
  address (the claim was never exercised, so it follows the rotation),
- a 'registered' row with a different address is left untouched and a
  warning is logged (live identity — operator decision),
- a fresh DB still seeds every DEFAULT_WALLETS label,
- the rotated address colliding with another label's row is skipped with
  a warning rather than crashing the seed.
"""

import sqlite3

import pytest

from apps.exchange.simple_exchange.db import _seed_node_registry
from cli.aitbc_cli.commands.eth import DEFAULT_WALLETS

_SCHEMA = """
CREATE TABLE node_registry (
    address TEXT PRIMARY KEY,
    label TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'seeded' CHECK(status IN ('seeded', 'registered', 'suspended')),
    registered_tx TEXT,
    registered_at TIMESTAMP,
    eth_address TEXT,
    eth_address_set_at TIMESTAMP
)
"""


@pytest.fixture
def registry_db(tmp_path):
    path = tmp_path / "registry.db"
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    conn.commit()
    yield conn
    conn.close()


def _rows(conn):
    return {r[1]: (r[0], r[2]) for r in conn.execute("SELECT address, label, status FROM node_registry")}


def test_fresh_db_seeds_all_labels(registry_db):
    seeded = _seed_node_registry(registry_db.cursor())
    registry_db.commit()
    rows = _rows(registry_db)
    assert seeded == len(DEFAULT_WALLETS)
    for label, address in DEFAULT_WALLETS:
        assert rows[label] == (address, "seeded")


def test_stale_seeded_row_follows_rotation(registry_db, caplog):
    label, new_address = DEFAULT_WALLETS[0]
    stale = "0x" + "11" * 20
    registry_db.execute("INSERT INTO node_registry (address, label, status) VALUES (?, ?, 'seeded')", (stale, label))
    registry_db.commit()

    with caplog.at_level("INFO"):
        _seed_node_registry(registry_db.cursor())
    registry_db.commit()

    rows = _rows(registry_db)
    assert rows[label] == (new_address, "seeded")
    assert stale not in {a for a, _ in rows.values()}
    assert any("reseeded" in r.message for r in caplog.records)


def test_registered_row_is_left_for_operator(registry_db, caplog):
    label, fleet_address = DEFAULT_WALLETS[1]
    live_address = "0x" + "22" * 20
    registry_db.execute(
        "INSERT INTO node_registry (address, label, status, registered_tx) VALUES (?, ?, 'registered', '0xclaim')",
        (live_address, label),
    )
    registry_db.commit()

    with caplog.at_level("WARNING"):
        _seed_node_registry(registry_db.cursor())
    registry_db.commit()

    rows = _rows(registry_db)
    # The live registration wins — the fleet table does not overwrite it.
    assert rows[label] == (live_address, "registered")
    assert any("left unchanged" in r.message for r in caplog.records)


def test_suspended_row_is_left_for_operator(registry_db):
    label, _ = DEFAULT_WALLETS[2]
    suspended_address = "0x" + "33" * 20
    registry_db.execute(
        "INSERT INTO node_registry (address, label, status) VALUES (?, ?, 'suspended')",
        (suspended_address, label),
    )
    registry_db.commit()
    _seed_node_registry(registry_db.cursor())
    registry_db.commit()
    rows = _rows(registry_db)
    assert rows[label] == (suspended_address, "suspended")


def test_address_clash_on_another_label_is_skipped(registry_db, caplog):
    """The rotated-in address already sits on a DIFFERENT label's row —
    updating would violate the address PK; skip + warn instead."""
    label, new_address = DEFAULT_WALLETS[3]
    other_label = "other-" + label
    registry_db.execute(
        "INSERT INTO node_registry (address, label, status) VALUES (?, ?, 'seeded')",
        ("0x" + "44" * 20, label),
    )
    registry_db.execute(
        "INSERT INTO node_registry (address, label, status) VALUES (?, ?, 'seeded')",
        (new_address, other_label),
    )
    registry_db.commit()

    with caplog.at_level("WARNING"):
        _seed_node_registry(registry_db.cursor())
    registry_db.commit()

    rows = _rows(registry_db)
    # The clashing label keeps its stale address; the occupying row is intact.
    assert rows[label] == ("0x" + "44" * 20, "seeded")
    assert rows[other_label] == (new_address, "seeded")
    assert any("already row label" in r.message for r in caplog.records)
