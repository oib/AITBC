"""Basic wallet commands for AITBC CLI"""

import json
import os
import shutil
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import click

from ...config import get_config
from ...utils import DECIMAL, error, output, resolve_output_format, success
from ...utils.output import info as _info
from ...utils.address import to_eip55
from ...utils.error_handling import CLIError, abort
from ...utils.fee_guard import ALLOW_HIGH_FEE_OPTION as _ALLOW_HIGH_FEE_OPTION
from ...utils.fee_guard import MAX_TX_FEE_AIT, validate_tx_fee
from ...utils.wallet_secret import resolve_new_wallet_password, resolve_wallet_password, wallet_password_options
from ...utils.http_client import AITBCHTTPClient, NetworkError, get_logger, http_response_status
from ...utils.money import wallet_amount as _wallet_amount
from ...utils.money import wallet_ledger_balance as _wallet_ledger_balance
from ...utils.wallet_loader import validate_wallet_name, write_json_0600
from ...utils.wallet_paths import (
    env_wallet_dir_override_active,
    find_wallet_file,
    find_wallet_file_report,
    multisig_recipient_refusal,
    read_scoped_active_wallet,
    scoped_active_wallet_path,
    service_dir_wallet_note,
    wallet_not_found_message,
    wallet_search_dirs,
    wallet_write_restricted_message,
    write_scoped_active_wallet,
)
from aitbc.exceptions import AITBCError
from aitbc.utils import ait_to_units, format_ait
from aitbc.utils.units import DEFAULT_TX_FEE_AIT
from . import _emit_wallet_path_note, _load_wallet, _resave_wallet, _save_wallet, get_wallet_client, wallet
import yaml

# Expected failure surface for the wallet fallbacks below (#1860): aitbc/CLI
# error hierarchies, eth-keys/eth-account validation, and data-shape builtins.
_WALLET_ERRORS = (
    AITBCError,
    CLIError,
    OSError,
    ArithmeticError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
)

# eth_keys/eth_account raise eth_utils ValidationError (plain Exception) on bad
# key material — the address-derivation probes must still degrade gracefully.
from eth_keys.exceptions import ValidationError as _EthKeyValidationError

logger = get_logger(__name__)


def _assert_not_multisig_recipient(ctx, to_address: str) -> None:
    """Refuse sends to a locally recorded multisig address (#2362).

    The lookup lives in ``utils.wallet_paths.multisig_recipient_refusal``
    and scans every wallet search dir — ``transactions send``/batch and
    the MCP send tool share the same gate via ``_send_transaction_impl``
    (#2499).
    """
    refusal = multisig_recipient_refusal(to_address, wallet_search_dirs())
    if refusal is not None:
        abort(ctx, refusal)
        raise click.Abort()


@wallet.command(
    epilog="""Examples:

  aitbc wallet create --name genesis

  aitbc wallet create --name shop --type simple --no-encrypt

  aitbc wallet create --name shop --password-file ~/.aitbc/wallets/.shop.pw"""
)
@click.option("--name", "name", required=True, help="Wallet name.")
@click.option("--type", "wallet_type", default="hd", help="Wallet type (hd, simple)")
@click.option("--no-encrypt", is_flag=True, help="Skip wallet encryption (not recommended)")
@wallet_password_options
@click.pass_context
def create(
    ctx, name: str, wallet_type: str, no_encrypt: bool, password: str | None, password_file: str | None, password_stdin: bool
):
    """Create a new wallet with an optional type and password encryption.

    The encryption password resolves through the WAL-1 standard sources:
    ``--password-stdin``/``--password-file``/``--password`` (deprecated),
    ``AITBC_WALLET_PASSWORD_FILE``, ``AITBC_WALLET_PASSWORD[_<NAME>]``, the
    system keyring, or — on a TTY only — the two-prompt confirm loop, which
    also stores it in the keyring. ``--no-encrypt`` skips resolution
    entirely and cannot be combined with a password flag.
    """
    try:
        validate_wallet_name(name)
    except ValueError as e:
        abort(ctx, str(e))
        return

    wallet_dir = ctx.obj["wallet_dir"]
    wallet_path = wallet_dir / f"{name}.json"

    if wallet_path.exists():
        abort(ctx, f"Wallet '{name}' already exists")
        return

    if no_encrypt and (password is not None or password_file or password_stdin):
        abort(ctx, "--no-encrypt cannot be combined with a --password* option")

    # Generate new wallet
    if wallet_type == "hd":
        # Hierarchical Deterministic wallet (secp256k1 / Ethereum-style)
        from eth_account import Account
        from eth_keys import keys

        account = Account.create()
        private_key = account.key.hex()
        public_key = keys.PrivateKey(bytes(account.key)).public_key.to_hex()
        address = account.address
    else:
        # Simple wallet (secp256k1 / Ethereum-style)
        from eth_account import Account
        from eth_keys import keys

        account = Account.create()
        private_key = account.key.hex()
        public_key = keys.PrivateKey(bytes(account.key)).public_key.to_hex()
        address = account.address

    wallet_data = {
        "wallet_id": name,
        "type": wallet_type,
        "address": address,
        "public_key": public_key,
        "private_key": private_key,
        "created_at": datetime.now(UTC).isoformat() + "Z",
        "balance": 0,
        "transactions": [],
    }

    # Get password for encryption unless skipped
    resolved_password = None
    if not no_encrypt:
        success("Wallet encryption is enabled. Your private key will be encrypted at rest.")
        resolved_password = resolve_new_wallet_password(
            name, password=password, password_file=password_file, password_stdin=password_stdin, ctx=ctx
        )

    # Save wallet
    _save_wallet(wallet_path, wallet_data, resolved_password)

    success(f"Wallet '{name}' created successfully")
    output(
        {
            "name": name,
            "type": wallet_type,
            "address": address,
            "path": str(wallet_path),
        },
        ctx.obj.get("output_format", "table"),
    )

    # Audit the key-material creation (#2421) — name/type/address only,
    # never the private key or its password.
    from ...utils.secure_audit import try_log_action

    try_log_action(
        "wallet_create",
        {"wallet": name, "type": wallet_type, "encrypted": not no_encrypt, "address": address},
    )


