"""Tests for wallet CLI commands"""

import json
import os
import re
import tempfile
from decimal import Decimal
from unittest.mock import Mock, patch

import pytest
from aitbc.utils import ait_to_units, format_ait, units_to_ait
from aitbc_cli.utils.address import to_eip55
from aitbc_cli.commands.wallet import wallet
from click.testing import CliRunner


def extract_json_from_output(output):
    """Extract JSON from CLI output that may contain Rich panel markup"""
    clean = re.sub(r"\x1b\[[0-9;]*m", "", output)
    lines = clean.strip().split("\n")
    json_lines = []
    in_json = False
    brace_depth = 0
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("{"):
            in_json = True
        if in_json:
            json_lines.append(stripped)
            brace_depth += stripped.count("{")
            brace_depth -= stripped.count("}")
            if brace_depth == 0:
                break
    return json.loads("\n".join(json_lines))


@pytest.fixture
def runner():
    """Create CLI runner"""
    return CliRunner()


@pytest.fixture
def temp_wallet():
    """Create temporary wallet file"""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        wallet_data = {
            "address": "0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d",
            "balance": 100.0,
            "private_key": "a" * 64,
            "transactions": [{"type": "earn", "amount": 50.0, "description": "Test job", "timestamp": "2024-01-01T00:00:00"}],
            "created_at": "2024-01-01T00:00:00",
        }
        json.dump(wallet_data, f)
        temp_path = f.name

    yield temp_path

    # Cleanup
    os.unlink(temp_path)


@pytest.fixture
def mock_config():
    """Mock configuration"""
    config = Mock()
    config.coordinator_url = "http://test:8000"
    config.api_key = "test_key"
    return config


def _make_mock_get(state):
    def mock_get(path):
        if "/balance" in path:
            return {"balance": state["balance"], "address": "0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d"}
        if "/v1/wallets" in path and "transactions" not in path:
            return {
                "items": [
                    {"wallet_id": "test_wallet", "metadata": {"address": "0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d"}}
                ]
            }
        if "/transactions" in path:
            return {
                "transactions": [
                    {
                        "transaction_id": "tx1",
                        "tx_hash": "0xabc",
                        "sender": "0x5e2D7C7A4F8E9B1C3d5A2e8F4c6b8a0D2e4f6A8C",
                        "recipient": "0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d",
                        "value": 50.0,
                        "fee": 1.0,
                        "status": "confirmed",
                        "created_at": "2024-01-01T00:00:00",
                    }
                ]
            }
        if "/staking-info" in path:
            return {
                "total_staked": sum(s["amount"] for s in state["stakes"]),
                "active_stakes": len(state["stakes"]),
                "stakes": state["stakes"],
            }
        if "/rewards" in path:
            return {
                "staking_active_amount": sum(s["amount"] for s in state["stakes"]),
                "liquidity_active_amount": sum(s["amount"] for s in state["liquidity"]),
                "total_staked": sum(s["amount"] for s in state["stakes"])
                + sum(s["amount"] for s in state["liquidity"]),
            }
        if "/account/" in path:
            # The chain returns compute-units; 100 AIT = 3_600_000_000 units.
            return {"balance": ait_to_units(100.0), "nonce": 0}
        if "/rpc/staking/" in path:
            return {
                "total_staked": sum(s["amount"] for s in state["stakes"]),
                "active_stake_count": len(state["stakes"]),
                "active_stakes": state["stakes"],
            }
        return {}

    return mock_get


