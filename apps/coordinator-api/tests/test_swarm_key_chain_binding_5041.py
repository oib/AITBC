"""Pin: swarm-key serving must bind each island to its configured chain (#5041).

The /v1/ipfs/island/swarm-key request body carries a caller-chosen chain_id
and the service reads payment proof from whichever chain database that names
— nothing binds the island to the chain its subscriptions live on. On a
multi-chain hub a member of a cheap chain's island can present that chain's
proof to collect another island's swarm key. The fix: operator-configured
island->chain bindings (ISLAND_IPFS_CHAIN_BINDINGS); serving refuses unknown
islands, mismatched chains, and — fail-closed — runs unconfigured.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from coordinator_api.contexts.ipfs.services import island_ipfs_access as svc
from aitbc.crypto.signature_recovery import canonical_address

CHAIN_REAL = "chain-main"
CHAIN_CHEAP = "chain-cheap"
ISLAND = "island-a"
MEMBER = "0x" + "ab" * 20


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two chains, a valid subscription ONLY on the cheap one, and a swarm key."""
    monkeypatch.setenv("AITBC_DATA_DIR", str(tmp_path))
    for chain, height, with_sub in ((CHAIN_REAL, 100, False), (CHAIN_CHEAP, 100, True)):
        db_dir = tmp_path / chain
        db_dir.mkdir(parents=True)
        with sqlite3.connect(str(db_dir / "chain.db")) as conn:
            conn.execute("CREATE TABLE block (chain_id TEXT, height INTEGER)")
            conn.execute(
                "CREATE TABLE ipfs_subscription (chain_id TEXT, island_id TEXT, member_address TEXT,"
                " expires_at_block INTEGER, quota_bytes INTEGER, used_bytes INTEGER)"
            )
            conn.execute("INSERT INTO block VALUES (?, ?)", (chain, height))
            if with_sub:
                conn.execute(
                    "INSERT INTO ipfs_subscription VALUES (?, ?, ?, ?, ?, ?)",
                    (chain, ISLAND, canonical_address(MEMBER), 200, 1000, 100),
                )
            conn.commit()
    key_dir = tmp_path / "ipfs-island" / ISLAND
    key_dir.mkdir(parents=True)
    (key_dir / "swarm.key").write_text("victim-swarm-key")
    return tmp_path


def _request(monkeypatch: pytest.MonkeyPatch, chain_id: str) -> dict:
    monkeypatch.setattr(svc, "verify_member_signature", lambda *a: True)
    monkeypatch.setattr(svc, "_consume_swarm_nonce", lambda *a: True)
    return svc.get_member_swarm_key(
        chain_id=chain_id,
        island_id=ISLAND,
        member_address=MEMBER,
        nonce="n",
        signature="s",
    )


def _grant_real_chain_sub(env: Path) -> None:
    with sqlite3.connect(str(env / CHAIN_REAL / "chain.db")) as conn:
        conn.execute(
            "INSERT INTO ipfs_subscription VALUES (?, ?, ?, ?, ?, ?)",
            (CHAIN_REAL, ISLAND, canonical_address(MEMBER), 200, 1000, 100),
        )
        conn.commit()


class TestChainBinding:
    def test_substituted_chain_proof_serves_key(self, env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """ATTACK: no subscription on the island's real chain — but the caller
        picks the cheap chain whose rows prove payment, and the key is served."""
        monkeypatch.setenv("ISLAND_IPFS_CHAIN_BINDINGS", f"{ISLAND}:{CHAIN_REAL}")
        with pytest.raises(PermissionError):
            _request(monkeypatch, CHAIN_CHEAP)

    def test_unconfigured_island_refused(self, env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """ATTACK surface: an island with no configured binding must not serve."""
        _grant_real_chain_sub(env)
        monkeypatch.setenv("ISLAND_IPFS_CHAIN_BINDINGS", f"other-island:{CHAIN_REAL}")
        with pytest.raises(PermissionError):
            _request(monkeypatch, CHAIN_REAL)

    def test_empty_bindings_fail_closed(self, env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """ATTACK surface: unconfigured deployment must fail closed, not open."""
        _grant_real_chain_sub(env)
        monkeypatch.delenv("ISLAND_IPFS_CHAIN_BINDINGS", raising=False)
        with pytest.raises(PermissionError):
            _request(monkeypatch, CHAIN_REAL)

    def test_bound_chain_serves_honest_member(self, env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """CONTROL: correct chain + valid subscription on it still serves."""
        _grant_real_chain_sub(env)
        monkeypatch.setenv("ISLAND_IPFS_CHAIN_BINDINGS", f"{ISLAND}:{CHAIN_REAL}")
        result = _request(monkeypatch, CHAIN_REAL)
        assert result["swarm_key"] == "victim-swarm-key"

    def test_malformed_binding_entries_ignored(self, env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """CONTROL: malformed config entries are skipped, valid ones still bind."""
        _grant_real_chain_sub(env)
        monkeypatch.setenv("ISLAND_IPFS_CHAIN_BINDINGS", f"garbage,:{CHAIN_REAL},{ISLAND}:,{ISLAND}:{CHAIN_REAL},,")
        result = _request(monkeypatch, CHAIN_REAL)
        assert result["swarm_key"] == "victim-swarm-key"