@wallet.command(
    epilog="""Examples:

  aitbc wallet list"""
)
@click.pass_context
def list(ctx):
    """List all locally stored wallets and their active chain addresses."""
    adapter = ctx.obj["wallet_adapter"]
    use_daemon = ctx.obj["use_daemon"]

    # Check if using daemon mode and daemon is available
    if use_daemon and not adapter.is_daemon_available():
        error("Wallet daemon is not available. Falling back to file-based wallet listing.")
        # Switch to file mode
        from aitbc_cli.utils.dual_mode_wallet_adapter import DualModeWalletAdapter

        from ...config import get_config

        config = get_config()
        adapter = DualModeWalletAdapter(config, use_daemon=False)

    try:
        wallets = adapter.list_wallets()

        if not wallets:
            output("No wallets found")
            return

        # Format output
        output_format = ctx.obj.get("output_format", "table")
        if output_format == "json":
            import json

            output(json.dumps(wallets, indent=2))
        elif output_format == "yaml":
            output(yaml.dump(wallets, default_flow_style=False))
        else:
            # Table format
            for wallet in wallets:
                wallet_name = wallet.get("wallet_name", wallet.get("name", "unknown"))
                wallet_address = wallet.get("address", "")
                output(f"{wallet_name}: {wallet_address}")
    # wallet adapter raises untyped Exception across daemon/file backends
    except Exception as e:  # noqa: BLE001
        abort(ctx, f"Failed to list wallets: {str(e)}")


@wallet.command(
    epilog="""Examples:

  aitbc wallet switch --name genesis"""
)
@click.option("--name", "name", required=True, help="Wallet name.")
@click.pass_context
@wallet_password_options
def switch(ctx, name: str, password: str | None, password_file: str | None, password_stdin: bool):
    """Switch the active wallet context to a different locally stored wallet."""
    try:
        validate_wallet_name(name)
    except ValueError as e:
        abort(ctx, str(e))
        return
    wallet_dir = ctx.obj["wallet_dir"]
    report = find_wallet_file_report(name)
    wallet_path = report.path or wallet_dir / f"{name}.json"

    if not wallet_path.exists():
        abort(ctx, f"Wallet '{name}' does not exist")
        return
    service_note = service_dir_wallet_note(report)
    if service_note:
        _info(service_note)

    # Update config — under AITBC_WALLET_DIR the pointer is env-scoped so a
    # scratch wallet name never leaks into the global config (#2729).
    if env_wallet_dir_override_active():
        scoped = scoped_active_wallet_path()
        write_scoped_active_wallet(name)
        success(f"Switched to wallet '{name}' (active pointer: {scoped})")
    else:
        config_file = Path.home() / ".aitbc" / "config.yaml"
        config: dict[str, Any] = {}

        if config_file.exists():
            with open(config_file) as f:
                config = yaml.safe_load(f) or {}

        config["active_wallet"] = name

        # Save config
        config_file.parent.mkdir(parents=True, exist_ok=True)
        with open(config_file, "w") as f:
            yaml.dump(config, f, default_flow_style=False)

        success(f"Switched to wallet '{name}'")
    # Load wallet to get address (will handle encryption)
    password = resolve_wallet_password(
        name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path),
        ctx=ctx,
    )
    wallet_data = _load_wallet(wallet_path, name, password=password)
    output(
        {"active_wallet": name, "address": wallet_data["address"]},
        ctx.obj.get("output_format", "table"),
    )