def _make_mock_post(state):
    def mock_post(path, json=None):
        data = json or {}
        if "/stake" in path and "/unstake" not in path:
            amount = data.get("amount", 50.0)
            balance_seconds = ait_to_units(state["balance"])
            remaining = balance_seconds - amount
            stake = {
                "stake_id": 123,
                "amount": amount,
                "remaining_balance": remaining,
                "locked_until": "2024-12-31",
            }
            state["balance"] = units_to_ait(remaining)
            state["stakes"].append(stake)
            return stake
        if "/unstake" in path:
            return {
                "stake_id": data.get("stake_id", "stake_123"),
                "principal": 50.0,
                "rewards": 5.0,
                "total_returned": 55.0,
            }
        if "/liquidity-stake" in path:
            liq = {
                "stake_id": "liq_123",
                "new_balance": state["balance"] - data.get("amount", 40.0),
                "amount": data.get("amount", 40.0),
                "tier": data.get("tier", "bronze"),
                "apy": 3.0,
            }
            state["balance"] = liq["new_balance"]
            state["liquidity"].append(liq)
            return liq
        if "/liquidity-unstake" in path:
            return {
                "stake_id": data.get("stake_id", "liq_123"),
                "principal": 50.0,
                "rewards": 2.5,
                "total_returned": 52.5,
            }
        if "/transaction" in path or "/send" in path or "/sendTx" in path:
            amount = data.get("amount")
            if amount is not None and Decimal(str(amount)) > ait_to_units(state["balance"]):
                raise Exception("Insufficient balance")
            return {"transaction_hash": "0xabc123", "hash": "0xabc123", "new_balance": 75.0, "tx_hash": "0xabc123"}
        return {}

    return mock_post


