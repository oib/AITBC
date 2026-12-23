"""#5131 AUDIT-BN-V35-PIN-NODE-ONLY-1 pins.

The defect: rung heights (STATE_TRANSITION_V*_HEIGHT) were pinned across
service-specific env files — v35 (and v32) sat only in
``aitbc-blockchain-node.env`` — while the pydantic resolution path and most
systemd units read only ``/etc/aitbc/blockchain.env``. Resync tools and the
RPC therefore resolved post-rung heights under pre-rung rules; an import or
bulk-sync over a claim-carrying block writes divergent state and the host
splits off the island.

The structural fix has two halves (the fleet half — v32/v35 copied into
blockchain.env on every host — is ops, verified in the evidence):

1. one canonical home: rung heights live in ``blockchain.env`` only;
2. a startup consistency check: when ChainSettings loads, any
   STATE_TRANSITION key in a sibling env file that is missing from — or
   diverges from — the canonical file produces a loud structured warning,
   so the next wrong-file pin is noticed at the next service start instead
   of never.
"""

from __future__ import annotations

import logging

import pytest


def write(path, lines):
    path.write_text("\n".join(lines) + "\n")


@pytest.fixture
def env_tree(tmp_path):
    """A scratch /etc/aitbc-shaped tree: canonical blockchain.env plus siblings."""
    etc = tmp_path / "aitbc"
    etc.mkdir()
    return etc


def run_check(etc, caplog):
    """Invoke the check directly against the scratch tree."""
    from aitbc_chain.config_env import warn_scattered_rung_heights

    with caplog.at_level(logging.WARNING):
        warn_scattered_rung_heights(str(etc / "blockchain.env"))
    return [r.getMessage() for r in caplog.records]


class TestScatterDetection:
    def test_rung_missing_from_canonical_warns(self, env_tree, caplog):
        """The v35 failure mode exactly: the key sits in the node-service file
        and the canonical file does not carry it."""
        write(env_tree / "blockchain.env", ["STATE_TRANSITION_V33_HEIGHT=46110"])
        write(env_tree / "aitbc-blockchain-node.env", ["STATE_TRANSITION_V35_HEIGHT=69000"])
        warnings = run_check(env_tree, caplog)
        assert any("V35" in w for w in warnings), "the scattered key must be named"
        assert any("blockchain.env" in w for w in warnings), "the canonical home must be named as the remediation"

    def test_divergent_values_warn(self, env_tree, caplog):
        """Same key, different heights — the split-brain shape."""
        write(env_tree / "blockchain.env", ["STATE_TRANSITION_V35_HEIGHT=69000"])
        write(env_tree / "aitbc-blockchain-node.env", ["STATE_TRANSITION_V35_HEIGHT=70000"])
        warnings = run_check(env_tree, caplog)
        assert any("V35" in w for w in warnings)

    def test_missing_keys_report_the_holding_file(self, env_tree, caplog):
        """The warning must say WHERE the scattered key was found — an operator
        cannot fix what they cannot locate."""
        write(env_tree / "blockchain.env", ["STATE_TRANSITION_V33_HEIGHT=46110"])
        write(env_tree / "aitbc-blockchain-node.env", ["STATE_TRANSITION_V35_HEIGHT=69000"])
        warnings = run_check(env_tree, caplog)
        assert any("aitbc-blockchain-node.env" in w for w in warnings)


class TestConsistencyControls:
    def test_consistent_union_is_silent(self, env_tree, caplog):
        """The post-fix fleet shape: every key in the canonical file, siblings
        carrying none — silence."""
        write(env_tree / "blockchain.env", ["STATE_TRANSITION_V33_HEIGHT=46110", "STATE_TRANSITION_V35_HEIGHT=69000"])
        write(env_tree / "aitbc-blockchain-node.env", ["CHAIN_ID=bc-2"])
        warnings = run_check(env_tree, caplog)
        assert warnings == []

    def test_identical_duplicate_warns(self, env_tree, caplog):
        """Strict one-place: a value-identical duplicate is not yet dangerous
        but it is a wrong-file pin — one edit away from divergence. The fleet
        shape post-consolidation carries zero duplicates, so nothing legitimate
        ever fires this."""
        write(env_tree / "blockchain.env", ["STATE_TRANSITION_V35_HEIGHT=69000"])
        write(env_tree / "aitbc-blockchain-node.env", ["STATE_TRANSITION_V35_HEIGHT=69000"])
        warnings = run_check(env_tree, caplog)
        assert any("DUPLICATE" in w and "V35" in w for w in warnings)

    def test_key_only_in_canonical_is_silent(self, env_tree, caplog):
        write(env_tree / "blockchain.env", ["STATE_TRANSITION_V42_HEIGHT=99999"])
        warnings = run_check(env_tree, caplog)
        assert warnings == []

    def test_missing_directory_is_silent_and_survivable(self, tmp_path, caplog):
        """Dev machines and CI have no /etc/aitbc — the check must never
        crash startup."""
        from aitbc_chain.config_env import warn_scattered_rung_heights

        with caplog.at_level(logging.WARNING):
            warn_scattered_rung_heights(str(tmp_path / "nonexistent" / "blockchain.env"))
        assert [r.getMessage() for r in caplog.records] == []

    def test_non_rung_keys_are_ignored(self, env_tree, caplog):
        """Only STATE_TRANSITION_V*_HEIGHT keys matter — other env content in
        sibling files is legitimate service configuration."""
        write(env_tree / "blockchain.env", ["STATE_TRANSITION_V33_HEIGHT=46110"])
        write(env_tree / "aitbc-blockchain-node.env", ["PROPOSER_ID=val-1", "STATE_TRANSITION_WINDOWS=5"])
        warnings = run_check(env_tree, caplog)
        assert warnings == []

    def test_commented_keys_are_ignored(self, env_tree, caplog):
        """A commented-out rung assignment is not a pin."""
        write(env_tree / "blockchain.env", ["STATE_TRANSITION_V33_HEIGHT=46110"])
        write(env_tree / "aitbc-blockchain-node.env", ["# STATE_TRANSITION_V35_HEIGHT=69000"])
        warnings = run_check(env_tree, caplog)
        assert warnings == []