@wallet.command(
    epilog="""Examples:

  aitbc wallet delete --name old-wallet --confirm"""
)
@click.option("--name", "name", required=True, help="Wallet name.")
@click.option("--confirm", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def delete(ctx, name: str, confirm: bool):
    """Delete a locally stored wallet with an optional confirmation prompt."""
    try:
        validate_wallet_name(name)
    except ValueError as e:
        abort(ctx, str(e))
        return
    wallet_dir = ctx.obj["wallet_dir"]
    wallet_path = wallet_dir / f"{name}.json"
    multisig_path = wallet_dir / f"{name}_multisig.json"

    # #2362: multisig records live at ``<name>_multisig.json`` — accept the
    # bare list name so `wallet delete --name team-wallet` finds them.
    if not wallet_path.exists() and multisig_path.exists():
        wallet_path = multisig_path

    if not wallet_path.exists():
        abort(ctx, f"Wallet '{name}' does not exist in {wallet_dir}")
        return

    if not confirm:
        if not click.confirm(f"Are you sure you want to delete wallet '{name}'? This cannot be undone."):
            return

    wallet_path.unlink()
    success(f"Wallet '{name}' deleted")

    # If deleted wallet was active, reset to default — scoped pointer under
    # AITBC_WALLET_DIR, global config otherwise (#2729).
    if env_wallet_dir_override_active():
        if read_scoped_active_wallet() == name:
            write_scoped_active_wallet(None)
    else:
        config_file = Path.home() / ".aitbc" / "config.yaml"
        if config_file.exists():
            import yaml

            with open(config_file) as f:
                config = yaml.safe_load(f) or {}

            if config.get("active_wallet") == name:
                config["active_wallet"] = "default"
                with open(config_file, "w") as f:
                    yaml.dump(config, f, default_flow_style=False)

    # Audit the wallet/key-material deletion (#2421). Reached only after the
    # file is unlinked — a declined confirm or missing wallet returns early.
    from ...utils.secure_audit import try_log_action

    try_log_action("wallet_delete", {"wallet": name})


@wallet.command(
    epilog="""Examples:

  aitbc wallet backup --name genesis --destination /var/lib/aitbc/wallets/genesis.bak"""
)
@click.option("--name", "name", required=True, help="Wallet name.")
@click.option("--destination", help="Destination path for backup file")
@click.pass_context
def backup(ctx, name: str, destination: str | None):
    """Export a wallet to a password-encrypted backup file at the given path."""
    try:
        validate_wallet_name(name)
    except ValueError as e:
        abort(ctx, str(e))
        return
    wallet_dir = ctx.obj["wallet_dir"]
    # Export is deliberately narrow (CLI-6 ASK): backup/restore/import/delete
    # resolve only in the configured wallet dir — the shared search is for
    # load/sign/read paths.
    wallet_path = wallet_dir / f"{name}.json"

    if not wallet_path.exists():
        abort(ctx, f"Wallet '{name}' does not exist in {wallet_dir}")
        return

    if not destination:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        destination = f"{name}_backup_{timestamp}.json"

    # Copy wallet file
    shutil.copy2(wallet_path, destination)
    success(f"Wallet '{name}' backed up to '{destination}'")
    output(
        {
            "wallet": name,
            "backup_path": destination,
            "timestamp": datetime.now(UTC).isoformat() + "Z",
        },
        resolve_output_format(ctx),
    )

    # Audit the key-material copy-out (#2421) — paths only, never contents.
    from ...utils.secure_audit import try_log_action

    try_log_action("wallet_backup", {"wallet": name, "backup_path": destination})


@wallet.command(
    epilog="""Examples:

  aitbc wallet restore --backup-path /var/lib/aitbc/wallets/genesis.bak --name genesis

  aitbc wallet restore --backup-path shop.bak --name shop --password-file ~/.aitbc/wallets/.shop.pw"""
)
@click.option("--backup-path", "backup_path", required=True, help="Path to the backup file.")
@click.option("--name", "name", required=True, help="Wallet name.")
@click.option("--force", is_flag=True, help="Override existing wallet")
@click.option(
    "--password-file",
    type=click.Path(dir_okay=False),
    help="Path to a file containing only the wallet password (mode 0600, owned by you) — encrypts a plaintext backup on restore",
)
@click.option(
    "--password-stdin",
    is_flag=True,
    help="Read the wallet password from one line of standard input — encrypts a plaintext backup on restore",
)
@click.pass_context
def restore(ctx, backup_path: str, name: str, force: bool, password_file: str | None, password_stdin: bool):
    """Restore a wallet from a backup file with an optional force override.

    Encryption state is preserved verbatim: an already-encrypted backup is
    written back as-is (still under its original password). A plaintext
    backup stays plaintext unless ``--password-file`` or ``--password-stdin``
    is given — then the restored key is encrypted under it (PBKDF2 + Fernet,
    atomic 0600 write). There is deliberately no ``--password`` argv option:
    a password flag on an already-encrypted backup is an explicit error,
    never a silent ignore; nothing is written in that case.
    """
    try:
        validate_wallet_name(name)
    except ValueError as e:
        abort(ctx, str(e))
        return

    wallet_dir = ctx.obj["wallet_dir"]
    wallet_path = wallet_dir / f"{name}.json"

    if wallet_path.exists() and not force:
        abort(ctx, f"Wallet '{name}' already exists. Use --force to override.")
        return

    if not Path(backup_path).exists():
        abort(ctx, f"Backup file '{backup_path}' not found")
        return

    # Load and verify backup
    with open(backup_path) as f:
        wallet_data = json.load(f)

    plaintext_key = wallet_data.get("private_key")
    wants_encryption = password_file is not None or password_stdin
    if wants_encryption and not isinstance(plaintext_key, str):
        abort(
            ctx,
            "backup is already encrypted; --password* applies only to plaintext backups"
            if isinstance(plaintext_key, dict)
            else "backup has no plaintext private_key for --password* to encrypt",
        )

    # Update wallet name if needed
    wallet_data["wallet_id"] = name
    wallet_data["restored_at"] = datetime.now(UTC).isoformat() + "Z"

    if wants_encryption:
        from . import decrypt_value, encrypt_value

        password = resolve_new_wallet_password(
            name, password=None, password_file=password_file, password_stdin=password_stdin, ctx=ctx
        )
        encrypted_key = encrypt_value(plaintext_key, password)
        # Before writing, prove the encrypted blob round-trips to the SAME
        # address the backup stores — never print the key.
        derived = _derive_wallet_address({"private_key": decrypt_value(encrypted_key, password)})
        expected = wallet_data.get("address") or _derive_wallet_address(wallet_data)
        if not expected or derived != expected:
            abort(ctx, "refusing to restore: key under the new password does not derive the backup's address")
        wallet_data["private_key"] = encrypted_key
        wallet_data["encrypted"] = True
        _write_wallet_atomic(wallet_path, wallet_data, mode=0o600)
    else:
        # Save restored wallet (preserve encryption state)
        # If wallet was encrypted, we save it as-is (still encrypted with original password)
        write_json_0600(wallet_path, wallet_data)

    success(f"Wallet '{name}' restored from backup")
    output(
        {
            "wallet": name,
            "restored_from": backup_path,
            "address": wallet_data["address"],
        },
        resolve_output_format(ctx),
    )

    # Audit the key-material restore (#2421) — never the key or password.
    from ...utils.secure_audit import try_log_action

    try_log_action(
        "wallet_restore",
        {"wallet": name, "restored_from": backup_path, "re_encrypted": wants_encryption},
    )


def _write_wallet_atomic(wallet_path: Path, wallet_data: dict[str, Any], mode: int = 0o600):
    """Write a wallet file atomically: same-dir temp file, chmod, then rename.

    No intermediate plaintext copy and no partially written wallet file —
    the target is only ever replaced by the fully serialized JSON.
    """
    tmp_path = wallet_path.parent / f".{wallet_path.name}.tmp"
    try:
        tmp_path.unlink(missing_ok=True)  # stale tmp from a crashed write
        write_json_0600(tmp_path, wallet_data, fsync=True)
        if mode != 0o600:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, wallet_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _derive_wallet_address(wallet_data: dict[str, Any]) -> str | None:
    """Recompute the wallet address from stored key material.

    Prefers the ``public_key`` field (never encrypted); falls back to a
    plaintext ``private_key``. Returns ``None`` when no usable key material is
    present or derivation fails.
    """
    public_key = wallet_data.get("public_key")
    if isinstance(public_key, str) and public_key:
        try:
            from eth_keys import keys

            pub_bytes = bytes.fromhex(public_key.removeprefix("0x"))
            if len(pub_bytes) == 65 and pub_bytes[0] == 0x04:
                pub_bytes = pub_bytes[1:]
            return keys.PublicKey(pub_bytes).to_checksum_address()
        except (_EthKeyValidationError, ValueError, TypeError, AttributeError, RuntimeError) as e:
            logger.debug("address derivation from public_key failed: %s", e)

    private_key = wallet_data.get("private_key")
    if isinstance(private_key, str) and private_key:
        try:
            from eth_account import Account

            return cast(str, Account.from_key(private_key).address)
        except (_EthKeyValidationError, ValueError, TypeError, AttributeError, RuntimeError) as e:
            logger.debug("address derivation from private_key failed: %s", e)

    return None


@wallet.command(
    epilog="""Examples:

  aitbc wallet info

  aitbc wallet info --name genesis"""
)
@click.option("--name", "name", required=False, help="Wallet name (defaults to the active wallet)")
@click.pass_context
@wallet_password_options
def info(ctx, name: str | None, password: str | None, password_file: str | None, password_stdin: bool):
    """Show detailed information about the active or named wallet."""
    wallet_name = name or ctx.obj["wallet_name"]
    if name:
        try:
            validate_wallet_name(name)
        except ValueError as e:
            abort(ctx, str(e))
            return
        wallet_dir = ctx.obj["wallet_dir"]
        wallet_path = wallet_dir / f"{name}.json"
        if not wallet_path.exists():
            # Cover service wallets outside the CLI wallet dir.
            wallet_path = find_wallet_file(name) or wallet_path
    else:
        wallet_path = ctx.obj["wallet_sign_path"]
    config_file = Path.home() / ".aitbc" / "config.yaml"

    if not wallet_path.exists():
        abort(ctx, f"Wallet '{wallet_name}' not found. Use 'aitbc wallet create' to create one.")
        return

    password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path),
        ctx=ctx,
    )
    _emit_wallet_path_note(ctx)
    wallet_data = _load_wallet(wallet_path, wallet_name, password=password)

    # Get active wallet — env-scoped pointer under AITBC_WALLET_DIR (#2729),
    # else the global config.yaml value.
    active_wallet = "default"
    if env_wallet_dir_override_active():
        active_wallet = read_scoped_active_wallet() or "default"
    elif config_file.exists():
        import yaml

        with open(config_file) as f:
            config = yaml.safe_load(f)
            active_wallet = config.get("active_wallet", "default")

    stored_address = wallet_data.get("address", "")
    try:
        display_address = to_eip55(stored_address)
    except (ValueError, TypeError, AttributeError, ImportError):
        # Keep the raw stored value visible — the integrity check below flags it.
        display_address = stored_address

    wallet_info = {
        "name": wallet_data.get("wallet_id", wallet_name),
        "type": wallet_data.get("type", "simple"),
        "address": display_address,
        "public_key": wallet_data.get("public_key"),
        "created_at": wallet_data.get("created_at"),
        "active": wallet_data.get("wallet_id", wallet_name) == active_wallet,
        "path": str(wallet_path),
    }

    # Address↔key integrity check: a corrupted stored address used to display
    # as valid. Recompute the address from the key material and flag mismatch.
    derived_address = _derive_wallet_address(wallet_data)
    if derived_address is None:
        wallet_info["integrity"] = "unverified"
    elif stored_address and derived_address.lower() == str(stored_address).strip().lower():
        wallet_info["integrity"] = "ok"
    else:
        wallet_info["integrity"] = "MISMATCH"
        wallet_info["derived_address"] = derived_address
        error(
            f"WARNING: wallet '{wallet_name}' address {stored_address} does not match its key material "
            f"(derived {derived_address}). The wallet file may be corrupted or tampered with."
        )

    _attach_balance(wallet_info, wallet_data, display_address)

    output(wallet_info, ctx.obj.get("output_format", "table"))


