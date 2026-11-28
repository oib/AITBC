"""Bridge deposit, status, price, and estimate handlers."""

import sqlite3
import urllib.parse
from decimal import Decimal, InvalidOperation
from pathlib import Path

from aitbc.aitbc_logging import get_logger
from aitbc.utils.chain_id import ChainIdNotConfigured
from aitbc.utils.decimal import to_decimal as _to_decimal

from ..config import bridge_config
from ..db import connect_db, get_db_path
from .base import _env_int, mutating_rate_limit_reached
from .exchange_helpers import _exchange_chain_id

logger = get_logger(__name__)

# Expected failure surface for the handlers below: lazy third-party imports
# (ImportError), filesystem/OS and RPC I/O errors (OSError), request/JSON
# decode and Decimal conversion failures (ValueError/InvalidOperation), and
# data-shape errors. RuntimeError covers abort-style raises a handler
# re-aborts with; genuine BaseExceptions still propagate (#1862).
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    InvalidOperation,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
)

# Repo root derived from this file (apps/exchange/simple_exchange/handlers/bridge.py),
# so lazy sys.path inserts resolve inside the running checkout instead of a
# hardcoded /opt/aitbc — identical on deployed nodes, correct in worktrees/tests.
_REPO_ROOT = str(Path(__file__).resolve().parents[4])
_BRIDGE_MONITOR_SRC = str(Path(_REPO_ROOT) / "apps" / "bridge-monitor" / "src")

# #2845: the withdraw-signature path is dormant but live code — cap the
# signature list so a 2MB body cannot turn into thousands of keccak+recover
# operations, and bind expiry_height into the signed message so a valid
# signer quorum cannot be replayed forever.
_MAX_WITHDRAW_SIGNATURES = 32


def _withdraw_claim_error(signatures, expiry_height, nonce) -> tuple[int, str] | None:
    """(status, message) for an unacceptable withdraw claim, else None (#2845, #3235)."""
    if not isinstance(signatures, list) or len(signatures) > _MAX_WITHDRAW_SIGNATURES:
        return 400, f"signatures must be a list of at most {_MAX_WITHDRAW_SIGNATURES} entries"
    if not isinstance(expiry_height, int) or isinstance(expiry_height, bool):
        return 400, "expiry_height (int) required"
    # #3235: a one-time nonce is what makes a verified quorum non-replayable.
    if not isinstance(nonce, str) or not (0 < len(nonce) <= 128):
        return 400, "nonce (string, 1-128 chars) required"
    return None


def _withdraw_message(eth_address: str, ait_amount: Decimal, expiry_height: int, nonce: str, chain_id: str) -> bytes:
    """Canonical signed message for a bridge-withdraw quorum (#3235).

    ``BRIDGE_WITHDRAW:{chain_id}:{eth}:{ait}:{expiry_height}:{nonce}`` —
    chain-bound so a quorum captured on one deployment cannot verify on
    another sharing the signer keys, nonce-bound so it cannot be replayed,
    and the amount is normalized (``10`` and ``10.0`` sign identically).
    """
    amount = format(ait_amount.normalize(), "f")
    return f"BRIDGE_WITHDRAW:{chain_id}:{eth_address}:{amount}:{expiry_height}:{nonce}".encode()