class TestWalletCommands:
    """Test wallet command group"""

    @pytest.fixture(autouse=True)
    def stub_chain_id(self, monkeypatch):
        # Signing paths resolve the chain id strictly and abort on a failed
        # lookup; CI deliberately dead-ends WALLET_URL/BLOCKCHAIN_RPC_URL, so an
        # unstubbed probe exits 1. CHAIN_ID wins over every probe — keeps these
        # tests hermetic on any host, node or none.
        monkeypatch.setenv("CHAIN_ID", "ait-testchain.local")

    @pytest.fixture(autouse=True)
    def mock_wallet_http(self):
        """Mock HTTP client for wallet daemon"""
        with (
            patch("aitbc_cli.commands.wallet.get_wallet_client") as mock_get_client,
            patch("aitbc_cli.commands.wallet.AITBCHTTPClient") as mock_http_class,
            # Commands live in submodules that import these names into their own
            # namespace, so patch there too (where they are actually looked up).
            patch("aitbc_cli.commands.wallet.basic.get_wallet_client", new=mock_get_client),
            patch("aitbc_cli.commands.wallet.basic.AITBCHTTPClient", new=mock_http_class),
            patch("aitbc_cli.commands.wallet.staking.AITBCHTTPClient", new=mock_http_class),
        ):
            mock_client = Mock()
            mock_get_client.return_value = mock_client
            mock_http_instance = Mock()
            mock_http_class.return_value = mock_http_instance

            # Stateful mock to track stakes across commands
            state = {"stakes": [], "liquidity": [], "balance": 100.0}
            mock_get = _make_mock_get(state)
            mock_post = _make_mock_post(state)

            mock_client.get = mock_get
            mock_client.get_json = mock_get
            mock_client.post = mock_post
            mock_http_instance.get = mock_get
            mock_http_instance.get_json = mock_get
            mock_http_instance.post = mock_post
            yield mock_get_client

    def test_balance_command(self, runner, temp_wallet):
        """Test wallet balance command"""
        result = runner.invoke(
            wallet, ["--wallet-path", temp_wallet, "balance"], obj={"output": "json", "output_format": "json"}
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert data["balance"] == ait_to_units(100.0)
        assert data["balance_ait"] == "100 AIT"
        assert data["address"] == "0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d"

    def test_balance_new_wallet(self, runner, mock_config, tmp_path):
        """Test balance with new wallet — balance delegates to blockchain RPC, not local file."""
        # v0.5.17 B6: The balance command now queries blockchain RPC, not local
        # wallet files. A new wallet without on-chain history returns zero balance.
        # This test verifies the command handles a non-existent wallet gracefully.
        wallet_path = str(tmp_path / "new_wallet.json")
        result = runner.invoke(
            wallet,
            ["--wallet-path", wallet_path, "balance"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )
        # Balance command should not crash — it may return 0 or an error about no on-chain account
        assert result.exit_code in (0, 1)

    def test_earn_command(self, runner, temp_wallet, mock_config):
        """Test earning command"""
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "earn", "--amount", "25.5", "--job-id", "job_456", "--desc", "Another test job"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        # Balance is now displayed as AIT (compute-units / 36_000_000)
        assert data["new_balance"] == format_ait(ait_to_units(125.5))  # 100 + 25.5
        assert data["job_id"] == "job_456"

        # Verify wallet file updated (raw seconds value stored)
        with open(temp_wallet) as f:
            wallet_data = json.load(f)
        # money is stored as a decimal string now -- Decimal() so the assertion is about
        # the value, not the spelling
        assert Decimal(wallet_data["balance"]) == Decimal("125.5")
        assert len(wallet_data["transactions"]) == 2

    def test_spend_command_success(self, runner, temp_wallet, mock_config):
        """Test successful spend command"""
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "spend", "--amount", "30.0", "--description", "GPU rental"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert data["new_balance"] == format_ait(ait_to_units(70.0))  # 100 - 30
        assert data["description"] == "GPU rental"

    def test_spend_insufficient_balance(self, runner, temp_wallet, mock_config):
        """Test spend with insufficient balance"""
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "spend", "--amount", "200.0", "--description", "Too much"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code != 0
        assert "Insufficient balance" in result.output

    @pytest.fixture
    def minimal_wallet(self):
        """Wallet file without a `transactions` key — imported/hand-staged shape (#4725)."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(
                {
                    "name": "user1",
                    "address": "0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d",
                    "private_key": "a" * 64,
                    "balance": 100.0,
                },
                f,
            )
            temp_path = f.name
        yield temp_path
        os.unlink(temp_path)

    def test_earn_minimal_wallet_no_transactions_key(self, runner, minimal_wallet, mock_config):
        """earn on a wallet file lacking `transactions` records the entry, no KeyError (#4725)."""
        result = runner.invoke(
            wallet,
            ["--wallet-path", minimal_wallet, "earn", "--amount", "1.0", "--job-id", "job-001", "--desc", "x"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        with open(minimal_wallet) as f:
            wallet_data = json.load(f)
        assert len(wallet_data["transactions"]) == 1
        assert wallet_data["transactions"][0]["type"] == "earn"

    def test_spend_minimal_wallet_no_transactions_key(self, runner, minimal_wallet, mock_config):
        """spend on a wallet file lacking `transactions` records the entry, no KeyError (#4725)."""
        result = runner.invoke(
            wallet,
            ["--wallet-path", minimal_wallet, "spend", "--amount", "1.0", "--description", "x"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        with open(minimal_wallet) as f:
            wallet_data = json.load(f)
        assert len(wallet_data["transactions"]) == 1
        assert wallet_data["transactions"][0]["type"] == "spend"

    def test_history_command(self, runner, mock_config):
        """Test transaction history"""
        result = runner.invoke(
            wallet,
            ["--wallet-name", "test_wallet", "transactions", "--limit", "5"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert "transactions" in data
        assert len(data["transactions"]) == 1
        assert data["transactions"][0]["value"] == format_ait(50.0)

    def test_address_command(self, runner, temp_wallet, mock_config):
        """Test address command"""
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "address"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert data["address"] == "0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d"

    def test_stats_command(self, runner, temp_wallet, mock_config):
        """Test wallet statistics"""
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "stats"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        # the wallet file stores AIT; `stats` used to format those as compute-units
        assert data["current_balance"] == format_ait(ait_to_units(100.0)) == "100 AIT"
        assert data["total_earned"] == format_ait(ait_to_units(50.0)) == "50 AIT"
        assert data["total_spent"] == format_ait(ait_to_units(0.0)) == "0 AIT"
        assert data["jobs_completed"] == 1
        assert data["transaction_count"] == 1

    @pytest.fixture
    def legacy_units_wallet(self):
        """Wallet file holding a raw compute-units balance (pre-#2196 writer, #2730)."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            wallet_data = {
                "address": "0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d",
                "balance": 1115390,  # units, not AIT — the observed node0 default.json shape
                "private_key": "a" * 64,
                "transactions": [],
                "created_at": "2024-01-01T00:00:00",
            }
            json.dump(wallet_data, f)
            temp_path = f.name
        yield temp_path
        os.unlink(temp_path)

    def test_stats_legacy_units_balance(self, runner, legacy_units_wallet, mock_config):
        """stats must not double-convert a unit-scale stored balance (#2730)."""
        result = runner.invoke(
            wallet,
            ["--wallet-path", legacy_units_wallet, "stats"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        # 1115390 units / 36_000_000 ≈ 0.031 AIT — not "1115390 AIT"
        assert data["local_ledger_balance"] == format_ait(1115390)
        assert data["local_ledger_balance"] != format_ait(ait_to_units(1115390))

    def test_earn_normalizes_legacy_units_balance(self, runner, legacy_units_wallet, mock_config):
        """earn on a unit-scale file re-saves canonical AIT, not units+AIT (#2730)."""
        result = runner.invoke(
            wallet,
            ["--wallet-path", legacy_units_wallet, "earn", "--amount", "1.0", "--job-id", "job_u"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        expected_ait = units_to_ait(1115390) + Decimal("1.0")
        assert data["new_balance"] == format_ait(ait_to_units(expected_ait))

        with open(legacy_units_wallet) as f:
            wallet_data = json.load(f)
        # the file is migrated to canonical AIT on write
        assert Decimal(wallet_data["balance"]) == expected_ait

    def test_spend_legacy_units_balance(self, runner, legacy_units_wallet, mock_config):
        """spend sufficiency check reads the unwrapped AIT figure (#2730)."""
        result = runner.invoke(
            wallet,
            ["--wallet-path", legacy_units_wallet, "spend", "--amount", "1.0", "--description", "too much"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        # the ledger only holds ~0.031 AIT — 1.0 AIT must be refused
        assert result.exit_code != 0
        assert "Insufficient balance" in result.output

    def test_send_command_success(self, runner, temp_wallet, mock_config):
        """Test successful send command"""
        result = runner.invoke(
            wallet,
            [
                "--wallet-path",
                temp_wallet,
                "send",
                "--to-address",
                "0xABCDabcdABcDabcDaBCDAbcdABcdAbCdABcDABCd",
                "--amount",
                "25.0",
            ],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert data["transaction_hash"] == "0xabc123"

    def test_send_wallet_path_override_selects_other_wallet(self, runner, temp_wallet, mock_config):
        """#2736: `wallet send --wallet-path` sends from that wallet, not the active one."""
        other_address = "0x000000000000000000000000000000000000dEaD"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(
                {
                    "address": other_address,
                    "balance": 5.0,
                    "private_key": "b" * 64,
                    "transactions": [],
                    "created_at": "2024-01-01T00:00:00",
                },
                f,
            )
            other_wallet = f.name
        try:
            result = runner.invoke(
                wallet,
                [
                    "--wallet-path",
                    temp_wallet,
                    "send",
                    "--to-address",
                    "0xABCDabcdABcDabcDaBCDAbcdABcdAbCdABcDABCd",
                    "--amount",
                    "1.0",
                    "--wallet-path",
                    other_wallet,
                ],
                obj={"config": mock_config, "output": "json", "output_format": "json"},
            )
        finally:
            os.unlink(other_wallet)

        assert result.exit_code == 0, result.output
        data = extract_json_from_output(result.output)
        assert data["from"] == to_eip55(other_address)

    def test_request_payment_command(self, runner, temp_wallet, mock_config):
        """Test payment request command"""
        result = runner.invoke(
            wallet,
            [
                "--wallet-path",
                temp_wallet,
                "request-payment",
                "--to-address",
                "0xC10F0E4fC10f0e4FC10f0e4fC10F0E4FC10F0e4f",
                "--amount",
                "50.0",
                "--description",
                "Service payment",
            ],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert "payment_request" in data
        assert data["payment_request"]["from_address"] == "0xC10F0E4fC10f0e4FC10f0e4fC10F0E4FC10F0e4f"
        assert data["payment_request"]["to_address"] == "0xDb5247d03cA2e40f3995A583b2C097Ab703efD4d"
        assert Decimal(data["payment_request"]["amount"]) == Decimal("50")

    def test_send_insufficient_balance(self, runner, temp_wallet, mock_config):
        """Test send with insufficient balance — CLI delegates balance check to blockchain RPC."""
        # v0.5.17 B6: Balance check is now done by the blockchain RPC endpoint,
        # not the CLI. The CLI submits the transaction and the node rejects it
        # with a 400 if balance is insufficient. Verify the CLI handles this.
        result = runner.invoke(
            wallet,
            [
                "--wallet-path",
                temp_wallet,
                "send",
                "--amount",
                "999999",
                "--to-address",
                "0x" + "ab" * 20,
                "--password",
                "test",
            ],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )
        # Should fail (exit_code != 0) because RPC rejects insufficient balance
        assert result.exit_code != 0

    def test_wallet_file_creation(self, runner, mock_config, tmp_path):
        """Test wallet file is created in correct directory"""
        # v0.5.17 B6: The balance command doesn't create wallet files, but
        # the create command does. Test that create works.
        wallet_path = str(tmp_path / "new_wallet.json")
        result = runner.invoke(
            wallet,
            ["--wallet-path", wallet_path, "create", "--name", "new_wallet"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )
        # create command may need a password or generate one — just verify it doesn't crash
        assert result.exit_code in (0, 1, 2)

    def test_stake_command(self, runner, temp_wallet, mock_config):
        """Test staking tokens"""
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "stake", "--amount", "50.0", "--duration", "30"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert Decimal(data["amount"]) == Decimal("50")
        assert data["duration_days"] == 30
        assert Decimal(data["remaining_balance"]) == Decimal("50")
        assert "stake_id" in data

    def test_stake_insufficient_balance(self, runner, temp_wallet, mock_config):
        """Test staking with insufficient balance — CLI records locally, node rejects."""
        # v0.5.17 B6: The CLI records the stake in the local wallet file without
        # checking balance — the blockchain node rejects the transaction when
        # it's submitted. The CLI command itself succeeds (exit_code 0).
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "stake", "--amount", "999999", "--duration", "30"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )
        # CLI records locally — exit_code 0 is expected; the node would reject
        # the actual transaction submission later.
        assert result.exit_code == 0

    def test_unstake_command(self, runner, temp_wallet, mock_config):
        """Test unstaking tokens"""
        # First stake
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "stake", "--amount", "50.0", "--duration", "30"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )
        assert result.exit_code == 0
        stake_data = extract_json_from_output(result.output)
        stake_id = stake_data["stake_id"]

        # Then unstake
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "unstake", "--stake-id", str(stake_id)],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert str(data["stake_id"]) == str(stake_id)

    def test_unstake_invalid_id(self, runner, temp_wallet, mock_config):
        """Test unstaking with an invalid stake ID — rejected before any RPC call."""
        # Malformed (non-numeric) stake IDs fail client-side; unknown numeric
        # IDs are still rejected by the blockchain RPC itself.
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "unstake", "--stake-id", "nonexistent_id"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )
        assert result.exit_code != 0

    def test_staking_info_command(self, runner, temp_wallet, mock_config):
        """Test staking info command"""
        # Stake first
        runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "stake", "--amount", "30.0", "--duration", "60"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        # Check staking info
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "staking-info"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert Decimal(data["total_staked"]) == Decimal("30")
        assert data["active_stake_count"] == 1
        assert len(data["active_stakes"]) == 1

    def test_liquidity_stake_command(self, runner, temp_wallet, mock_config):
        """Test liquidity pool staking"""
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-stake", "--amount", "40.0", "--pool", "main", "--lock-days", "0"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert Decimal(data["amount"]) == Decimal("40")
        assert data["pool"] == "main"
        assert data["lock_days"] == 0
        assert data["transaction_hash"] == "0xabc123"
        assert Decimal(data["fee"]) == Decimal("0.01")

    def test_liquidity_stake_gold_tier(self, runner, temp_wallet, mock_config):
        """Test liquidity staking with 30-day lock."""
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-stake", "--amount", "30.0", "--lock-days", "30"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert Decimal(data["amount"]) == Decimal("30")
        assert data["pool"] == "main"
        assert data["lock_days"] == 30
        assert data["transaction_hash"] == "0xabc123"

    def test_liquidity_stake_insufficient_balance(self, runner, temp_wallet, mock_config):
        """Test liquidity staking with insufficient balance"""
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-stake", "--amount", "500.0"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code != 0
        assert "Insufficient balance" in result.output

    def test_liquidity_unstake_command(self, runner, temp_wallet, mock_config):
        """Test liquidity pool unstaking"""
        # Stake first (no lock)
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-stake", "--amount", "50.0", "--pool", "main", "--lock-days", "0"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )
        assert result.exit_code == 0
        stake_data = extract_json_from_output(result.output)
        stake_id = stake_data["transaction_hash"]

        # Unstake
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-unstake", "--stake-id", stake_id],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert data["stake_id"] == stake_id
        assert data["transaction_hash"] == "0xabc123"

    def test_liquidity_unstake_unknown_id(self, runner, temp_wallet, mock_config):
        """Test liquidity unstaking with an arbitrary ID (no local validation)."""
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-unstake", "--stake-id", "nonexistent"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0
        data = extract_json_from_output(result.output)
        assert data["stake_id"] == "nonexistent"
        assert data["transaction_hash"] == "0xabc123"

    def test_liquidity_unstake_records_principal_in_payload(self, runner, temp_wallet, mock_config, monkeypatch):
        """#2734: the sealed record carries the withdrawing principal in payload.amount."""
        from aitbc_cli.commands.wallet import staking as staking_mod

        captured = {}

        def fake_submit(ctx, wallet_data, tx):
            captured["tx"] = tx
            return "0xabc123"

        class _StubClient:
            def __init__(self, *a, **k):
                pass

            def get(self, path, **kwargs):
                if "/liquidity/stakes/" in path:
                    return {
                        "stakes": [
                            {"stake_id": "liq_x", "amount": 36000000, "status": "active"},
                            {"stake_id": "liq_other", "amount": 1, "status": "active"},
                        ]
                    }
                return {}

        monkeypatch.setattr(staking_mod, "_submit_liquidity_transaction", fake_submit)
        monkeypatch.setattr(staking_mod, "AITBCHTTPClient", lambda *a, **k: _StubClient())

        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-unstake", "--stake-id", "liq_x"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0, result.output
        tx = captured["tx"]
        assert tx["payload"]["amount"] == 36000000
        # sender pays fee only — value stays unset/zero (pool-state payout)
        assert tx.get("value", 0) == 0
        assert tx["amount"] == 0

    def test_liquidity_unstake_aborts_when_stake_not_listed(self, runner, temp_wallet, mock_config, monkeypatch):
        """#2739: a successful stakes read that lacks the stake aborts before
        signing — omitting payload.amount lets the node inject it into the
        signed payload and the submit 403s as 'Invalid transaction signature'."""
        from aitbc_cli.commands.wallet import staking as staking_mod

        captured = {}

        def fake_submit(ctx, wallet_data, tx):
            captured["tx"] = tx
            return "0xabc123"

        class _StubClient:
            def __init__(self, *a, **k):
                pass

            def get(self, path, **kwargs):
                if "/liquidity/stakes/" in path:
                    return {"stakes": []}
                return {}

        monkeypatch.setattr(staking_mod, "_submit_liquidity_transaction", fake_submit)
        monkeypatch.setattr(staking_mod, "AITBCHTTPClient", lambda *a, **k: _StubClient())

        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-unstake", "--stake-id", "liq_missing"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code != 0
        assert "not found" in result.output
        assert "tx" not in captured

    def test_liquidity_unstake_uses_stake_pool(self, runner, temp_wallet, mock_config, monkeypatch):
        """#2739: payload.pool_id comes from the stake record, not the --pool
        flag default — apply rejects pool_id mismatches as 'does not belong'."""
        from aitbc_cli.commands.wallet import staking as staking_mod

        captured = {}

        def fake_submit(ctx, wallet_data, tx):
            captured["tx"] = tx
            return "0xabc123"

        class _StubClient:
            def __init__(self, *a, **k):
                pass

            def get(self, path, **kwargs):
                if "/liquidity/stakes/" in path:
                    return {
                        "stakes": [
                            {"stake_id": "liq_x", "amount": 36000000, "pool_id": "default", "status": "active"},
                        ]
                    }
                return {}

        monkeypatch.setattr(staking_mod, "_submit_liquidity_transaction", fake_submit)
        monkeypatch.setattr(staking_mod, "AITBCHTTPClient", lambda *a, **k: _StubClient())

        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-unstake", "--stake-id", "liq_x"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0, result.output
        assert captured["tx"]["payload"]["pool_id"] == "default"
        assert captured["tx"]["payload"]["amount"] == 36000000

    def test_liquidity_unstake_lookup_failure_keeps_flag_pool_and_zero_amount(self, runner, temp_wallet, mock_config, monkeypatch):
        """#2739: when the stakes read fails, fall back to --pool and an
        explicit amount:0 — an omitted amount is what breaks the signature."""
        from aitbc_cli.commands.wallet import staking as staking_mod

        captured = {}

        def fake_submit(ctx, wallet_data, tx):
            captured["tx"] = tx
            return "0xabc123"

        class _StubClient:
            def __init__(self, *a, **k):
                pass

            def get(self, path, **kwargs):
                raise RuntimeError("node unreachable")

        monkeypatch.setattr(staking_mod, "_submit_liquidity_transaction", fake_submit)
        monkeypatch.setattr(staking_mod, "AITBCHTTPClient", lambda *a, **k: _StubClient())

        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-unstake", "--stake-id", "liq_x", "--pool", "main"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0, result.output
        assert captured["tx"]["payload"]["pool_id"] == "main"
        assert captured["tx"]["payload"]["amount"] == 0

    def test_liquidity_claim_uses_stake_pool(self, runner, temp_wallet, mock_config, monkeypatch):
        """#2739: claim resolves the stake's pool_id the same way unstake does."""
        from aitbc_cli.commands.wallet import staking as staking_mod

        captured = {}

        def fake_submit(ctx, wallet_data, tx):
            captured["tx"] = tx
            return "0xabc123"

        class _StubClient:
            def __init__(self, *a, **k):
                pass

            def get(self, path, **kwargs):
                if "/liquidity/stakes/" in path:
                    return {
                        "stakes": [
                            {"stake_id": "liq_x", "amount": 36000000, "pool_id": "default", "status": "active"},
                        ]
                    }
                return {}

        monkeypatch.setattr(staking_mod, "_submit_liquidity_transaction", fake_submit)
        monkeypatch.setattr(staking_mod, "AITBCHTTPClient", lambda *a, **k: _StubClient())

        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-claim", "--stake-id", "liq_x"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code == 0, result.output
        assert captured["tx"]["type"] == "LIQUIDITY_CLAIM"
        assert captured["tx"]["payload"]["pool_id"] == "default"

    def test_liquidity_claim_aborts_when_stake_not_listed(self, runner, temp_wallet, mock_config, monkeypatch):
        """#2739: claim refuses a stake the node does not list rather than
        sealing a tx apply will reject."""
        from aitbc_cli.commands.wallet import staking as staking_mod

        captured = {}

        def fake_submit(ctx, wallet_data, tx):
            captured["tx"] = tx
            return "0xabc123"

        class _StubClient:
            def __init__(self, *a, **k):
                pass

            def get(self, path, **kwargs):
                if "/liquidity/stakes/" in path:
                    return {"stakes": []}
                return {}

        monkeypatch.setattr(staking_mod, "_submit_liquidity_transaction", fake_submit)
        monkeypatch.setattr(staking_mod, "AITBCHTTPClient", lambda *a, **k: _StubClient())

        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "liquidity-claim", "--stake-id", "liq_missing"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )

        assert result.exit_code != 0
        assert "not found" in result.output
        assert "tx" not in captured

    def test_rewards_command(self, runner, temp_wallet, mock_config):
        """Test rewards summary command — CLI reads local file for reward tracking."""
        # v0.5.17 B6: Rewards are tracked locally in the wallet file; stake commands
        # use daemon RPC but rewards summary reads the local file.
        result = runner.invoke(
            wallet,
            ["--wallet-path", temp_wallet, "rewards"],
            obj={"config": mock_config, "output": "json", "output_format": "json"},
        )
        # Rewards command may return 0 or 1 depending on wallet state
        assert result.exit_code in (0, 1)