def _attach_balance(wallet_info: dict[str, Any], wallet_data: dict[str, Any], address: str) -> None:
    """Attach the balance field, preferring the live chain over the stored file.

    The wallet file's ``balance`` is a creation-time snapshot and goes stale
    (#2097); the stored value is only a fallback, labelled as such.
    """
    live = _fetch_chain_balance(address)
    if live is not None:
        wallet_info["balance"] = live
        wallet_info["balance_source"] = "chain"
    elif "balance" in wallet_data:
        # the local wallet file holds AIT (legacy unit-scale values are
        # unwrapped by _wallet_ledger_balance); format_ait takes compute-units
        wallet_info["balance"] = format_ait(
            ait_to_units(_wallet_ledger_balance(wallet_data["balance"], balance_unit=wallet_data.get("balance_unit")))
        )
        wallet_info["balance_source"] = "stored-file (may be stale)"


def _fetch_chain_balance(address: str) -> str | None:
    """Return the formatted on-chain AIT balance, or None if RPC is unreachable."""
    if not address:
        return None
    config = get_config()
    rpc_url = config.blockchain_rpc_url or "http://localhost:8202"
    try:
        canonical = to_eip55(address)
    except (ValueError, TypeError, AttributeError, ImportError):
        canonical = address
    try:
        account_data = AITBCHTTPClient(base_url=rpc_url, timeout=10).get(f"/rpc/account/{canonical}")
    except NetworkError as e:
        if http_response_status(e) == 404:
            return format_ait(0)
        logger.debug("chain balance lookup failed for %s: %s", canonical, e)
        return None
    # any transport failure means "no live balance"
    except Exception as e:  # noqa: BLE001
        logger.debug("chain balance lookup failed for %s: %s", canonical, e)
        return None
    return format_ait(account_data.get("balance", 0))


def _resolve_wallet_address(ctx, wallet_name: str) -> str | None:
    """Return the on-chain address for a wallet, preferring the daemon list."""
    # If the context has a direct wallet path for this name, use it.
    wallet_path = ctx.obj.get("wallet_sign_path")
    if wallet_path and wallet_path.exists() and wallet_path.stem == wallet_name:
        try:
            with open(wallet_path) as f:
                data = json.load(f)
            return cast(str | None, data.get("address"))
        except _WALLET_ERRORS as e:
            logger.debug("reading address from %s failed: %s", wallet_path, e)

    client = get_wallet_client()
    try:
        wallets_data = client.get("/v1/wallets")
        for item in wallets_data.get("items", []):
            if item.get("wallet_id") == wallet_name:
                meta = item.get("metadata", {}) or {}
                return cast(str | None, meta.get("address") or meta.get("original_address") or item.get("address"))
    except _WALLET_ERRORS as e:
        logger.debug("wallet daemon lookup for %s failed: %s", wallet_name, e)

    for directory in wallet_search_dirs():
        wallet_path = directory / f"{wallet_name}.json"
        if wallet_path.exists():
            try:
                with open(wallet_path) as f:
                    data = json.load(f)
                return cast(str | None, data.get("address"))
            except _WALLET_ERRORS as e:
                logger.debug("reading address from %s failed: %s", wallet_path, e)

    return None