def _claim_withdraw_nonce(nonce: str, *, eth_address: str, ait_amount: Decimal, expiry_height: int, chain_id: str) -> bool:
    """Spend a withdraw nonce — False when it was already used (#3235).

    The route is dormant today, but the moment it is enabled a captured
    quorum must not be replayable: every verified claim burns its nonce in
    ``bridge_withdraw_nonces`` before any response is sent.
    """
    conn = connect_db(get_db_path(), timeout=30)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS bridge_withdraw_nonces ("
            "nonce TEXT PRIMARY KEY, eth_address TEXT NOT NULL, ait_amount TEXT NOT NULL, "
            "expiry_height INTEGER NOT NULL, chain_id TEXT NOT NULL, "
            "used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO bridge_withdraw_nonces (nonce, eth_address, ait_amount, expiry_height, chain_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (nonce, eth_address, str(ait_amount), expiry_height, chain_id),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False
    finally:
        conn.close()


def _withdraw_expiry_error(expiry_height: int, head: int | None) -> tuple[int, str] | None:
    """(status, message) when the claim's expiry bound is dead, else None."""
    if head is None:
        return 503, "Chain head unavailable"
    if expiry_height <= head:
        return 400, "Withdrawal signatures expired"
    return None


def _deposit_request_error(eth_amount: Decimal, ait_address: str) -> tuple[int, str] | None:
    """(status, message) for an unacceptable deposit request, else None.

    Same ait_address syntax the bridge monitor's ``valid_ait_recipient``
    enforces — an unvalidated string used to flow into the deposit record and
    could leave a paid deposit without a claimable recipient.
    """
    if not bridge_config.deposit_enabled:
        return (503, "Bridge deposits are currently disabled")
    if eth_amount <= 0 or not ait_address:
        return (400, "eth_amount and ait_address required")
    if not (
        ait_address.startswith("0x") and len(ait_address) == 42 and all(c in "0123456789abcdefABCDEF" for c in ait_address[2:])
    ):
        return (400, "ait_address is not a valid AIT recipient address")
    return None


class BridgeMixin:
    """Cross-chain bridge methods."""

    def handle_bridge_price(self, parsed):
        """GET /v1/bridge/price?base=ETH&quote=USD — oracle price feed"""
        import sys

        sys.path.insert(0, _REPO_ROOT)
        params = urllib.parse.parse_qs(parsed.query)
        base = params.get("base", ["ETH"])[0].upper()
        quote = params.get("quote", ["USD"])[0].upper()
        try:
            from aitbc.oracles.price_oracle import get_price_oracle

            result = get_price_oracle().get_price(base, quote)
            if result:
                self.send_json_response(  # type: ignore[attr-defined]
                    {
                        "pair": f"{result.base}/{result.quote}",
                        "price": result.price,
                        "source": result.source,
                        "timestamp": result.timestamp,
                    }
                )
            else:
                self.send_json_response({"error": f"No price available for {base}/{quote}"}, status=404)  # type: ignore[attr-defined]
        except Exception:
            logger.exception("Bridge price lookup failed")
            self.send_json_response({"error": "Price unavailable"}, status=500)  # type: ignore[attr-defined]

    def handle_bridge_status(self, tx_id):
        """GET /v1/bridge/status[/{tx_id}]"""
        if tx_id:
            self.send_json_response(  # type: ignore[attr-defined]
                {"tx_id": tx_id, "status": "pending", "message": "Bridge contract not yet deployed on-chain"}
            )
        else:
            self.send_json_response(bridge_config.as_status())  # type: ignore[attr-defined]

    def handle_bridge_deposit(self):
        """POST /v1/bridge/deposit — initiate ETH→AIT bridge deposit"""
        # #1678: bridge mutations had no rate limiting — bound per IP.
        if mutating_rate_limit_reached(self, "bridge", _env_int("EXCHANGE_MUTATING_PER_MIN", 60)):
            return
        if not self._require_api_key():  # type: ignore[attr-defined]
            return
        try:
            import sys

            sys.path.insert(0, _REPO_ROOT)
            from aitbc.oracles.price_oracle import get_price_oracle

            body = self._read_json_body()  # type: ignore[attr-defined]
            try:
                eth_amount = _to_decimal(body.get("eth_amount", 0))
            except _OPS_ERRORS:
                self.send_json_response({"error": "eth_amount must be a valid number"}, status=400)  # type: ignore[attr-defined]
                return
            ait_address = body.get("ait_address", "")

            rejection = _deposit_request_error(eth_amount, ait_address)
            if rejection:
                status_code, message = rejection
                self.send_json_response({"error": message}, status=status_code)  # type: ignore[attr-defined]
                return

            # Get bridge configuration
            bridge_eth_address = bridge_config.bridge_eth_address
            try:
                min_eth_deposit = _to_decimal(bridge_config.min_eth_deposit)
            except _OPS_ERRORS:
                min_eth_deposit = Decimal("0.001")
            eth_network = bridge_config.eth_network

            if not bridge_eth_address:
                self.send_json_response({"error": "Bridge not configured - BRIDGE_ETH_ADDRESS not set"}, status=500)  # type: ignore[attr-defined]
                return

            # Validate minimum deposit
            if eth_amount < min_eth_deposit:
                self.send_json_response(  # type: ignore[attr-defined]
                    {"error": f"Minimum deposit is {min_eth_deposit} ETH", "min_deposit": str(min_eth_deposit)}, status=400
                )
                return

            # Get prices for estimate
            oracle = get_price_oracle()
            eth_usd = oracle.get_price("ETH", "USD")
            ait_usd = oracle.get_price("AIT", "USD")

            # Calculate AIT amount
            ait_amount = None
            if eth_usd and ait_usd and ait_usd.price > 0:
                ait_amount = (eth_amount * eth_usd.price) / ait_usd.price

            # Calculate fee from configured rate
            fee_eth = eth_amount * Decimal(str(bridge_config.fee_rate))
            net_eth = eth_amount - fee_eth

            # Hex-encode the AIT address as UTF-8 for the tx data field
            # (matches what bridge_monitor.parse_ait_recipient decodes)
            transaction_data_hex = "0x" + ait_address.encode("utf-8").hex()

            self.send_json_response(  # type: ignore[attr-defined]
                {
                    "status": "ready",
                    "message": "Send ETH to the bridge address with your AIT address in transaction data",
                    "instructions": {
                        "send_eth_to": bridge_eth_address,
                        "network": eth_network,
                        "amount_eth": str(eth_amount),
                        "transaction_data": ait_address,
                        "transaction_data_hex": transaction_data_hex,
                        "min_deposit": str(min_eth_deposit),
                    },
                    "estimate": {
                        "eth_amount": str(eth_amount),
                        "fee_eth": str(round(fee_eth, 8)),
                        "net_eth": str(round(net_eth, 8)),
                        "estimated_ait_amount": str(round(ait_amount, 6)) if ait_amount else None,
                        "eth_usd_price": str(eth_usd.price) if eth_usd else None,
                        "ait_usd_price": str(ait_usd.price) if ait_usd else None,
                        "ait_recipient": ait_address,
                    },
                },
                status=200,
            )
        except Exception:
            logger.exception("Bridge deposit initiation failed")
            self.send_json_response({"error": "Deposit initiation failed"}, status=500)  # type: ignore[attr-defined]

    def _verify_bridge_withdrawal_signatures(
        self,
        eth_address: str,
        ait_amount: Decimal,
        signatures: list[dict[str, str]],
        expiry_height: int,
        nonce: str,
        chain_id: str,
    ) -> tuple[bool, int]:
        """Verify 2-of-n multi-sig signatures for an AIT→ETH bridge withdrawal.

        ``expiry_height`` bounds the claim's life and ``nonce`` makes it
        one-time (#3235): signers must sign
        ``BRIDGE_WITHDRAW:{chain_id}:{eth}:{ait}:{expiry_height}:{nonce}`` —
        a captured quorum dies at the bound height, cannot verify on a
        deployment with a different chain id, and cannot be replayed once
        the nonce is spent.
        """
        signers = {s.strip().lower() for s in bridge_config.signers}
        threshold = bridge_config.multisig_threshold
        if not signers or threshold <= 0:
            # Fail closed (#1086): an exchange that ever enabled withdrawals
            # while the signer list was unset would let every unsigned claim
            # pass this check.
            return (False, 0)

        try:
            from eth_hash.auto import keccak
            from aitbc.crypto.signature_recovery import SignatureMalformed, recover_address
        except _OPS_ERRORS:
            # secp256k1 dependencies not available; cannot verify signatures
            return (False, 0)

        message = _withdraw_message(eth_address, ait_amount, expiry_height, nonce, chain_id)
        valid = set()
        for sig in signatures:
            try:
                sig_hex = sig.get("signature", "").removeprefix("0x")
                if not sig_hex:
                    continue
                addr = recover_address(keccak(message), bytes.fromhex(sig_hex)).lower()
                if addr in signers:
                    valid.add(addr)
            except (ValueError, SignatureMalformed):
                continue

        return (len(valid) >= threshold, len(valid))

    def _withdraw_quorum_gate(self, *, eth_address, ait_amount, signatures, expiry_height, nonce):
        """Claim-shape checks + signature verify + nonce spend (#2845/#3235).

        Sends the refusal response itself and returns ``None``; on success
        returns ``(chain_id, valid_count)`` — the caller still owns the
        disabled/501 branches so the nonce is burned before either answer.
        """
        claim_err = _withdraw_claim_error(signatures, expiry_height, nonce)
        if claim_err is not None:
            status, message = claim_err
            self.send_json_response({"error": message}, status=status)  # type: ignore[attr-defined]
            return None
        head = self._chain_head_height()  # type: ignore[attr-defined]
        exp_err = _withdraw_expiry_error(expiry_height, head)
        if exp_err is not None:
            status, message = exp_err
            self.send_json_response({"error": message}, status=status)  # type: ignore[attr-defined]
            return None
        try:
            chain_id = _exchange_chain_id()
        except ChainIdNotConfigured:
            self.send_json_response({"error": "Chain id not configured"}, status=503)  # type: ignore[attr-defined]
            return None

        # P1.3: require multi-sig threshold before any withdrawal can proceed
        ok, valid_count = self._verify_bridge_withdrawal_signatures(
            eth_address, ait_amount, signatures, expiry_height, nonce, chain_id
        )
        if not ok:
            self.send_json_response(  # type: ignore[attr-defined]
                {
                    "status": "forbidden",
                    "message": f"Bridge withdrawal requires {bridge_config.multisig_threshold} valid signer signatures; got {valid_count}.",
                    "required_signatures": bridge_config.multisig_threshold,
                    "valid_signatures": valid_count,
                },
                status=403,
            )
            return None

        # #3235: a verified quorum burns its nonce — replaying the same
        # signed claim is refused even while the route stays disabled.
        if not _claim_withdraw_nonce(
            nonce, eth_address=eth_address, ait_amount=ait_amount, expiry_height=expiry_height, chain_id=chain_id
        ):
            self.send_json_response({"error": "Withdrawal nonce already used"}, status=409)  # type: ignore[attr-defined]
            return None
        return chain_id, valid_count

    def handle_bridge_withdraw(self):
        """POST /v1/bridge/withdraw — initiate AIT→ETH bridge withdrawal (DISABLED).

        When BRIDGE_WITHDRAW_ENABLED is false this still validates any provided
        multi-sig signatures and returns the validation result, so integrators can
        test the 2-of-3 policy before withdrawals go live.
        """
        # #1678: bridge mutations had no rate limiting — bound per IP.
        if mutating_rate_limit_reached(self, "bridge", _env_int("EXCHANGE_MUTATING_PER_MIN", 60)):
            return
        if not self._require_api_key():  # type: ignore[attr-defined]
            return
        try:
            import sys

            sys.path.insert(0, _REPO_ROOT)

            body = self._read_json_body()  # type: ignore[attr-defined]
            try:
                ait_amount = _to_decimal(body.get("ait_amount", 0))
            except _OPS_ERRORS:
                self.send_json_response({"error": "ait_amount must be a valid number"}, status=400)  # type: ignore[attr-defined]
                return
            eth_address = body.get("eth_address", "")
            signatures = body.get("signatures", [])
            expiry_height = body.get("expiry_height")
            nonce = body.get("nonce")

            if ait_amount <= 0 or not eth_address:
                self.send_json_response({"error": "ait_amount and eth_address required"}, status=400)  # type: ignore[attr-defined]
                return
            verified = self._withdraw_quorum_gate(
                eth_address=eth_address,
                ait_amount=ait_amount,
                signatures=signatures,
                expiry_height=expiry_height,
                nonce=nonce,
            )
            if verified is None:
                return
            chain_id, valid_count = verified

            if not bridge_config.withdraw_enabled:
                self.send_json_response(  # type: ignore[attr-defined]
                    {
                        "status": "disabled",
                        "message": "AIT→ETH withdrawals are currently disabled. Only ETH→AIT deposits are supported.",
                        "reason": "Withdrawal functionality not yet enabled",
                        "supported_direction": "ETH → AIT (deposits only)",
                        "deposit_endpoint": "/v1/bridge/deposit",
                        "multisig_threshold": bridge_config.multisig_threshold,
                        "signatures_valid": valid_count,
                    },
                    status=503,
                )
                return

            # Withdrawals are enabled and multi-sig is satisfied. The release path
            # is intentionally a stub until the Ethereum bridge contract is deployed.
            self.send_json_response(  # type: ignore[attr-defined]
                {
                    "status": "not_implemented",
                    "message": "Withdrawal multi-sig accepted; on-chain release is not yet deployed.",
                    "eth_address": eth_address,
                    "ait_amount": str(ait_amount),
                },
                status=501,
            )
        except Exception:
            logger.exception("Bridge withdrawal request failed")
            self.send_json_response({"error": "Withdrawal request failed"}, status=500)  # type: ignore[attr-defined]

    def handle_bridge_deposits(self, parsed):
        """GET /v1/bridge/deposits — list bridge deposits"""
        import sqlite3

        try:
            import sys
            from urllib.parse import parse_qs

            sys.path.insert(0, _BRIDGE_MONITOR_SRC)
            from bridge_monitor.storage import BridgeDepositStatus, count_deposits, get_deposits

            params = parse_qs(parsed.query)
            status_filter = params.get("status", [None])[0]
            try:
                limit = max(0, min(int(params.get("limit", [50])[0]), 500))
                offset = max(0, int(params.get("offset", [0])[0]))
            except (TypeError, ValueError):
                # #2845: bad int() input must 400, not fall into the generic
                # except-Exception 500 below.
                self.send_json_response({"error": "limit and offset must be integers"}, status=400)  # type: ignore[attr-defined]
                return

            status = None
            if status_filter:
                try:
                    status = BridgeDepositStatus(status_filter)
                except ValueError:
                    self.send_json_response({"error": f"Invalid status: {status_filter}"}, status=400)  # type: ignore[attr-defined]
                    return

            deposits = get_deposits(status=status, limit=limit, offset=offset)
            total = count_deposits(status=status)

            # Convert sqlite3.Row objects to dicts if needed
            deposits_list = []
            for d in deposits:
                if isinstance(d, dict):
                    deposits_list.append(d)
                else:
                    # sqlite3.Row object
                    deposits_list.append(dict(d))  # type: ignore[unreachable]

            self.send_json_response(  # type: ignore[attr-defined]
                {
                    "deposits": deposits_list,
                    "count": len(deposits_list),
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                }
            )
        except sqlite3.OperationalError as e:
            # Same as the detail route: a never-initialized bridge-monitor DB means
            # zero deposits, not a server error — answer the honest empty list.
            if "no such table" in str(e):
                self.send_json_response(  # type: ignore[attr-defined]
                    {
                        "deposits": [],
                        "count": 0,
                        "total": 0,
                        "limit": int(params.get("limit", [50])[0]),
                        "offset": int(params.get("offset", [0])[0]),
                    }
                )
            else:
                logger.exception("Bridge deposit list query failed")
                self.send_json_response({"error": "Deposit list unavailable"}, status=500)  # type: ignore[attr-defined]
        except Exception:
            logger.exception("Bridge deposit list failed")
            self.send_json_response({"error": "Deposit list unavailable"}, status=500)  # type: ignore[attr-defined]

    def handle_bridge_deposit_detail(self, tx_hash):
        """GET /v1/bridge/deposit/{tx_hash} — get deposit details"""
        import sqlite3

        try:
            import sys

            sys.path.insert(0, _BRIDGE_MONITOR_SRC)
            from bridge_monitor.storage import get_deposit

            deposit = get_deposit(tx_hash)
            if not deposit:
                self.send_json_response({"error": "Deposit not found"}, status=404)  # type: ignore[attr-defined]
                return

            self.send_json_response(deposit)  # type: ignore[attr-defined]
        except sqlite3.OperationalError as e:
            # Bridge-monitor storage lives in a separate service's sqlite file; when
            # it has never been initialized ("no such table") no deposits can exist,
            # so 404 is truthful — only other DB errors are genuine 500s.
            if "no such table" in str(e):
                self.send_json_response({"error": "Deposit not found"}, status=404)  # type: ignore[attr-defined]
            else:
                logger.exception("Bridge deposit lookup failed")
                self.send_json_response({"error": "Deposit lookup failed"}, status=500)  # type: ignore[attr-defined]
        except Exception:
            logger.exception("Bridge deposit detail failed")
            self.send_json_response({"error": "Deposit lookup failed"}, status=500)  # type: ignore[attr-defined]

    def handle_cross_chain_rates(self):
        """GET /cross-chain/rates or /v1/cross-chain/rates."""
        import sys

        sys.path.insert(0, _REPO_ROOT)
        try:
            from aitbc.oracles.price_oracle import get_price_oracle

            oracle = get_price_oracle()
            eth_usd = oracle.get_price("ETH", "USD")
            ait_usd = oracle.get_price("AIT", "USD")

            rates: dict[str, float] = {}
            if eth_usd and ait_usd and ait_usd.price > 0:
                rates["ETH::AITBC"] = float(round(eth_usd.price / ait_usd.price, 8))
            if eth_usd and ait_usd and eth_usd.price > 0:
                rates["AITBC::ETH"] = float(round(ait_usd.price / eth_usd.price, 8))

            self.send_json_response(
                {  # type: ignore[attr-defined]
                    "rates": rates,
                    "multisig_threshold": bridge_config.multisig_threshold,
                    "multisig_signers_count": len(bridge_config.signers),
                    "require_merkle_proof": False,
                    "note": "Bridge is operating in trusted-custodian mode; rates are indicative only.",
                }
            )
        except _OPS_ERRORS:
            self.send_json_response(
                {  # type: ignore[attr-defined]
                    "rates": {},
                    "multisig_threshold": bridge_config.multisig_threshold,
                    "multisig_signers_count": len(bridge_config.signers),
                    "require_merkle_proof": False,
                    "note": "Bridge is operating in trusted-custodian mode; rate feed unavailable.",
                }
            )

    def handle_bridge_estimate(self):
        """POST /v1/bridge/estimate — estimate AIT amount for ETH"""
        # #1678: bridge mutations had no rate limiting — bound per IP.
        if mutating_rate_limit_reached(self, "bridge", _env_int("EXCHANGE_MUTATING_PER_MIN", 60)):
            return
        if not self._require_api_key():  # type: ignore[attr-defined]
            return
        try:
            body = self._read_json_body()  # type: ignore[attr-defined]
            try:
                eth_amount = _to_decimal(body.get("eth_amount", 0))
            except _OPS_ERRORS:
                self.send_json_response({"error": "eth_amount must be a valid number"}, status=400)  # type: ignore[attr-defined]
                return

            if eth_amount <= 0:
                self.send_json_response({"error": "eth_amount must be positive"}, status=400)  # type: ignore[attr-defined]
                return

            import sys

            sys.path.insert(0, _REPO_ROOT)
            from aitbc.oracles.price_oracle import get_price_oracle

            oracle = get_price_oracle()
            eth_usd_result = oracle.get_price("ETH", "USD")
            ait_usd_result = oracle.get_price("AIT", "USD")

            if not eth_usd_result or not ait_usd_result:
                self.send_json_response({"error": "Cannot get oracle prices"}, status=503)  # type: ignore[attr-defined]
                return

            eth_usd = eth_usd_result.price
            ait_usd = ait_usd_result.price

            if ait_usd <= 0:
                self.send_json_response({"error": "AIT/USD price is zero"}, status=503)  # type: ignore[attr-defined]
                return

            ait_amount = (eth_amount * eth_usd) / ait_usd

            self.send_json_response(  # type: ignore[attr-defined]
                {
                    "eth_amount": str(eth_amount),
                    "eth_usd_price": str(eth_usd),
                    "ait_usd_price": str(ait_usd),
                    "ait_amount": str(round(ait_amount, 6)),
                    "exchange_rate": str(round(ait_amount / eth_amount, 2)),
                }
            )
        except Exception:
            logger.exception("Bridge estimate failed")
            self.send_json_response({"error": "Estimate unavailable"}, status=500)  # type: ignore[attr-defined]