class TestChainSettingsWiring:
    """The wiring itself: instantiating ChainSettings must run the scan — the
    guard-chain is exactly where an insertion mistake lives."""

    def test_instantiation_fires_the_warning(self, env_tree, caplog, monkeypatch):
        write(env_tree / "blockchain.env", ["CHAIN_ID=bc-2\nSTATE_TRANSITION_V33_HEIGHT=46110"])
        write(env_tree / "aitbc-blockchain-node.env", ["STATE_TRANSITION_V35_HEIGHT=69000"])
        import aitbc_chain.config as config_mod

        monkeypatch.setattr(config_mod, "_CHAIN_ENV_FILES", [str(env_tree / "blockchain.env")])
        monkeypatch.setenv("CHAIN_ID", "bc-2")
        with caplog.at_level(logging.WARNING):
            config_mod.ChainSettings()
        assert any("V35" in r.getMessage() for r in caplog.records)

    def test_instantiation_on_a_consistent_tree_is_silent(self, env_tree, caplog, monkeypatch):
        """Control: the consolidated fleet shape produces no warning at startup."""
        write(
            env_tree / "blockchain.env",
            ["CHAIN_ID=bc-2\nSTATE_TRANSITION_V33_HEIGHT=46110\nSTATE_TRANSITION_V35_HEIGHT=69000"],
        )
        write(env_tree / "aitbc-blockchain-node.env", ["CHAIN_ID=bc-2"])
        import aitbc_chain.config as config_mod

        monkeypatch.setattr(config_mod, "_CHAIN_ENV_FILES", [str(env_tree / "blockchain.env")])
        monkeypatch.setenv("CHAIN_ID", "bc-2")
        with caplog.at_level(logging.WARNING):
            config_mod.ChainSettings()
        assert not any("RUNG-HEIGHT" in r.getMessage() for r in caplog.records)


class TestMultiChainScoping:
    """Multi-chain hosts keep one canonical env per chain side by side — the
    scan must not compare across chains."""

    def test_different_chain_sibling_is_skipped(self, env_tree, caplog):
        """bc-2-island-1's own canonical file legitimately diverges from bc-2's —
        comparing them would false-fire on every correct multi-chain host."""
        write(env_tree / "blockchain.env", ["CHAIN_ID=bc-2", "STATE_TRANSITION_V33_HEIGHT=46110"])
        write(env_tree / "blockchain-island.env", ["CHAIN_ID=bc-2-island-1", "STATE_TRANSITION_V35_HEIGHT=111"])
        warnings = run_check(env_tree, caplog)
        assert warnings == []

    def test_same_chain_sibling_still_scanned(self, env_tree, caplog):
        """Control: a sibling declaring the SAME chain_id stays in scope."""
        write(env_tree / "blockchain.env", ["CHAIN_ID=bc-2", "STATE_TRANSITION_V33_HEIGHT=46110"])
        write(env_tree / "aitbc-blockchain-node.env", ["CHAIN_ID=bc-2", "STATE_TRANSITION_V35_HEIGHT=69000"])
        warnings = run_check(env_tree, caplog)
        assert any("V35" in w for w in warnings)

    def test_undeclared_sibling_still_scanned(self, env_tree, caplog):
        """Service fragments typically carry no CHAIN_ID — they are the host
        chain's files and must stay in scope (the v35 file itself was one)."""
        write(env_tree / "blockchain.env", ["CHAIN_ID=bc-2", "STATE_TRANSITION_V33_HEIGHT=46110"])
        write(env_tree / "aitbc-blockchain-node.env", ["PROPOSER_ID=val-1", "STATE_TRANSITION_V35_HEIGHT=69000"])
        warnings = run_check(env_tree, caplog)
        assert any("V35" in w for w in warnings)