@wallet.command(
    epilog="""Examples:

  aitbc wallet balance

  aitbc wallet balance --name genesis"""
)
@click.option("--name", "name", required=False, help="Wallet name.")
@click.pass_context
def balance(ctx, name: str | None):
    """Check the AITBC balance of a wallet from the blockchain RPC."""
    wallet_name = name or ctx.obj["wallet_name"]
    if not wallet_name:
        abort(ctx, "No wallet specified. Use --wallet-name or provide wallet name as argument")
        return

    address = _resolve_wallet_address(ctx, wallet_name)
    if not address:
        abort(ctx, f"Wallet '{wallet_name}' not found in daemon or file wallets")
        raise click.Abort() from None

    canonical = to_eip55(address)
    config = get_config()
    rpc_url = config.blockchain_rpc_url or "http://localhost:8202"
    chain_id = ctx.obj.get("chain_id") or config.chain_id or "unconfigured"

    account_found = True
    http_client = AITBCHTTPClient(base_url=rpc_url, timeout=10)
    try:
        account_data = http_client.get(f"/rpc/account/{canonical}")
    except NetworkError as e:
        # An unfunded wallet will have no on-chain account yet; treat that as a
        # zero balance instead of an error, but say so — the same 404 shows for
        # an account the follower has not synced yet.
        if http_response_status(e) == 404:
            account_data = {"balance": 0, "nonce": 0}
            account_found = False
            _info(f"account not found on chain {chain_id} (unfunded or not yet synced)")
        else:
            abort(ctx, f"Failed to query balance for {canonical}: {e}", from_exception=e)
            raise click.Abort() from e
    except Exception as e:
        abort(ctx, f"Failed to query balance for {canonical}: {e}", from_exception=e)
        raise click.Abort() from e

    balance_data = {
        "wallet_id": wallet_name,
        "address": address,
        "canonical": canonical,
        "balance": account_data.get("balance", 0),
        "balance_ait": format_ait(account_data.get("balance", 0)),
        "nonce": account_data.get("nonce", 0),
        "chain_id": account_data.get("chain_id", chain_id),
    }
    if not account_found:
        balance_data["account_found"] = False

    fmt = ctx.obj.get("output_format", "table")
    if fmt not in ("json", "yaml"):
        balance_data["balance_units"] = balance_data["balance"]
        balance_data["balance"] = format_ait(balance_data["balance"])
        balance_data.pop("balance_ait", None)

    output(balance_data, fmt, title=f"Wallet: {wallet_name}")


@wallet.command(
    epilog="""Examples:

  aitbc wallet transactions --limit 20

  aitbc wallet transactions --name genesis --limit 5"""
)
@click.option("--name", "name", required=False, help="Wallet name.")
@click.option("--limit", type=int, default=10, help="Number of transactions to show")
@click.pass_context
def transactions(ctx, name: str | None, limit: int):
    """List recent blockchain transactions for the active or named wallet."""
    wallet_name = name or ctx.obj["wallet_name"]
    if not wallet_name:
        abort(ctx, "No wallet specified. Use --wallet-name or provide wallet name as argument")
        return

    try:
        # Get wallet address from wallet service
        client = get_wallet_client()
        wallets_data = client.get("/v1/wallets")

        # Find wallet by wallet_id
        wallet_info = None
        for item in wallets_data.get("items", []):
            if item.get("wallet_id") == wallet_name:
                wallet_info = item
                break

        if not wallet_info:
            abort(ctx, f"Wallet '{wallet_name}' not found")
            return

        address = wallet_info.get("metadata", {}).get("address")
        if not address:
            abort(ctx, f"Could not get address for wallet '{wallet_name}'")
            return

        # Get transactions from blockchain RPC
        config = get_config()
        rpc_client = AITBCHTTPClient(base_url=config.blockchain_rpc_url, timeout=30)
        hex_address = to_eip55(address)
        transactions = rpc_client.get_json(f"/rpc/transactions?address={hex_address}&limit={limit}")

        if isinstance(transactions, dict):
            transactions = transactions.get("transactions", [])

        # Format transactions. #2439: machine formats get full values —
        # truncation is a table-display concern, not data.
        fmt = ctx.obj.get("output_format", "table")
        machine = fmt in ("json", "yaml", "csv")
        formatted_txs = []
        for tx in transactions:
            # #2439: older rows can carry timestamp/block_timestamp instead of
            # created_at — fall back so the field is never empty when data exists.
            ts = tx.get("created_at") or tx.get("timestamp") or tx.get("block_timestamp") or ""
            row = {
                "tx_id": tx.get("transaction_id"),
                "tx_hash": tx.get("tx_hash", ""),
                "sender": tx.get("sender", ""),
                "recipient": tx.get("recipient", ""),
                "value": format_ait(tx.get("value", 0)) if tx.get("value") else 0,
                "fee": format_ait(tx.get("fee", 0)) if tx.get("fee") else 0,
                "status": tx.get("status"),
                "timestamp": ts if machine else ts[:19],
            }
            if not machine:
                row["tx_hash"] = row["tx_hash"][:16] + "..."
                row["sender"] = row["sender"][:20] + "..."
                row["recipient"] = row["recipient"][:20] + "..."
            formatted_txs.append(row)

        output(
            {"wallet": wallet_name, "address": address, "count": len(formatted_txs), "transactions": formatted_txs},
            fmt,
            title=f"Transactions: {wallet_name}",
        )
    except Exception as e:
        abort(ctx, f"Error getting transactions: {e}", from_exception=e)
        raise click.Abort() from e


@wallet.command(
    epilog="""Examples:

  aitbc wallet earn --amount 10.5 --job-id job-1234 --desc 'GPU inference batch'"""
)
@click.option("--amount", "amount", required=True, type=DECIMAL, help="Amount of AIT.")
@click.option("--job-id", "job_id", required=True, help="Coordinator job ID.")
@click.option("--desc", help="Description of the work")
@click.pass_context
@wallet_password_options
def earn(
    ctx, amount: Decimal, job_id: str, desc: str | None, password: str | None, password_file: str | None, password_stdin: bool
):
    """Record earnings received for a completed job against the wallet."""
    wallet_name = ctx.obj["wallet_name"]
    # earn re-saves the wallet file — configured-dir resolution only (CLI-6c).
    wallet_path = ctx.obj["wallet_path"]

    if not wallet_path.exists():
        abort(ctx, wallet_write_restricted_message(find_wallet_file_report(wallet_name)))
        return

    password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path),
        ctx=ctx,
    )
    wallet_data = _load_wallet(wallet_path, wallet_name, password=password)

    # Add transaction
    # money is stored as a decimal string: json.dump cannot serialise a Decimal, and
    # _wallet_amount() below reads both this and the JSON numbers older builds wrote.
    transaction = {
        "type": "earn",
        "amount": str(amount),
        "job_id": job_id,
        "description": desc or f"Job {job_id}",
        "timestamp": datetime.now().isoformat(),
    }

    wallet_data.setdefault("transactions", []).append(transaction)
    # _wallet_ledger_balance unwraps legacy unit-scale values, so the re-saved
    # balance is always canonical AIT (#2730).
    wallet_data["balance"] = str(
        _wallet_ledger_balance(wallet_data.get("balance", 0), balance_unit=wallet_data.get("balance_unit")) + amount
    )

    # Save wallet with encryption
    _resave_wallet(ctx, Path(wallet_path), wallet_data, password)

    success(f"Earnings added: {amount} AITBC")
    output(
        {
            "wallet": wallet_name,
            "amount": format_ait(ait_to_units(amount)),
            "job_id": job_id,
            "new_balance": format_ait(ait_to_units(wallet_data["balance"])),
            "balance_source": "local ledger (off-chain record; the on-chain balance is authoritative — see 'aitbc wallet balance')",
        },
        ctx.obj.get("output_format", "table"),
    )


@wallet.command(
    epilog="""Examples:

  aitbc wallet spend --amount 2.0 --description 'Hosting fees'"""
)
@click.option("--amount", "amount", required=True, type=DECIMAL, help="Amount of AIT.")
@click.option("--description", "description", required=True, help="Free-form description.")
@click.pass_context
@wallet_password_options
def spend(ctx, amount: Decimal, description: str, password: str | None, password_file: str | None, password_stdin: bool):
    """Record a manual spend transaction with an amount and description."""
    wallet_name = ctx.obj["wallet_name"]
    # spend re-saves the wallet file — configured-dir resolution only (CLI-6c).
    wallet_path = ctx.obj["wallet_path"]

    if not wallet_path.exists():
        abort(ctx, wallet_write_restricted_message(find_wallet_file_report(wallet_name)))
        return

    password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path),
        ctx=ctx,
    )
    wallet_data = _load_wallet(wallet_path, wallet_name, password=password)

    balance = _wallet_ledger_balance(wallet_data.get("balance", 0), balance_unit=wallet_data.get("balance_unit"))
    if balance < amount:
        abort(ctx, f"Insufficient balance. Available: {balance}, Required: {amount}")
        ctx.exit(1)
        return

    # Add transaction
    transaction = {
        "type": "spend",
        "amount": str(-amount),
        "description": description,
        "timestamp": datetime.now().isoformat(),
    }

    wallet_data.setdefault("transactions", []).append(transaction)
    wallet_data["balance"] = str(balance - amount)

    # Save wallet with encryption
    _resave_wallet(ctx, Path(wallet_path), wallet_data, password)

    success(f"Spent: {amount} AITBC")
    output(
        {
            "wallet": wallet_name,
            "amount": format_ait(ait_to_units(amount)),
            "description": description,
            "new_balance": format_ait(ait_to_units(wallet_data["balance"])),
            "balance_source": "local ledger (off-chain record; the on-chain balance is authoritative — see 'aitbc wallet balance')",
        },
        ctx.obj.get("output_format", "table"),
    )


@wallet.command(
    epilog="""Examples:

  aitbc wallet address

  aitbc wallet address --name genesis

  aitbc wallet address genesis"""
)
@click.argument("name_arg", required=False)
@click.option("--name", "name", required=False, help="Wallet name.")
@click.pass_context
@wallet_password_options
def address(
    ctx, name_arg: str | None, name: str | None, password: str | None, password_file: str | None, password_stdin: bool
):
    """Display the public address of the active or named wallet."""
    wallet_name = name or name_arg or ctx.obj["wallet_name"]
    if not wallet_name:
        abort(ctx, "No wallet specified. Use --wallet-name or provide wallet name as argument")
        return

    wallet_dir = ctx.obj["wallet_dir"]
    wallet_path = find_wallet_file(wallet_name) or wallet_dir / f"{wallet_name}.json"

    if not wallet_path.exists():
        abort(ctx, wallet_not_found_message(find_wallet_file_report(wallet_name)))
        return

    # The address is public metadata stored plaintext in the wallet file —
    # reading it must not require the decryption password (#3134). The
    # --password* options stay accepted for script compatibility but are
    # unused here.
    try:
        with open(wallet_path) as f:
            wallet_data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        abort(ctx, f"Wallet '{wallet_name}' file unreadable: {wallet_path} ({e})")
        return
    stored_address = wallet_data.get("address") if isinstance(wallet_data, dict) else None
    if not stored_address:
        abort(ctx, f"Wallet '{wallet_name}' has no address field in {wallet_path}")
        return
    _emit_wallet_path_note(ctx)

    output(
        {"wallet": wallet_name, "address": to_eip55(stored_address)},
        ctx.obj.get("output_format", "table"),
    )


# Kept name for the option help text / external references; canonical
# definition lives in utils/fee_guard.py (#1744).
MAX_SEND_FEE_AIT = MAX_TX_FEE_AIT


@wallet.command(
    epilog="""Examples:

  aitbc wallet send --to-address 0xAbc... --amount 1.5 --fee 0.01"""
)
@click.option("--to-address", "to_address", required=True, help="Destination address.")
@click.option("--amount", "amount", required=True, type=DECIMAL, help="Amount of AIT.")
@click.option("--fee", type=DECIMAL, default=DEFAULT_TX_FEE_AIT, help="Transaction fee in AIT")
@_ALLOW_HIGH_FEE_OPTION
@click.option(
    "--wait",
    "wait_seal",
    is_flag=True,
    help="Wait for the transaction to seal into a block; without it the hash is only a submission receipt",
)
@wallet_password_options
@click.option("--rpc-url", help="Blockchain RPC URL")
@click.option("--wallet-name", "wallet_name_override", default=None, help="Wallet name (overrides the group-level value)")
@click.option(
    "--wallet-path", "wallet_path_override", default=None, help="Direct path to wallet file (overrides --wallet-name)"
)
@click.pass_context
def send(
    ctx,
    to_address: str,
    amount: Decimal,
    fee: Decimal,
    allow_high_fee: bool,
    wait_seal: bool,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    rpc_url: str | None,
    wallet_name_override: str | None,
    wallet_path_override: str | None,
):
    """Send AITBC tokens from the active wallet to another address."""
    # #2736: sibling wallet commands accept --wallet-name/--wallet-path —
    # rebind through the group callback so the send can come from any wallet
    # without mutating the configured active wallet.
    if wallet_name_override or wallet_path_override:
        ctx.invoke(
            wallet,
            wallet_name=wallet_name_override,
            wallet_path=wallet_path_override,
            use_daemon=ctx.obj.get("use_daemon", True),
            chain_id=ctx.obj.get("chain_id_explicit"),
        )
    # Client-side fee sanity (#1714/#1744): refuse negative fees and absurd
    # burns before anything is signed — the node only checks fee >= 0 and balance.
    validate_tx_fee(ctx, fee, allow_high_fee=allow_high_fee)

    wallet_name = ctx.obj["wallet_name"]
    wallet_path = ctx.obj["wallet_sign_path"]

    if not wallet_path.exists():
        abort(ctx, wallet_not_found_message(find_wallet_file_report(wallet_name)))
        raise click.Abort()

    password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path),
        ctx=ctx,
    )
    _emit_wallet_path_note(ctx)
    wallet_data = _load_wallet(wallet_path, wallet_name, password=password)
    sender_address = to_eip55(wallet_data["address"])

    # Allow the recipient to be specified as a wallet name or an address.
    resolved_to = _resolve_wallet_address(ctx, to_address)
    if resolved_to:
        to_address = resolved_to
    to_address = to_eip55(to_address)
    if not to_address.startswith("0x"):
        abort(ctx, f"Invalid recipient address: {to_address}")
        raise click.Abort()

    # #2362: a locally recorded multisig address has no spendable key —
    # funding it burns the funds. Refuse before signing.
    _assert_not_multisig_recipient(ctx, to_address)

    rpc_url = _resolve_send_rpc_endpoint(ctx, rpc_url)
    chain_id = _send_chain_id(ctx, rpc_url)
    actual_nonce = _send_nonce(rpc_url, sender_address, chain_id)
    private_key = _send_signing_key(ctx, wallet_data)

    transaction = _build_send_transaction(
        chain_id=chain_id,
        sender_address=sender_address,
        to_address=to_address,
        amount=amount,
        fee=fee,
        nonce=actual_nonce,
        private_key=private_key,
    )

    tx_hash = _submit_send_transaction(ctx, rpc_url, transaction)
    receipt = _wait_send_seal(ctx, rpc_url, tx_hash, wait_seal)
    _emit_send_result(ctx, tx_hash, sender_address, to_address, amount, fee, chain_id, receipt)

    # Audit the signed funds movement (#2421) — addresses/amounts/hashes
    # only; the private key and password never leave the signing path.
    from ...utils.secure_audit import try_log_action

    try_log_action(
        "wallet_send",
        {
            "wallet": wallet_name,
            "from": sender_address,
            "to": to_address,
            "amount": str(amount),
            "fee": str(fee),
            "chain_id": chain_id,
            "tx_hash": tx_hash,
            "sealed": receipt is not None,
        },
    )
    return 0


def _resolve_send_rpc_endpoint(ctx, rpc_url: str | None) -> str:
    """Resolve the RPC endpoint: --rpc-url wins, then a group-injected override
    (ctx.obj["rpc_url"], the convention _get_rpc_url in staking.py uses), then
    the configured node RPC. A local endpoint is submitted to as configured —
    the node relays locally submitted transactions to its mesh peers
    (_fanout_transaction_to_peers in rpc/transactions.py), so the hub's public
    URL is not needed. Rewriting a local URL to that public name also breaks
    on the hub itself, where its own FQDN does not resolve back to the host."""
    if not rpc_url:
        rpc_url = (ctx.obj or {}).get("rpc_url")
    if not rpc_url:
        rpc_url = get_config().blockchain_rpc_url
        if not rpc_url:
            abort(ctx, "No RPC endpoint configured. Pass --rpc-url or set blockchain_rpc_url in the CLI config")
            raise click.Abort()
    return rpc_url


def _send_chain_id(ctx, rpc_url: str) -> str:
    """Get chain_id: an explicit --chain-id or CHAIN_ID wins over the lookup;
    otherwise the RPC this transaction will be submitted to must advertise
    one. Never sign with a silent default — a wrong or empty chain id lands
    as an unrelated admission error only after the tx is already signed."""
    import os

    chain_id = (ctx.obj or {}).get("chain_id_explicit") or os.getenv("CHAIN_ID") or ""
    if not chain_id:
        try:
            from ...utils.chain_id import get_chain_id

            chain_id = get_chain_id(rpc_url, override=None, timeout=5, strict=True)
        except Exception as e:
            error(
                f"Chain ID lookup via {rpc_url} failed: {e}. "
                "Pass --chain-id or set CHAIN_ID, or point --rpc-url at a serving node"
            )
            raise click.Abort() from e
    return chain_id


def _send_nonce(rpc_url: str, sender_address: str, chain_id: str) -> int:
    """Get actual nonce from blockchain plus the mempool lookahead (#2395):
    the sealed account nonce ignores the sender's own in-flight txs, so two
    back-to-back submits would collide on the same nonce slot. A failed
    lookup must not mean nonce 0: the wrong nonce produces an already-signed
    transaction the chain refuses."""
    from ...utils.nonce import next_send_nonce

    try:
        http_client = AITBCHTTPClient(base_url=rpc_url, timeout=5)
        return next_send_nonce(http_client, sender_address, chain_id)
    except Exception as e:
        error(
            f"Nonce lookup for {sender_address} via {rpc_url} failed: {e}. "
            "Check the node is serving this account or pass --rpc-url"
        )
        raise click.Abort() from e


def _send_signing_key(ctx, wallet_data: dict):
    """Load the wallet's private key for signing."""
    try:
        from eth_keys import keys

        private_key_hex = wallet_data.get("private_key")
        if not private_key_hex:
            abort(ctx, "Wallet does not contain private key")
            raise click.Abort()

        # Remove 0x prefix if present for eth_keys
        if private_key_hex.startswith("0x"):
            private_key_hex = private_key_hex[2:]
        return keys.PrivateKey(bytes.fromhex(private_key_hex))
    except Exception as e:
        abort(ctx, f"Error loading private key: {e}", from_exception=e)
        raise click.Abort() from e


def _build_send_transaction(
    *,
    chain_id: str,
    sender_address: str,
    to_address: str,
    amount: Decimal,
    fee: Decimal,
    nonce: int,
    private_key,
) -> dict:
    """Build the transfer transaction and sign it (secp256k1, matching the
    node verifier — see A1 wire format)."""
    import json

    from eth_utils import keccak

    # Create transaction with modern payload format
    # Convert AIT to seconds for blockchain
    amount_seconds = ait_to_units(amount)
    fee_seconds = ait_to_units(fee)

    transaction = {
        "type": "TRANSFER",
        "chain_id": chain_id,
        "from": sender_address,
        "to": to_address,
        "amount": amount_seconds,
        "nonce": nonce,
        "fee": fee_seconds,
        # payload carries to/amount exactly as the node's TransactionRequest
        # validator canonicalizes them (#1669): the signed bytes must equal
        # the payload the node verifies, so both fields are set here rather
        # than left for node-side injection.
        "payload": {"to": to_address, "amount": amount_seconds},
    }

    # Sign over all transaction fields except the signature (chain_id included
    # for cross-chain replay protection; matches the node verifier exactly).
    signed_fields = {k: v for k, v in transaction.items() if k != "signature"}
    message = json.dumps(signed_fields, sort_keys=True, separators=(",", ":")).encode()
    signature = private_key.sign_msg_hash(keccak(message))
    transaction["signature"] = signature.to_bytes().hex()
    return transaction


def _submit_send_transaction(ctx, rpc_url: str, transaction: dict) -> str:
    """Submit the signed transaction to the blockchain.

    #4433: an ambiguous post-send outcome (timeout/5xx — the node may have
    accepted) aborts inside ``submit_signed_tx`` with the precomputed hash
    and an outcome-unknown line; only definite failures reach the handler
    below.
    """
    from ...utils.tx_submit import submit_signed_tx

    try:
        http_client = AITBCHTTPClient(base_url=rpc_url, timeout=30)
        result = submit_signed_tx(ctx, http_client, transaction, endpoint="/rpc/transaction")
    except CLIError:
        raise
    except Exception as e:
        abort(ctx, f"Error submitting transaction: {e}", from_exception=e)
        raise click.Abort() from e
    return str(result["transaction_hash"])


def _wait_send_seal(ctx, rpc_url: str, tx_hash: str | None, wait_seal: bool):
    """Optionally wait for the transaction to seal into a block."""
    receipt = None
    if wait_seal and tx_hash:
        from ...utils.gpu_onchain import wait_for_tx

        click.echo("Waiting for the transaction to seal (up to 120s)…")
        terminal = wait_for_tx(rpc_url, tx_hash, timeout=120.0)
        if terminal is not None and terminal.get("status") == "rejected":
            # #4829: an apply-rejected tx is terminal — report the chain's
            # reason at once instead of polling out the timeout with a bare
            # "did not seal" while the reason sits in tx_metadata.
            reason = terminal.get("rejected_reason") or "the chain recorded no reason"
            error(f"Transaction rejected by the chain, will never seal: {tx_hash} — {reason}")
            raise click.Abort()
        receipt = terminal if terminal is not None and terminal.get("block_height") is not None else None
        if receipt is None:
            error(
                f"Transaction submitted, not confirmed: {tx_hash} did not seal within 120s — "
                f"check with 'aitbc transactions status {tx_hash}' before retrying — while it "
                "is pending a retry signs a NEW nonce and pays twice"
            )
            raise click.Abort()
    return receipt


def _emit_send_result(ctx, tx_hash, sender_address, to_address, amount, fee, chain_id, receipt) -> None:
    """Emit the submission/confirmation result in the requested format."""
    if receipt is not None:
        success(f"Transaction confirmed in block {receipt.get('block_height')}: {tx_hash}")
        output(
            {
                "transaction_hash": tx_hash,
                "from": sender_address,
                "to": to_address,
                "amount": f"{amount} AIT",
                "fee": f"{fee} AIT",
                "chain_id": chain_id,
                "status": "confirmed",
                "block_height": receipt.get("block_height"),
            },
            ctx.obj.get("output_format", "table"),
        )
    else:
        # A mempool hash is not confirmation: a submitted tx can still drop
        # (nonce collision, fee below a peer's floor) and nothing here proves
        # otherwise — say so rather than let the hash read as success.
        success(f"Transaction submitted, not confirmed: {tx_hash}")
        output(
            {
                "transaction_hash": tx_hash,
                "from": sender_address,
                "to": to_address,
                "amount": f"{amount} AIT",
                "fee": f"{fee} AIT",
                "chain_id": chain_id,
                "status": "submitted",
            },
            ctx.obj.get("output_format", "table"),
        )


@wallet.command(
    epilog="""Examples:

  aitbc wallet request-payment --to-address 0xAbc... --amount 5.0 --description 'Invoice 42'"""
)
@click.option("--to-address", "to_address", required=True, help="Destination address.")
@click.option("--amount", "amount", required=True, type=DECIMAL, help="Amount of AIT.")
@click.option("--description", help="Transaction description")
@click.pass_context
@wallet_password_options
def request_payment(
    ctx,
    to_address: str,
    amount: Decimal,
    description: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
):
    """Generate a payment request to another address for a specific amount."""
    wallet_name = ctx.obj["wallet_name"]
    wallet_path = ctx.obj["wallet_sign_path"]

    if not wallet_path.exists():
        abort(ctx, wallet_not_found_message(find_wallet_file_report(wallet_name)))
        return

    password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path),
        ctx=ctx,
    )
    _emit_wallet_path_note(ctx)
    wallet_data = _load_wallet(wallet_path, wallet_name, password=password)

    # Create payment request
    request = {
        "from_address": to_address,
        "to_address": wallet_data["address"],
        "amount": str(amount),
        "description": description or "",
        "timestamp": datetime.now().isoformat(),
    }

    output(
        {
            "wallet": wallet_name,
            "payment_request": request,
            "note": "Share this with the payer to request payment",
        },
        ctx.obj.get("output_format", "table"),
    )


@wallet.command(
    epilog="""Examples:

  aitbc wallet stats"""
)
@click.pass_context
@wallet_password_options
def stats(ctx, password: str | None, password_file: str | None, password_stdin: bool):
    """Show aggregated statistics for the active wallet over all transactions."""
    wallet_name = ctx.obj["wallet_name"]
    wallet_path = ctx.obj["wallet_sign_path"]

    if not wallet_path.exists():
        abort(ctx, wallet_not_found_message(find_wallet_file_report(wallet_name)))
        return

    password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=Path(wallet_path),
        ctx=ctx,
    )
    _emit_wallet_path_note(ctx)
    wallet_data = _load_wallet(wallet_path, wallet_name, password=password)

    transactions = wallet_data.get("transactions", [])

    # Calculate stats
    amounts = [(tx, _wallet_amount(tx.get("amount", 0))) for tx in transactions]
    total_earned = sum((a for tx, a in amounts if tx["type"] == "earn" and a > 0), Decimal("0"))
    total_spent = sum((abs(a) for tx, a in amounts if tx["type"] in ["spend", "send"] and a < 0), Decimal("0"))
    jobs_completed = len([tx for tx in transactions if tx["type"] == "earn"])

    # ``balance`` in the wallet file is local bookkeeping written by
    # earn/spend — it is NOT the chain balance and diverges from it (#2196).
    # Show the chain figure as current_balance (same preference as `info`),
    # and keep the local ledger visible under its own label.
    local_balance = _wallet_ledger_balance(wallet_data.get("balance", 0), balance_unit=wallet_data.get("balance_unit"))
    live = _fetch_chain_balance(wallet_data["address"])
    output(
        {
            "wallet": wallet_name,
            "address": wallet_data["address"],
            "current_balance": live if live is not None else format_ait(ait_to_units(local_balance)),
            "balance_source": "chain" if live is not None else "local ledger (not on-chain; may be stale)",
            "local_ledger_balance": format_ait(ait_to_units(local_balance)),
            "total_earned": format_ait(ait_to_units(total_earned)),
            "total_spent": format_ait(ait_to_units(total_spent)),
            "jobs_completed": jobs_completed,
            "transaction_count": len(transactions),
            "wallet_created": wallet_data.get("created_at"),
        },
        ctx.obj.get("output_format", "table"),
    )
