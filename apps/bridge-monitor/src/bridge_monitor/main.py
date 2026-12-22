"""Bridge monitor service - polls Ethereum for ETH deposits and sends AIT."""

import asyncio
import json
import math
import os
import sys
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../../.."))
from aitbc.aitbc_logging import configure_logging, get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.ethereum_rpc import EthereumRPCClient
from aitbc.oracles import mesh_oracle
from aitbc.oracles.price_oracle import get_price_oracle
from aitbc.utils import resolve_secret
from aitbc.utils.chain_id import resolve_chain_id
from aitbc.utils.units import DEFAULT_TX_FEE_UNITS, ait_to_units

from .rpc_parse import parse_account_nonce
from .runtime import BridgeMonitorRuntime
from .storage import (
    BridgeDepositStatus,
    canon_tx_hash,
    create_deposit,
    get_deposit,
    get_deposits_for_retry,
    get_submitted_deposits,
    init_db,
    set_monitor_state,
    sum_committed_ait,
    try_admin_lock,
    update_deposit,
    WALLET_LIFECYCLE_STATUSES,
)

configure_logging(level="INFO", service_name="bridge-monitor", to_file=True)
logger = get_logger(__name__)

# Shared payout-attempt budget (#3039): _mark_for_retry spends one unit per
# retryable failure and abandon_payout spends one per proven-dead envelope.
# Every path that consumed a payout attempt counts toward the same limit, so
# the abandon→requeue→re-sign→sealed-failed loop reaches terminal FAILED
# instead of stalling the serialized payout queue forever.
_MAX_PAYOUT_ATTEMPTS = 5


def _parse_payout_caps() -> tuple[Decimal, Decimal | None]:
    """Read the per-deposit payout caps from the environment.

    Returns ``(max_payout_fraction, max_payout_ait)``. Non-finite env values
    are rejected here rather than downstream: ``Decimal("NaN")`` makes every
    range comparison raise InvalidOperation (which would kill the constructor
    and restart-loop the service), and ``Decimal("Infinity")`` overflows
    ``ait_to_units()`` inside ``_exceeds_payout_cap`` on every deposit (#2822).
    """
    try:
        fraction = Decimal(os.getenv("BRIDGE_MAX_PAYOUT_FRACTION", "0.5"))
    except ArithmeticError:
        fraction = Decimal("0.5")
    if not fraction.is_finite() or not (Decimal(0) < fraction <= Decimal(1)):
        logger.warning(
            "BRIDGE_MAX_PAYOUT_FRACTION %s outside (0,1] — falling back to 0.5; "
            "a misconfigured cap must not silently disable a safety control",
            fraction,
        )
        fraction = Decimal("0.5")
    max_payout_ait: Decimal | None = None
    raw_abs = os.getenv("BRIDGE_MAX_PAYOUT_AIT", "")
    if raw_abs:
        try:
            parsed_abs = Decimal(raw_abs)
            if parsed_abs.is_finite() and parsed_abs > 0:
                max_payout_ait = parsed_abs
            elif not parsed_abs.is_finite():
                logger.warning("BRIDGE_MAX_PAYOUT_AIT %s not finite — ignored", raw_abs)
            else:
                logger.warning("BRIDGE_MAX_PAYOUT_AIT %s not positive — ignored", raw_abs)
        except ArithmeticError:
            logger.warning("BRIDGE_MAX_PAYOUT_AIT %r unparseable — ignored", raw_abs)
    return fraction, max_payout_ait


def _recipient_from_decoded_bytes(decoded_bytes: bytes) -> str | None:
    """Resolve an AIT recipient from decoded tx-input bytes (#2824).

    UTF-8 text is stripped and canonicalized to EIP-55 — the same
    acceptance the wallet side's ``_parse_recipient_from_input`` applies.
    Non-text input falls back to the raw-20-byte address form.
    """
    try:
        decoded = decoded_bytes.decode("utf-8").strip()
        if decoded:
            # Strict EVM check (#3323): the lenient form plus a 0x/42-length
            # test accepted 0x + 40 non-hex chars — a junk recipient that
            # only failed later at payout time.
            try:
                return canonical_address(decoded, strict=True)
            except ValueError:
                pass
    except UnicodeDecodeError:
        pass
    if len(decoded_bytes) == 20:
        return "0x" + decoded_bytes.hex()
    return None


def _positive_finite_prices(eth_usd: object, ait_usd: object) -> tuple[Decimal, Decimal] | None:
    """Coerce oracle prices and reject anything non-finite or non-positive.

    ``json.loads`` accepts NaN/Infinity literals and ``Decimal(str(...))``
    parses them happily; a transiently negative or NaN quote must defer the
    payout to PENDING_RETRY like an oracle outage — never reach the
    below-minimum FAILED gate with a bogus amount (#2825).
    """
    try:
        eth_price = Decimal(str(eth_usd))
        ait_price = Decimal(str(ait_usd))
    except (InvalidOperation, ValueError):
        return None
    if not (eth_price.is_finite() and ait_price.is_finite()):
        return None
    if eth_price <= 0 or ait_price <= 0:
        return None
    return eth_price, ait_price


def _bridge_price_max_age() -> float:
    """Max age in seconds a price feed may reach before payouts defer.

    Mirrors the wallet lanes' ``BRIDGE_PRICE_MAX_AGE`` gate (#3316/#4396).
    """
    try:
        value = float(os.getenv("BRIDGE_PRICE_MAX_AGE", "7200"))
    except (TypeError, ValueError):
        return 7200.0
    # float("nan") parses; every `age > max_age` comparison against NaN is
    # False, which would silently disable the stale-feed gate.
    if not math.isfinite(value) or value <= 0:
        logger.warning("Invalid BRIDGE_PRICE_MAX_AGE=%r — using 7200", os.getenv("BRIDGE_PRICE_MAX_AGE"))
        return 7200.0
    return value


def _price_result_age(result) -> float:
    """Age of an oracle answer in seconds, clamped at 0.

    ``PriceResult`` always carries ``timestamp``/``age_seconds``; results
    without a clock (incomplete test doubles) report age 0 — the freshness
    gate only bites on real oracle answers.
    """
    try:
        return max(0.0, float(result.age_seconds()))
    except (AttributeError, TypeError, ValueError):
        return 0.0


class BridgeMonitor(BridgeMonitorRuntime):
    """Monitor Ethereum wallet for deposits and bridge to AIT."""

    def __init__(self) -> None:
        self.eth_rpc = EthereumRPCClient()
        self.price_oracle = get_price_oracle()
        bridge_eth = os.getenv("BRIDGE_ETH_ADDRESS")
        if not bridge_eth:
            raise RuntimeError("BRIDGE_ETH_ADDRESS environment variable is required")
        self.bridge_eth_address = bridge_eth.lower()
        # Dedicated payout wallet: BRIDGE_PAYOUT_* is the production path.
        # GENESIS_WALLET_* is kept as a transitional fallback only.
        payout_addr = os.getenv("BRIDGE_PAYOUT_ADDRESS") or os.getenv("GENESIS_WALLET_ADDRESS")
        if not payout_addr:
            raise RuntimeError("BRIDGE_PAYOUT_ADDRESS or GENESIS_WALLET_ADDRESS environment variable is required")
        self.genesis_wallet_address = payout_addr
        try:
            canonical_address(self.genesis_wallet_address, strict=True)
        except ValueError as e:
            raise RuntimeError(
                f"payout address env is not a valid EVM address (0x + 40 hex): {self.genesis_wallet_address!r}"
            ) from e
        self.genesis_private_key = os.getenv("BRIDGE_PAYOUT_PRIVATE_KEY") or os.getenv("GENESIS_WALLET_PRIVATE_KEY")
        payout_key = resolve_secret("BRIDGE_PAYOUT_PRIVATE_KEY")
        self.genesis_private_key = payout_key or resolve_secret("GENESIS_WALLET_PRIVATE_KEY")
        if not self.genesis_private_key:
            logger.warning("BRIDGE_PAYOUT_PRIVATE_KEY not set - cannot sign AIT transfers")
        elif not payout_key:
            logger.warning("Payouts signed with GENESIS_WALLET_PRIVATE_KEY; configure a dedicated BRIDGE_PAYOUT_PRIVATE_KEY")
        # The wallet-side deposit watcher mints from GENESIS_WALLET_ADDRESS
        # and reads the same fleet env files, so this process sees the
        # wallet's mint account. When it equals the payout account, the
        # wallet-vocabulary rows (pending/verified) commit the same float
        # and belong in sum_committed_ait; when it differs they are
        # foreign-account exposure and counting them overstates the
        # committed sum (#2829).
        genesis_mint = (os.getenv("GENESIS_WALLET_ADDRESS") or "").lower()
        self.shared_mint_account = bool(genesis_mint) and genesis_mint == self.genesis_wallet_address.lower()
        self.poll_interval = int(os.getenv("BRIDGE_POLL_INTERVAL", "30"))
        self.min_eth_deposit = Decimal(os.getenv("MIN_ETH_DEPOSIT", "0.001"))
        self.min_ait_deposit = Decimal(os.getenv("BRIDGE_MIN_DEPOSIT_AIT", "1"))
        # Deposits are only paid once the source chain has buried them this
        # deep — a reorg can otherwise undo a deposit that was already paid.
        # Sepolia is forgiving; mainnet wants >=12.
        self.confirmations = int(os.getenv("BRIDGE_CONFIRMATIONS", "3"))
        # Critical-logged when the payout wallet drops below roughly a day of
        # expected payouts — otherwise deposits pile up in PENDING_RETRY.
        self.low_float_units = ait_to_units(Decimal(os.getenv("BRIDGE_LOW_FLOAT_AIT", "50")))
        # Same on the ETH side: the bridge wallet pays refund/withdrawal gas;
        # ~0.01 ETH covers hundreds of plain sends.
        self.low_float_eth = Decimal(os.getenv("BRIDGE_LOW_FLOAT_ETH", "0.01"))
        # Payout confirmation lifecycle: a deposit is COMPLETED only once
        # its payout tx is sealed this deep. A SUBMITTED payout that hasn't
        # sealed after REBROADCAST_BLOCKS is rebroadcast with the *same*
        # signed envelope — never re-signed (a fresh nonce would double-pay
        # if the original then landed).
        self.payout_seal_depth = int(os.getenv("PAYOUT_SEAL_DEPTH", "2"))
        self.rebroadcast_blocks = int(os.getenv("PAYOUT_REBROADCAST_BLOCKS", "6"))
        self.max_rebroadcasts = int(os.getenv("PAYOUT_MAX_REBROADCAST", "5"))
        # Serialization trades nonce collisions for head-of-line blocking:
        # one stuck SUBMITTED row gates every payout queued behind it. Alert
        # when the oldest has outlived its own recovery horizon and when the
        # retry queue grows — neither can fix itself without an operator.
        self.stuck_payout_blocks = int(
            os.getenv("BRIDGE_STUCK_PAYOUT_BLOCKS", str(self.rebroadcast_blocks * self.max_rebroadcasts))
        )
        self.queue_alert_depth = int(os.getenv("BRIDGE_QUEUE_ALERT_DEPTH", "5"))
        # Orphaned manual-* PENDING rows (a crash between the admin row
        # insert and the SUBMITTED write) are failed by the sweep once
        # older than this — the legitimate PENDING window inside one admin
        # command is sub-second, so 15min is generous.
        self.manual_orphan_seconds = 900
        # Stranded-row detector (#1919): a non-terminal row no worklist
        # owns (wallet-vocabulary 'verified', a crashed 'pending', an
        # unrecognized status) is invisible to the retry queue, the seal
        # sweep and the block scan — funds received, never paid, no alert.
        # Rows younger than this horizon are still plausibly mid-flow.
        self.stranded_deposit_hours = int(os.getenv("BRIDGE_STRANDED_DEPOSIT_HOURS", "24"))
        # Float alerts used to fire on every poll while a condition held — a
        # low float is persistent, so the fleet check counted dozens of
        # identical ALERT lines. Emit at most once per interval per
        # condition; a cleared-then-recurring condition alerts immediately.
        self.float_alert_interval = int(os.getenv("BRIDGE_FLOAT_ALERT_INTERVAL_SECONDS", "3600"))
        self._float_alert_last: dict[str, float] = {}
        # Per-deposit payout cap: one payout may not exceed this fraction of
        # the payout wallet balance — a single outsized deposit cannot drain
        # the float in one send. Over-cap deposits fail permanently and alert;
        # the operator resolves them deliberately (float top-up +
        # manual-payout, which is intentionally uncapped, or refund). The
        # optional absolute ceiling is the stricter of the two bounds.
        self.max_payout_fraction, self.max_payout_ait = _parse_payout_caps()
        self.blockchain_rpc_url = os.getenv("BLOCKCHAIN_RPC_URL", "http://127.0.0.1:8202")
        # Demand-triggered bursts: the wallet's public /v1/bridge/poll-request
        # route (and the deposit-instruction call) touches this file; a fresh
        # mtime switches the loop to BURST_INTERVAL for BURST_WINDOW seconds
        # (~3 polls in 60s) while the slow poll_interval remains the safety net
        # for depositors who never trigger a kick.
        self.kick_file = os.getenv("BRIDGE_KICK_FILE", "/var/lib/aitbc/bridge_poll_kick")
        self.burst_window = float(os.getenv("BRIDGE_BURST_WINDOW", "60"))
        self.burst_interval = float(os.getenv("BRIDGE_BURST_INTERVAL", "20"))
        self._last_kick_seen = self._kick_mtime() or 0.0
        self._burst_until = 0.0
        # Operator funding sources: ETH from these senders is float funding,
        # not a customer deposit — recorded as FUNDING in the ledger (audit
        # still sees every inflow) but owed no payout. Whitelist exactly one
        # offline-held operator wallet, never a shared public faucet address.
        self.funding_sources = {a.strip().lower() for a in os.getenv("BRIDGE_FUNDING_SOURCES", "").split(",") if a.strip()}
        # Consecutive _poll_ethereum transport failures. A dead ETH endpoint
        # is silent by nature — the scan "finds nothing" forever — so a
        # streak past the threshold emits ALERT lines the fleet check counts.
        self._poll_fail_streak = 0
        # Poll-cycle watchdog: the loop used to freeze in total silence —
        # a single unbounded RPC call, or an LB-pinned backend serving a
        # frozen head, looks exactly like "nothing found" at INFO level
        # (the only per-cycle log was debug, and the deposit then waited
        # for a restart). Bound the scan, heartbeat every cycle, and alert
        # when the observed head stops advancing.
        self.cycle_timeout = float(os.getenv("BRIDGE_CYCLE_TIMEOUT_SECONDS", "300"))
        self.head_stall_seconds = float(os.getenv("BRIDGE_HEAD_STALL_SECONDS", "600"))
        self._last_eth_head: int | None = None
        self._eth_head_stall_since: float | None = None
        # #3702 balance-delta reconcile: ETH that reaches the bridge via an
        # internal call (Safe / ERC-4337 / batch sender) never appears as a
        # top-level tx, so the block scan cannot see it. Per completed scan
        # range we compare eth_getBalance(range endpoints) against the
        # ledgered inflow/outflow/gas the scan accounted for; any surplus
        # is an unledgered inflow and alerts.
        self._recon_active = False
        self._recon_uncertain = False
        self._recon_start_balance: int | None = None
        self._recon_start_block = 0
        self._recon_inflow_wei = 0
        self._recon_outflow_wei = 0
        self._recon_gas_wei = 0
        # Last submit/rebroadcast rejection text — lets callers distinguish a
        # nonce-slot occupation (alert now, auto-abandon proof owns recovery)
        # from an ordinary transport failure.
        self._last_post_rejection = None
        self._rpc_http_client: httpx.Client | None = None
        init_db()
        # Publish the payout account in the shared ledger state so the
        # wallet-side auto-mint can detect a shared nonce space and refuse
        # to race this service's envelopes (#2831). Refreshed every start —
        # a payout-account rotation propagates without a wallet restart.
        try:
            set_monitor_state("payout_account", self.genesis_wallet_address.lower())
        # state publish is advisory; never block startup
        except Exception as e:  # noqa: BLE001
            logger.warning("payout_account state publish failed: %s", e)
        logger.info("BridgeMonitor initialized - watching %s", self.bridge_eth_address)

    def _kick_mtime(self) -> float | None:
        try:
            return os.path.getmtime(self.kick_file)
        except OSError:
            return None

    def _rpc_http(self) -> "httpx.Client":
        """Shared RPC HTTP client; recreating one per probe fragments the heap (#4488)."""
        import httpx

        if self._rpc_http_client is None:
            self._rpc_http_client = httpx.Client()
        return self._rpc_http_client

    def parse_ait_recipient(self, tx_data: str | bytes) -> str | None:
        """Parse AIT recipient address from transaction data field.

        Mirrors the wallet side's ``_parse_recipient_from_input`` (#2824):
        the decoded UTF-8 is stripped and canonicalized to EIP-55, and the
        raw-20-byte fallback covers inputs that are not UTF-8 text. The two
        services share ``eth_deposits`` — a parse the wallet accepts but the
        monitor rejects lands the deposit FAILED on a row the wallet meant
        to pay.
        """
        if isinstance(tx_data, bytes | bytearray):
            tx_data = "0x" + tx_data.hex()
        if not tx_data or tx_data == "0x":
            return None
        try:
            data = tx_data[2:] if tx_data.startswith("0x") else tx_data
            if len(data) % 2:
                data = "0" + data
            decoded_bytes = bytes.fromhex(data)
        except ValueError:
            return None
        return _recipient_from_decoded_bytes(decoded_bytes)

    @staticmethod
    def _parse_exchange_deposit_tag(tx_data: str | bytes | None) -> str | None:
        """The exchange-prepay tag — ``EXCHANGE_DEPOSIT:<addr>`` as UTF-8 in
        the tx input (ETH-8 phase 3). The exchange's funding instruction
        shows the buyer exactly this tag, so the prefix match is
        case-insensitive; the address text is returned verbatim — the
        settlement monitor canonicalizes and validates it."""
        if not tx_data or tx_data == "0x":
            return None
        if isinstance(tx_data, bytes | bytearray):
            tx_data = "0x" + bytes(tx_data).hex()
        try:
            data = tx_data[2:] if tx_data.startswith("0x") else tx_data
            if len(data) % 2:
                data = "0" + data
            decoded = bytes.fromhex(data).decode("utf-8").strip()
        except (ValueError, UnicodeDecodeError):
            return None
        if decoded.upper().startswith("EXCHANGE_DEPOSIT:"):
            return decoded.split(":", 1)[1].strip() or None
        return None

    def _mesh_fresh_prices(self) -> tuple[Decimal | None, Decimal | None]:
        """ETH/USD + AIT/USD from the coordinator mesh oracle (#4937).

        The payout must price off the same pairs the wallet estimate and
        sell quote use — when ``AITBC_PRICE_ORACLE_URL`` is configured the
        coordinator snapshot is authoritative. The answer is atomic: both
        pairs must be present and within ``BRIDGE_PRICE_MAX_AGE`` (manual
        overrides report age 0 — the env-pin contract); anything less
        returns ``(None, None)`` so the caller falls back to the local
        oracle ladder rather than mixing sources.
        """
        prices = mesh_oracle.get_prices()
        if not prices:
            return None, None
        eth = prices.get("ETH/USD")
        ait = prices.get("AIT/USD")
        if eth is None or ait is None:
            return None, None
        max_age = _bridge_price_max_age()
        feed_age = max(eth.age_seconds(), ait.age_seconds())
        if feed_age > max_age:
            logger.warning(
                "Mesh price feed stale: age %.0fs > BRIDGE_PRICE_MAX_AGE %.0fs — using local oracle",
                feed_age,
                max_age,
            )
            return None, None
        return eth.price, ait.price

    def _fetch_fresh_prices(self) -> tuple[Decimal | None, Decimal | None]:
        """ETH/USD and AIT/USD only when both oracle answers are younger
        than ``BRIDGE_PRICE_MAX_AGE`` (#4396).

        ``calculate_ait_amount`` prices real payouts; the shared oracle
        serves Chainlink answers up to ``CHAINLINK_MAX_AGE_SECONDS`` (3
        days), which the wallet lanes already refuse via
        ``get_eth_prices_fresh`` (#3316). Returns ``(None, None)`` when
        either feed is missing or stale — callers treat that exactly like
        "oracle unavailable" and defer the deposit to PENDING_RETRY.

        The coordinator mesh oracle (#4937) is consulted first: one mesh
        price source keeps estimate, sell quote and payout consistent.
        """
        eth_usd, ait_usd = self._mesh_fresh_prices()
        if eth_usd is not None and ait_usd is not None:
            return eth_usd, ait_usd
        eth_result = self.price_oracle.get_price("ETH", "USD")
        ait_result = self.price_oracle.get_price("AIT", "USD")
        if eth_result is None or ait_result is None:
            return None, None
        max_age = _bridge_price_max_age()
        feed_age = max(_price_result_age(eth_result), _price_result_age(ait_result))
        if feed_age > max_age:
            logger.warning(
                "Price feed stale: age %.0fs > BRIDGE_PRICE_MAX_AGE %.0fs — deferring payout pricing",
                feed_age,
                max_age,
            )
            return None, None
        return eth_result.price, ait_result.price

    def calculate_ait_amount(self, eth_amount: Decimal, eth_usd=None, ait_usd=None) -> Decimal | None:
        """Calculate AIT amount based on ETH amount and oracle prices.

        Accepts pre-fetched prices to avoid redundant oracle calls; prices
        it fetches itself come through :meth:`_fetch_fresh_prices` so a
        stale Chainlink answer can never price a payout (#4396).
        """
        try:
            if eth_usd is None or ait_usd is None:
                fresh_eth, fresh_ait = self._fetch_fresh_prices()
                if eth_usd is None:
                    eth_usd = fresh_eth
                if ait_usd is None:
                    ait_usd = fresh_ait
            if eth_usd is None or ait_usd is None:
                logger.error("Cannot get prices for ETH/USD or AIT/USD")
                return None
            prices = _positive_finite_prices(eth_usd, ait_usd)
            if prices is None:
                logger.error("Rejecting non-positive/non-finite oracle prices: ETH/USD=%s AIT/USD=%s", eth_usd, ait_usd)
                return None
            eth_price, ait_price = prices
            ait_amount = eth_amount * eth_price / ait_price
            if not ait_amount.is_finite():
                logger.error(
                    "Non-finite AIT amount %s from prices ETH/USD=%s AIT/USD=%s",
                    ait_amount,
                    eth_usd,
                    ait_usd,
                )
                return None
            logger.info("Price calculation: %s ETH * $%s / $%s = %s AIT", eth_amount, eth_usd, ait_usd, ait_amount)
            return ait_amount
        # price calc containment — a failure defers the payout to retry
        except Exception as e:  # noqa: BLE001
            logger.error("Error calculating AIT amount: %s", e)
            return None

    @staticmethod
    def _envelope_tx_hash(transaction: dict) -> str:
        """Local copy of mempool.compute_tx_hash — sha256 of canonical JSON.

        Deriving the hash at sign time means the payout is trackable even if
        the first POST never returns (accepted-then-timeout), and proves a
        rebroadcast carries the identical envelope.
        """
        import hashlib
        import json

        canonical = json.dumps(transaction, sort_keys=True, separators=(",", ":")).encode()
        return "0x" + hashlib.sha256(canonical).hexdigest()

    def _build_signed_transfer(self, to_address: str, amount: Decimal) -> dict | None:
        """Build and sign the payout TRANSFER envelope (no network submit)."""
        if not self.genesis_private_key:
            logger.error("Cannot build payout - no private key")
            return None
        try:
            import json

            from eth_keys import keys
            from eth_utils import keccak, to_checksum_address

            sender_response = self._rpc_http().get(
                f"{self.blockchain_rpc_url}/rpc/account/{self.genesis_wallet_address}", timeout=5
            )
            if sender_response.status_code != 200:
                logger.error("Failed to get sender account: %s", sender_response.text)
                return None
            # #3041: a 200 without a real nonce is a malformed response, not
            # nonce 0 — signing the fabricated nonce produces a doomed
            # envelope, a mempool rejection, and (once the abandon proof
            # passes) an unbudgeted re-sign loop gating the payout slot.
            # Refuse to build; callers take their normal failure path.
            nonce = parse_account_nonce(sender_response.json())
            if nonce is None:
                logger.error(
                    "Cannot build payout - malformed account response for %s (no valid nonce)",
                    self.genesis_wallet_address,
                )
                return None

            chain_id = resolve_chain_id()
            tx_amount = ait_to_units(amount)
            transaction = {
                "type": "TRANSFER",
                "chain_id": chain_id,
                "from": to_checksum_address(self.genesis_wallet_address),
                "to": to_checksum_address(to_address),
                "amount": tx_amount,
                "nonce": nonce,
                "fee": DEFAULT_TX_FEE_UNITS,
                "payload": {"amount": tx_amount},
            }
            private_key_hex = self.genesis_private_key.removeprefix("0x")
            private_key = keys.PrivateKey(bytes.fromhex(private_key_hex))
            signed_fields = {k: v for k, v in transaction.items() if k != "signature"}
            message = json.dumps(signed_fields, sort_keys=True, separators=(",", ":")).encode()
            signature = private_key.sign_msg_hash(keccak(message))
            transaction["signature"] = signature.to_bytes().hex()
            logger.info("Built signed payout: %s units (%s AIT) to %s (nonce=%s)", tx_amount, amount, to_address, nonce)
            return transaction
        # payout build boundary — any failure means no tx to post
        except Exception as e:  # noqa: BLE001
            logger.error("Error building signed payout: %s", e)
            return None

    def _post_signed_tx(self, transaction: dict) -> str | None:
        """POST an already-signed payout envelope; returns its chain tx hash."""
        self._last_post_rejection = None
        try:
            submit_response = self._rpc_http().post(
                f"{self.blockchain_rpc_url}/rpc/transaction",
                json=transaction,
                timeout=10,
            )
            if submit_response.status_code == 200:
                result = submit_response.json()
                tx_hash: str | None = result.get("transaction_hash") or result.get("tx_hash")
                logger.info("AIT transfer submitted: %s", tx_hash)
                return tx_hash
            self._last_post_rejection = submit_response.text[:300]
            logger.error("Failed to submit AIT transfer: %s", submit_response.text)
            return None
        # submit transport boundary — failure keeps the row SUBMITTED
        except Exception as e:  # noqa: BLE001
            self._last_post_rejection = str(e)
            logger.error("Error submitting AIT transfer: %s", e)
            return None

    def submit_ait_transfer(self, to_address: str, amount: Decimal) -> str | None:
        """Build, sign and submit a payout; returns the chain tx hash."""
        transaction = self._build_signed_transfer(to_address, amount)
        if not transaction:
            return None
        return self._post_signed_tx(transaction)

    def _head_height(self) -> int | None:
        """Current chain head height from the local RPC."""
        try:
            import httpx

            resp = self._rpc_http().get(f"{self.blockchain_rpc_url}/rpc/head", timeout=5)
            if resp.status_code == 200:
                return int(resp.json().get("height", 0))
        except (httpx.HTTPError, AttributeError, TypeError, ValueError) as e:
            logger.warning("head height fetch failed: %s", e)
        return None

    def _handle_existing_deposit(self, tx_hash: str, existing: dict) -> bool:
        """Triage an already-recorded deposit; True when it was fully handled
        (terminal/submitted skip, or non-terminal marked for retry)."""
        status = existing.get("status")
        if status in (
            BridgeDepositStatus.COMPLETED.value,
            BridgeDepositStatus.FAILED.value,
            BridgeDepositStatus.WRITTEN_OFF.value,
            BridgeDepositStatus.FUNDING.value,
            BridgeDepositStatus.EXCHANGE_PREPAY.value,
        ):
            logger.info("Deposit %s already terminal (%s), skipping", tx_hash, status)
            return True
        if status == BridgeDepositStatus.SUBMITTED.value or existing.get("signed_tx"):
            # A signed payout envelope already exists — the confirmation
            # sweep owns it. Re-signing here would risk a double payout
            # if the original lands.
            logger.info("Deposit %s already has a submitted payout, skipping", tx_hash)
            return True
        if status in WALLET_LIFECYCLE_STATUSES:
            # Wallet-side lifecycle state (#1919): 'verified' means the
            # wallet auto-mint verify CAS already won — its TRANSFER may
            # be in flight or may already have landed, so paying here
            # would double-mint; 'rejected' is the wallet's
            # operator-terminal state. Neither is retryable monitor-side
            # (_mark_for_retry's CAS cannot land anyway); the stranded
            # detector alerts if one outlives its horizon.
            logger.info(
                "Deposit %s in wallet-owned status %s — not a monitor payout; leaving for operator/stranded alert",
                tx_hash,
                status,
            )
            return True
        # PROCESSING / PENDING_RETRY with no envelope — crash before the
        # first signed submit. Retry is safe: nothing was broadcast.
        # Normalize to PENDING_RETRY WITHOUT consuming retry budget or
        # touching next_retry_at (#2821): this is scan recovery, not a
        # retry attempt. A held block cursor rescans the same block every
        # poll — routing through _mark_for_retry would increment
        # retry_count and push next_retry_at out on each rescan until the
        # deposit FAILEDs without ever being retried.
        #
        # #3040: adoption requires PROVABLE monitor ownership, not just a
        # non-terminal status. 'pending' is the wallet watcher's own insert
        # state — both services scan this address and share this table, so
        # a status-only check lets the monitor pay a deposit the wallet
        # mint already owns (or is mid-flight on). owner='monitor' marks
        # rows this service created; NULL (pre-column) rows are ambiguous
        # for 'pending' — either service could have written them — but
        # unambiguous for the monitor-only statuses below, since the
        # wallet vocabulary cannot produce processing/pending_retry.
        owner = existing.get("owner")
        monitor_only_status = status in (
            BridgeDepositStatus.PROCESSING.value,
            BridgeDepositStatus.PENDING_RETRY.value,
        )
        if owner != "monitor" and not (owner is None and monitor_only_status):
            logger.warning(
                "Deposit %s in non-terminal state %s with owner %r — not provably "
                "monitor-created; leaving it to the wallet-side flow / stranded "
                "detector, NOT adopting into the payout pipeline",
                tx_hash,
                status,
                owner,
            )
            return True
        logger.warning("Deposit %s in non-terminal state %s — requeued for the retry sweep", tx_hash, status)
        update_deposit(
            tx_hash,
            status=BridgeDepositStatus.PENDING_RETRY,
            error_message=f"Recovered from non-terminal state: {status}",
            expected_statuses={
                BridgeDepositStatus.PENDING,
                BridgeDepositStatus.PROCESSING,
                BridgeDepositStatus.PENDING_RETRY,
            },
        )
        return True

    def _record_exchange_prepay(self, tx_hash: str, from_address: str, eth_amount: Decimal, tx_data: str) -> bool:
        """Exchange-prepay lane (ETH-8 phase 3): an EXCHANGE_DEPOSIT tag routes
        the ETH to the buyer's prepaid exchange balance via the wallet-side
        settlement monitor — it must never take the AIT mint path. Recorded
        atomically as 'exchange_prepay'; flag-off leaves the old path
        untouched (tag fails recipient parsing → FAILED)."""
        if os.getenv("EXCHANGE_SETTLEMENT_ENABLED", "false").lower() != "true":
            return False
        exchange_tag = self._parse_exchange_deposit_tag(tx_data)
        if exchange_tag is None:
            return False
        deposit_id = create_deposit(
            tx_hash,
            from_address,
            str(eth_amount),
            f"EXCHANGE_DEPOSIT:{exchange_tag}",
            status=BridgeDepositStatus.EXCHANGE_PREPAY,
        )
        if deposit_id:
            logger.info(
                "Recorded exchange-prepay deposit %s: %s ETH tagged '%s' (tx: %s)",
                deposit_id,
                eth_amount,
                exchange_tag,
                tx_hash,
            )
        else:
            logger.info("Deposit %s already exists in database", tx_hash)
        return True

    def _monitor_owns_row(self, tx_hash: str) -> bool:
        """True when the recorded row is provably this monitor's (#3696).

        ``owner='monitor'`` is the only unambiguous mark — a NULL-owner
        'pending' row is wallet-vocabulary and stays ambiguous per #3040.
        """
        row = get_deposit(tx_hash)
        return bool(row) and row.get("owner") == "monitor"

    def _compute_amount_and_gate(
        self, tx_hash: str, from_address: str, eth_amount: Decimal, ait_recipient: str
    ) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
        """Fetch oracle prices, compute the AIT payout, and apply the
        no-price / below-minimum gates. Returns (ait_amount, eth_usd,
        ait_usd); ait_amount None means the deposit was already resolved
        (retry-queued or FAILED) and the caller must return."""
        # Fetch oracle prices once for both calculation and storage —
        # freshness-gated (#4396): a stale feed reads as unavailable and the
        # deposit defers to PENDING_RETRY like any oracle outage.
        eth_usd, ait_usd = self._fetch_fresh_prices()
        ait_amount = self.calculate_ait_amount(eth_amount, eth_usd=eth_usd, ait_usd=ait_usd)
        if not ait_amount:
            # Temporary failure (oracle/RPC outage): keep the recipient and
            # leave the row PENDING_RETRY so a later pass recomputes the
            # price — never strand funds received.
            logger.error("Could not calculate AIT amount — deposit stays PENDING_RETRY")
            # #3696: create_deposit returns None when the tx hash is already
            # recorded — a wallet-side row raced in between the existence
            # check and here. Only a row this monitor provably owns may be
            # re-statused; a foreign row is left to its owner.
            if create_deposit(
                tx_hash, from_address, str(eth_amount), ait_recipient, deposit_address=self.bridge_eth_address
            ) or self._monitor_owns_row(tx_hash):
                if eth_usd is None or ait_usd is None:
                    # #5025: the price itself is missing — an environmental
                    # outage, not a row failure. Defer without spending the
                    # payout-attempt budget or a >72.5-minute outage fails
                    # the deposit for good.
                    self._defer_for_outage(
                        tx_hash,
                        cause="price_oracle",
                        detail="price oracle unavailable — payout pricing deferred",
                        expected_owner="monitor",
                    )
                else:
                    # Prices answered yet no payable amount came out — the
                    # row (or the feed's sanity) is genuinely broken; that
                    # class still spends the budget and ends after five.
                    self._mark_for_retry(tx_hash, "price calculation produced no payable amount", expected_owner="monitor")
            else:
                logger.info("Deposit %s already recorded — leaving its retry state to its owner", tx_hash)
            return None, eth_usd, ait_usd
        if ait_amount < self.min_ait_deposit:
            logger.warning("Deposit %s: AIT amount %s below minimum %s, rejecting", tx_hash, ait_amount, self.min_ait_deposit)
            if not (
                create_deposit(tx_hash, from_address, str(eth_amount), ait_recipient, deposit_address=self.bridge_eth_address)
                or self._monitor_owns_row(tx_hash)
            ):
                logger.info("Deposit %s already recorded — leaving its status to its owner", tx_hash)
                return None, eth_usd, ait_usd
            update_deposit(
                tx_hash,
                ait_amount=str(ait_amount),
                status=BridgeDepositStatus.FAILED,
                error_message=f"AIT amount {ait_amount} below minimum {self.min_ait_deposit}",
                expected_statuses={BridgeDepositStatus.PENDING},
                expected_owner="monitor",
            )
            logger.critical(
                "ALERT: deposit %s permanently FAILED — %s ETH received but below minimum payout", tx_hash, eth_amount
            )
            return None, eth_usd, ait_usd
        return ait_amount, eth_usd, ait_usd

    def _fail_unparseable_deposit(self, tx_hash: str, from_address: str, eth_amount: Decimal, tx_data: str) -> None:
        """Record an unpayable deposit as FAILED — only when this monitor
        created the row.

        A pre-existing row is owned by the wallet side, whose
        parser/default-recipient resolution may still pay it — flipping its
        'pending' row terminal here would strand the deposit (#2824).
        """
        logger.warning("Could not parse AIT recipient from tx data: %s", tx_data)
        if not create_deposit(tx_hash, from_address, str(eth_amount), "", deposit_address=self.bridge_eth_address):
            logger.info(
                "Deposit %s already recorded (unparseable recipient here); leaving its status to the owning writer",
                tx_hash,
            )
            return
        update_deposit(
            tx_hash,
            status=BridgeDepositStatus.FAILED,
            error_message="Invalid AIT recipient address",
            expected_statuses={BridgeDepositStatus.PENDING},
        )
        logger.critical(
            "ALERT: deposit %s permanently FAILED — %s ETH from %s received but cannot be paid (no recipient)",
            tx_hash,
            eth_amount,
            from_address,
        )

    def process_deposit(self, tx_hash: str, from_address: str, eth_amount: Decimal, tx_data: str) -> None:
        """Process a single ETH deposit.

        Every code path leaves the deposit in a terminal or PENDING_RETRY
        state so the block cursor can safely advance.
        """
        logger.info("Processing deposit: %s from %s, amount: %s ETH", tx_hash, from_address, eth_amount)
        existing = get_deposit(tx_hash)
        if existing and self._handle_existing_deposit(tx_hash, existing):
            return

        if self._record_exchange_prepay(tx_hash, from_address, eth_amount, tx_data):
            return

        ait_recipient = self.parse_ait_recipient(tx_data)
        if not ait_recipient:
            self._fail_unparseable_deposit(tx_hash, from_address, eth_amount, tx_data)
            return
        ait_amount, eth_usd, ait_usd = self._compute_amount_and_gate(tx_hash, from_address, eth_amount, ait_recipient)
        if ait_amount is None:
            return

        deposit_id = create_deposit(
            tx_hash, from_address, str(eth_amount), ait_recipient, deposit_address=self.bridge_eth_address
        )
        if not deposit_id:
            logger.info("Deposit %s already exists in database", tx_hash)
            return
        # Per-deposit cap: a payout larger than the float can absorb is a
        # policy breach, not a retryable failure — the operator tops up and
        # manual-pays (uncapped, deliberately) or refunds the depositor.
        if self._first_sight_cap_gate(tx_hash, ait_amount, eth_usd, ait_usd):
            return
        # Serialize against admin mutations too: ``admin.py manual-payout``
        # runs the same _payout_in_flight → SUBMITTED check-then-act under
        # the admin flock, so the sweep must hold it across its own
        # decision+submit or the two can sign envelopes on the same nonce.
        # Non-blocking — a held lock defers this deposit to the next cycle
        # rather than stalling the block scan behind an admin command.
        lock_fd = try_admin_lock()
        if lock_fd is None:
            logger.info("Deposit %s payout deferred — admin mutation holds the ledger lock", tx_hash)
            self._defer_for_slot(
                tx_hash,
                reason="admin mutation in progress — payout slot locked",
                ait_amount=str(ait_amount),
                eth_usd_price=str(eth_usd) if eth_usd else "",
                ait_usd_price=str(ait_usd) if ait_usd else "",
            )
            return
        try:
            if self._payout_in_flight():
                # Serialize: one unsealed payout envelope at a time. The payout
                # account's nonce comes from the committed chain state, so two
                # in-flight envelopes would sign the same nonce and collide in
                # the mempool — a stale-nonce envelope then burns the whole
                # rebroadcast budget before an operator has to re-sign it.
                self._defer_for_slot(
                    tx_hash,
                    ait_amount=str(ait_amount),
                    eth_usd_price=str(eth_usd) if eth_usd else "",
                    ait_usd_price=str(ait_usd) if ait_usd else "",
                )
                return
            if not self._submit_payout(
                tx_hash,
                ait_recipient,
                ait_amount,
                eth_usd_price=str(eth_usd) if eth_usd else None,
                ait_usd_price=str(ait_usd) if ait_usd else None,
            ):
                self._resolve_build_failure(
                    tx_hash,
                    "Failed to build signed payout",
                    ait_amount=str(ait_amount),
                    eth_usd_price=str(eth_usd) if eth_usd else "",
                    ait_usd_price=str(ait_usd) if ait_usd else "",
                )
        finally:
            os.close(lock_fd)

    def _payout_in_flight(self) -> bool:
        """True while any deposit holds a SUBMITTED (unsealed) payout.

        Only one payout envelope may be in flight at a time: the nonce is
        read from committed chain state, so concurrent envelopes collide
        on the same nonce and the mempool keeps only the first.
        """
        return bool(get_submitted_deposits())

    def _defer_for_slot(
        self,
        tx_hash: str,
        reason: str = "queued behind unsealed payout (nonce serialization)",
        expected_owner: str | None = None,
        **fields: str,
    ) -> None:
        """Queue a deposit behind the in-flight payout without spending its
        retry budget — waiting for the slot is serialization, not failure.
        Extra fields (e.g. the just-computed ait_amount) are kept so the
        retry path does not have to recompute them."""
        from datetime import UTC, datetime, timedelta

        delay = max(30.0, float(self.poll_interval))
        next_retry = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
        logger.info("Deposit %s deferred — %s; retry once it clears", tx_hash, reason)
        update_deposit(
            tx_hash,
            status=BridgeDepositStatus.PENDING_RETRY,
            error_message=reason,
            next_retry_at=next_retry,
            expected_statuses={BridgeDepositStatus.PENDING, BridgeDepositStatus.PENDING_RETRY},
            expected_owner=expected_owner,
            **fields,
        )

    def _defer_for_outage(
        self, tx_hash: str, *, cause: str, detail: str, expected_owner: str | None = None, **fields: str
    ) -> None:
        """Defer a deposit whose only failure is environmental — a missing
        price or an unreachable chain RPC — WITHOUT spending its
        payout-attempt budget (#5025): waiting out an outage is not a row
        failure. The five-attempt budget (~72.5 minutes of backoff) exists
        for genuinely broken rows; a 73-minute outage must not fail a
        deposit for good. One throttled alert per cause covers the outage
        itself instead of per-deposit spam."""
        self._float_alert(
            f"outage_defer:{cause}",
            f"ALERT: {detail} — deposits defer without spending retry budget until it clears "
            f"(current row {tx_hash}); investigate the price feed / chain RPC",
        )
        self._defer_for_slot(tx_hash, reason=detail, expected_owner=expected_owner, **fields)

    def _chain_rpc_unreachable(self) -> bool:
        """True when the exact chain-RPC read the payout build needs — the
        payout account with a parseable nonce — cannot be had right now
        (#5025). A sick node (non-200, malformed answer) counts as
        unreachable: the build would fail the same way. Probed only on the
        build-failure path, to tell an environmental outage (defer free)
        from a genuinely broken row or host (spend the attempt)."""
        try:
            resp = self._rpc_http().get(f"{self.blockchain_rpc_url}/rpc/account/{self.genesis_wallet_address}", timeout=5)
            if resp.status_code != 200:
                return True
            return parse_account_nonce(resp.json()) is None
        except Exception:  # noqa: BLE001
            # any probe failure reads as unreachable
            return True

    def _resolve_build_failure(self, tx_hash: str, mark_message: str, **defer_fields: str) -> None:
        """A payout build produced nothing. When the chain RPC the build
        reads from is unreachable the cause is environmental — defer
        without spending the payout-attempt budget (#5025), or a long RPC
        outage fails the deposit for good. Otherwise the row or host is
        genuinely broken and the attempt is spent."""
        if self._chain_rpc_unreachable():
            self._defer_for_outage(
                tx_hash, cause="chain_rpc", detail="chain RPC unreachable — payout build deferred", **defer_fields
            )
        else:
            self._mark_for_retry(tx_hash, mark_message)

    def _first_sight_cap_gate(self, tx_hash: str, ait_amount: Decimal, eth_usd: object, ait_usd: object) -> bool:
        """First-sight payout-cap gate. True → the deposit is resolved
        (FAILED on "exceeds", deferred on "unknown") and the caller returns.

        "exceeds" is a policy breach, not a retryable failure — the operator
        tops up and manual-pays (uncapped, deliberately) or refunds.
        "unknown" (#4381: balance unreadable, no absolute cap) defers to
        PENDING_RETRY without consuming retry budget — paying now would
        spend the float uncapped; ``_check_float`` pages on the loss."""
        verdict, why = self._exceeds_payout_cap(ait_amount, exclude_tx_hash=tx_hash)
        if verdict == "exceeds":
            update_deposit(
                tx_hash,
                ait_amount=str(ait_amount),
                status=BridgeDepositStatus.FAILED,
                error_message=f"payout exceeds per-deposit cap: {why}",
                expected_statuses={BridgeDepositStatus.PENDING},
            )
            logger.critical(
                "ALERT: deposit %s payout exceeds per-deposit cap: %s — top up the float and manual-payout, or refund",
                tx_hash,
                why,
            )
            return True
        if verdict == "unknown":
            self._defer_for_slot(
                tx_hash,
                reason=f"payout cap unevaluated: {why}",
                ait_amount=str(ait_amount),
                eth_usd_price=str(eth_usd) if eth_usd else "",
                ait_usd_price=str(ait_usd) if ait_usd else "",
            )
            return True
        return False

    def _retry_cap_gate(self, tx_hash: str, ait_amount: Decimal, row_position: tuple[str, str] | None = None) -> bool:
        """Retry-path payout-cap gate — same verdicts as
        ``_first_sight_cap_gate``; "exceeds" fails the PENDING_RETRY row,
        "unknown" defers it without spending retry budget (#4381).

        ``manual-*`` rows are exempt from the cap itself (#5029): a manual
        payout is the deliberately-uncapped remedy for an over-cap deposit,
        so re-applying the cap after an abandon fails the very row the
        operator issued to beat it. Uncapped is not unbacked — the float
        must still cover the amount, and an unreadable or short float
        defers (never fails) the operator's deliberate payout.

        ``row_position`` makes the committed sum FIFO-aware (#5024): rows
        younger than the one being retried are behind it in line and must
        not fail it — without this a deposit that already passed the cap
        at first sight could be killed terminally by later arrivals while
        the float covers them all."""
        if tx_hash.startswith("manual-"):
            return self._manual_retry_balance_gate(tx_hash, ait_amount)
        verdict, why = self._exceeds_payout_cap(ait_amount, exclude_tx_hash=tx_hash, row_position=row_position)
        if verdict == "exceeds":
            logger.critical(
                "ALERT: retry deposit %s payout exceeds per-deposit cap: %s — top up the float and manual-payout, or refund",
                tx_hash,
                why,
            )
            update_deposit(
                tx_hash,
                status=BridgeDepositStatus.FAILED,
                error_message=f"payout exceeds per-deposit cap: {why}",
                clear_fields=["next_retry_at"],
                expected_statuses={BridgeDepositStatus.PENDING_RETRY},
            )
            return True
        if verdict == "unknown":
            self._defer_for_slot(tx_hash, reason=f"payout cap unevaluated: {why}")
            return True
        return False

    def _manual_retry_balance_gate(self, tx_hash: str, ait_amount: Decimal) -> bool:
        """Coverage-only gate for a manual payout retry (#5029).

        The cap is policy for automated deposits; the operator sizing a
        manual payout IS the policy. What remains is physics: the float
        must cover amount + one fee headroom on the committed-aware
        available balance, or the signed envelope reverts on-chain and
        burns a nonce and fee for nothing. Both shortfall and an
        unreadable balance defer without spending retry budget — a topped-up
        float re-attempts next pass, and the low-float / balance-visibility
        alerts already page for both causes. Terminal failure stays the
        operator's deliberate write-off, never the sweep's verdict on a
        payout the operator sized themselves.
        """
        balance = self._payout_wallet_balance()
        if balance is None:
            self._defer_for_slot(tx_hash, reason="manual payout retry: balance unknown — coverage unevaluated")
            return True
        committed_units = ait_to_units(
            sum_committed_ait(exclude_tx_hash=tx_hash, shared_mint_account=self.shared_mint_account)
        )
        available = max(0, balance - committed_units - DEFAULT_TX_FEE_UNITS)
        if Decimal(ait_to_units(ait_amount)) > available:
            self._defer_for_slot(
                tx_hash,
                reason=(
                    f"manual payout retry: float does not cover {ait_amount} AIT "
                    f"(available {available} units) — awaiting top-up"
                ),
            )
            return True
        return False

    def _submit_payout(self, tx_hash: str, ait_recipient: str, ait_amount: Decimal, **price_fields: str | None) -> bool:
        """Build, sign, persist and broadcast a payout for an existing row.

        Ledger-first: the signed envelope (and its derived hash) is on
        disk before it can hit the mempool. A crash between POST and any
        later update can never leave an untracked payout, and recovery
        rebroadcasts this exact envelope instead of re-signing. Returns
        False when no transaction could be built (caller decides retry).
        """
        transaction = self._build_signed_transfer(ait_recipient, ait_amount)
        if not transaction:
            return False
        ait_tx_hash = self._envelope_tx_hash(transaction)
        # CAS (#1839): only a still-payable row may go SUBMITTED — a row the
        # wallet side (or an operator) already moved must not be resurrected
        # into a payout. Losing the race aborts BEFORE the envelope posts.
        if not update_deposit(
            tx_hash,
            ait_amount=str(ait_amount),
            signed_tx=json.dumps(transaction),
            envelope_hash=ait_tx_hash,
            submitted_height=self._head_height(),
            rebroadcast_count=0,
            ait_tx_hash=ait_tx_hash,
            status=BridgeDepositStatus.SUBMITTED,
            expected_statuses={BridgeDepositStatus.PENDING, BridgeDepositStatus.PENDING_RETRY},
            **price_fields,
        ):
            logger.warning(
                "Deposit %s payout aborted — row left PENDING/PENDING_RETRY before the SUBMITTED write; not posting",
                tx_hash,
            )
            return False
        posted = self._post_signed_tx(transaction)
        self._adopt_posted_hash(tx_hash, posted, ait_tx_hash)
        if posted:
            logger.info(
                "Payout for deposit %s broadcast as %s — awaiting %s-block seal",
                tx_hash,
                posted,
                self.payout_seal_depth,
            )
        else:
            update_deposit(
                tx_hash,
                error_message="Submit failed — awaiting rebroadcast",
                expected_statuses={BridgeDepositStatus.SUBMITTED},
            )
            if self._post_rejection_is_nonce_conflict():
                logger.critical(
                    "ALERT: payout %s for deposit %s rejected — nonce slot occupied (%s). "
                    "The sweep's auto-abandon proof owns recovery",
                    ait_tx_hash,
                    tx_hash,
                    (self._last_post_rejection or "")[:160],
                )
            else:
                logger.warning("Payout %s submit failed; sweep will rebroadcast the same envelope", ait_tx_hash)
        return True

    def _adopt_posted_hash(self, tx_hash: str, posted: str | None, derived: str) -> None:
        """Keep ait_tx_hash on the hash the chain actually reported.

        The RPC may normalize the envelope differently, making its returned
        hash — not our derived one — the key the chain/mempool stores the
        payout under. The seal probe and the abandon proof both look up
        ait_tx_hash, so leaving the derived hash there makes the row poll a
        hash that can never seal: the deposit stays SUBMITTED forever (and
        the abandon proof sees "not sealed" on a payout that already
        landed — the precondition for an unsafe re-sign). The derived
        envelope_hash stays as the envelope-integrity anchor.
        """
        if posted and canon_tx_hash(posted) != canon_tx_hash(derived):
            # a pure spelling variant (0x/case) of the same hash is not a
            # different hash — keep the derived one (#668)
            logger.warning("RPC returned hash %s differing from derived %s", posted, derived)
            update_deposit(tx_hash, ait_tx_hash=posted, expected_statuses={BridgeDepositStatus.SUBMITTED})

    def _post_rejection_is_nonce_conflict(self) -> bool:
        """True when the last RPC rejection was a nonce-slot occupation."""
        return bool(self._last_post_rejection and "nonce" in self._last_post_rejection.lower())

    def _mark_for_retry(self, tx_hash: str, error_message: str, expected_owner: str | None = None) -> bool:
        """Mark a deposit for retry instead of immediate failure.

        ``expected_owner`` (#3696) pins the CAS to rows this service owns —
        callers that just created the row pass ``"monitor"`` so a raced
        wallet-owned row is left alone.

        Returns True when a ledger row was actually updated. False means
        the CAS landed on zero rows — either the row does not exist yet
        (#5009: the processing error fired before ``create_deposit``, so
        without the caller holding the block cursor the inflow would never
        be scanned again) or it no longer sits in a retryable state.
        """
        from datetime import UTC, datetime, timedelta

        deposit = get_deposit(tx_hash)
        retry_count = (deposit.get("retry_count", 0) if deposit else 0) + 1
        max_retries = _MAX_PAYOUT_ATTEMPTS
        if retry_count >= max_retries:
            # Retries exhausted = funds received but not paid — alert, don't
            # let it disappear.
            logger.critical(
                "ALERT: deposit %s exhausted %s retries — funds received but not paid: %s",
                tx_hash,
                max_retries,
                error_message,
            )
            return update_deposit(
                tx_hash,
                status=BridgeDepositStatus.FAILED,
                error_message=error_message,
                retry_count=retry_count,
                next_retry_at=None,
                expected_statuses={
                    BridgeDepositStatus.PENDING,
                    BridgeDepositStatus.PROCESSING,
                    BridgeDepositStatus.PENDING_RETRY,
                },
                expected_owner=expected_owner,
            )
        # Exponential backoff: 30s, 2m, 10m, 1h, 4h
        backoff_seconds = [30, 120, 600, 3600, 14400]
        delay = backoff_seconds[min(retry_count - 1, len(backoff_seconds) - 1)]
        next_retry = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
        updated = update_deposit(
            tx_hash,
            status=BridgeDepositStatus.PENDING_RETRY,
            error_message=error_message,
            retry_count=retry_count,
            next_retry_at=next_retry,
            expected_statuses={
                BridgeDepositStatus.PENDING,
                BridgeDepositStatus.PROCESSING,
                BridgeDepositStatus.PENDING_RETRY,
            },
            expected_owner=expected_owner,
        )
        if updated:
            logger.warning(
                "Deposit %s marked PENDING_RETRY (attempt %s/%s, next in %ss): %s",
                tx_hash,
                retry_count,
                max_retries,
                delay,
                error_message,
            )
        else:
            logger.warning(
                "Deposit %s retry mark landed on zero rows — no row in a retryable state; "
                "the caller must not treat the deposit as queued",
                tx_hash,
            )
        return updated

    def process_retry_queue(self) -> None:
        """Re-attempt deposits in PENDING_RETRY status whose next_retry_at has passed.

        Price lock: the first computed ait_amount is authoritative — a retry
        pays exactly the stored amount and never reprices an already-priced
        deposit. Rows reach the recompute branch only when no price was ever
        recorded (oracle was down at first sight); that recompute is first
        pricing, not drift, and stores the prices it used for the audit trail.
        """
        deposits = get_deposits_for_retry()
        if not deposits:
            return
        logger.info("Retry queue: %s deposit(s) to re-attempt", len(deposits))
        for d in deposits:
            # One poisoned row must not abort the queue (#2826): an
            # uncaught exception here propagates out of the poll cycle and
            # starves every row behind it AND the SUBMITTED seal sweep —
            # every cycle, since the same row sorts first again. Contain
            # per deposit, re-queue it, and keep going.
            try:
                self._process_retry_deposit(d)
            except Exception:
                tx_hash = d.get("eth_tx_hash") if isinstance(d, dict) else None
                logger.exception("Retry queue: deposit %s failed unexpectedly — skipped this cycle", tx_hash)
                if tx_hash:
                    try:
                        self._mark_for_retry(str(tx_hash), "Unexpected error during retry processing")
                    except Exception:
                        logger.exception("Failed to mark retry deposit %s for retry", tx_hash)

    def _process_retry_deposit(self, d: dict) -> None:
        """Re-attempt one PENDING_RETRY row end to end. Raises on unexpected
        failure — the caller contains it per row (#2826)."""
        tx_hash = d["eth_tx_hash"]
        ait_recipient = d["ait_recipient"]
        priced_amount = self._reprice_retry_if_needed(d, tx_hash)
        if priced_amount is None:
            return
        try:
            ait_amount = Decimal(priced_amount)
            payable = ait_amount.is_finite() and ait_amount > 0
        except ArithmeticError:
            payable = False
        if not payable:
            # A stored amount_ait that cannot be paid (NaN, sNaN, negative,
            # non-numeric) is a poisoned row — re-queue it loudly instead
            # of letting Decimal() or the cap check kill the whole queue.
            self._mark_for_retry(tx_hash, f"stored amount_ait not payable: {priced_amount!r}")
            return
        if d.get("signed_tx"):
            # A payout envelope already exists — hand it to the
            # confirmation sweep. Re-signing would risk a double payout.
            # CAS (#1839): this flip runs BEFORE the admin lock, so an
            # operator write-off landing in the snapshot→write window
            # must win — a lost CAS means the row is already terminal.
            logger.info("Retry deposit %s already has a signed payout, moving to SUBMITTED", tx_hash)
            if not update_deposit(
                tx_hash,
                status=BridgeDepositStatus.SUBMITTED,
                expected_statuses={BridgeDepositStatus.PENDING_RETRY},
            ):
                logger.warning("Retry deposit %s not flipped to SUBMITTED — row moved on", tx_hash)
            return
        if self._retry_cap_gate(tx_hash, ait_amount, row_position=(str(d.get("created_at") or ""), tx_hash)):
            return
        # Same admin-lock serialization as first-sight payouts: the
        # in-flight probe → signed SUBMITTED row sequence below is
        # check-then-act and must not interleave with a manual-payout
        # running under the admin flock. Non-blocking — defer and let
        # the next cycle retry rather than stall the queue.
        lock_fd = try_admin_lock()
        if lock_fd is None:
            logger.info("Retry deposit %s deferred — admin mutation holds the ledger lock", tx_hash)
            self._defer_for_slot(tx_hash, reason="admin mutation in progress — payout slot locked")
            return
        try:
            self._submit_retry_payout(d, tx_hash, ait_recipient, ait_amount)
        finally:
            os.close(lock_fd)

    def _reprice_retry_if_needed(self, d: dict, tx_hash: str) -> str | None:
        """Return the authoritative ait_amount string for a retry row, or
        None when this pass already resolved it (re-queued or moved on).

        Price lock: the first computed ait_amount is authoritative — a retry
        pays exactly the stored amount and never reprices an already-priced
        deposit. Rows reach the recompute branch only when no price was ever
        recorded (oracle was down at first sight); that recompute is first
        pricing, not drift, and stores the prices it used for the audit trail.
        """
        ait_amount_str = d.get("ait_amount")
        # '0' means never priced — create_deposit writes amount_ait='0'
        # before the oracle answer lands; a missing/unparseable value is
        # the same state. Either way this is *first* pricing, not a
        # reprice of an already-locked amount.
        try:
            v = Decimal(str(ait_amount_str))
            priced = v.is_finite() and v > 0
        except ArithmeticError:
            priced = False
        if priced:
            return str(ait_amount_str)
        # Price was unavailable when first seen — first pricing now
        # from the stored ETH amount rather than marking FAILED
        # (funds were received; this is a temporary failure, not
        # permanent). Fetch prices explicitly so the row records
        # which inputs produced the amount.
        try:
            eth_usd, ait_usd = self._fetch_fresh_prices()
        # the fetch never touches row data — a raise here is the oracle or
        # its transport, an environmental outage (#5025): defer free
        except Exception as e:  # noqa: BLE001
            logger.error("Retry %s price fetch error: %s", tx_hash, e)
            self._defer_for_outage(tx_hash, cause="price_oracle", detail=f"price oracle error — payout pricing deferred: {e}")
            return None
        if eth_usd is None or ait_usd is None:
            # #5025: missing/stale price = outage — defer without spending
            # the budget or a >72.5-minute outage fails the row for good.
            self._defer_for_outage(
                tx_hash, cause="price_oracle", detail="price oracle still unavailable — payout pricing deferred"
            )
            return None
        try:
            ait_amount = self.calculate_ait_amount(Decimal(d["eth_amount"]), eth_usd=eth_usd, ait_usd=ait_usd)
        # row-data arithmetic (corrupt eth_amount) is a genuine row failure
        # — it keeps spending the budget and ends after five attempts
        except Exception as e:  # noqa: BLE001
            logger.error("Retry %s price recalculation error: %s", tx_hash, e)
            self._mark_for_retry(tx_hash, f"Price recalculation error: {e}")
            return None
        if not ait_amount:
            # Prices answered yet no payable amount came out — broken row
            # or an insane feed, not an outage: the budget still binds.
            self._mark_for_retry(tx_hash, "price calculation produced no payable amount despite fresh prices")
            return None
        # #5025: this is FIRST pricing — the minimum gate first sight runs
        # must run here too, or a below-minimum deposit first seen during
        # an outage gets paid where the first-sight path rejects it.
        if ait_amount < self.min_ait_deposit:
            logger.warning(
                "Retry deposit %s: AIT amount %s below minimum %s, rejecting", tx_hash, ait_amount, self.min_ait_deposit
            )
            update_deposit(
                tx_hash,
                ait_amount=str(ait_amount),
                eth_usd_price=str(eth_usd) if eth_usd else None,
                ait_usd_price=str(ait_usd) if ait_usd else None,
                status=BridgeDepositStatus.FAILED,
                error_message=f"AIT amount {ait_amount} below minimum {self.min_ait_deposit}",
                expected_statuses={BridgeDepositStatus.PENDING_RETRY},
            )
            logger.critical(
                "ALERT: deposit %s permanently FAILED — first priced on the retry path and below minimum payout", tx_hash
            )
            return None
        ait_amount_str = str(ait_amount)
        update_deposit(
            tx_hash,
            ait_amount=ait_amount_str,
            eth_usd_price=str(eth_usd) if eth_usd else None,
            ait_usd_price=str(ait_usd) if ait_usd else None,
            expected_statuses={BridgeDepositStatus.PENDING_RETRY},
        )
        return ait_amount_str

    def _submit_retry_payout(self, d: dict, tx_hash: str, ait_recipient: str, ait_amount: Decimal) -> None:
        """Build, CAS-record, and post one retry payout. Runs under the admin
        lock; every failure path re-queues or keeps SUBMITTED for the sweep —
        nothing here broadcasts twice."""
        if self._payout_in_flight():
            self._defer_for_slot(tx_hash)
            return
        logger.info("Retrying deposit %s: %s AIT to %s", tx_hash, ait_amount, ait_recipient)
        try:
            transaction = self._build_signed_transfer(ait_recipient, ait_amount)
            payout_hash = self._envelope_tx_hash(transaction) if transaction else None
        except Exception:
            # One bad row must not kill the queue — re-queue it and
            # continue with the rest. Nothing was broadcast, so a fresh
            # attempt next pass is safe.
            logger.exception("Retry %s: payout build failed unexpectedly", tx_hash)
            transaction, payout_hash = None, None
        if not transaction or not payout_hash:
            self._resolve_build_failure(tx_hash, "Retry: failed to build signed payout")
            return
        if not update_deposit(
            tx_hash,
            signed_tx=json.dumps(transaction),
            envelope_hash=payout_hash,
            submitted_height=self._head_height(),
            rebroadcast_count=0,
            ait_tx_hash=payout_hash,
            status=BridgeDepositStatus.SUBMITTED,
            retry_count=d.get("retry_count", 0),
            expected_statuses={BridgeDepositStatus.PENDING_RETRY},
        ):
            # Lost the CAS — the row moved on (write-off, wallet-side
            # completion, …). Posting now would pay a row another
            # writer already settled or killed.
            logger.warning("Retry deposit %s SUBMITTED write lost CAS — row moved on; not posting", tx_hash)
            return
        posted = self._post_signed_tx(transaction)
        # Same fix-up as _submit_payout: the seal probe keys on
        # ait_tx_hash, so it must hold the hash the chain reported.
        self._adopt_posted_hash(tx_hash, posted, payout_hash)
        if posted:
            logger.info("Retry payout for deposit %s broadcast as %s", tx_hash, posted)
        else:
            # Stay SUBMITTED — the sweep rebroadcasts the same envelope.
            update_deposit(
                tx_hash,
                error_message="Retry submit failed — awaiting rebroadcast",
                expected_statuses={BridgeDepositStatus.SUBMITTED},
            )
            if self._post_rejection_is_nonce_conflict():
                self._float_alert(
                    f"retry_nonce:{tx_hash}",
                    f"ALERT: retry payout {payout_hash} for deposit {tx_hash} rejected — "
                    f"nonce slot occupied ({(self._last_post_rejection or '')[:160]}). "
                    "The sweep's auto-abandon proof owns recovery",
                )

    def process_submitted_deposits(self) -> None:
        """Confirm or rebroadcast payouts whose deposits are SUBMITTED.

        COMPLETED requires the payout sealed PAYOUT_SEAL_DEPTH deep. A
        payout that vanished from the mempool without sealing is rebroadcast
        with the stored envelope — identical signature, identical hash. A
        payout that sealed but failed at apply is dead by revert (no value
        moved): the sweep auto-abandons it once the nonce-slot proof holds,
        and only an unproven row stays SUBMITTED for the operator (#2830).
        """
        deposits = get_submitted_deposits()
        if not deposits:
            return
        head = self._head_height()
        for d in deposits:
            if self._triage_submitted_deposit(d, head):
                continue
            # One poisoned row must not abort the sweep (#3698): an
            # uncaught raise here ends the poll cycle's try block, so
            # _fail_orphaned_manual_payouts/_check_queue_health/
            # _check_stranded_deposits are skipped every cycle the fault
            # persists. Contain per row like process_retry_queue (#2826).
            try:
                self._rebroadcast_if_stale(d, head)
            except Exception:
                tx_hash = d.get("eth_tx_hash") if isinstance(d, dict) else None
                logger.exception(
                    "Submitted sweep: deposit %s rebroadcast failed unexpectedly — skipped this cycle",
                    tx_hash,
                )

    def _probe_payout_status(self, payout_hash: str) -> tuple[int | None, bool]:
        """Fetch the payout tx status; returns (sealed_height, failed_on_chain).
        A fetch failure leaves both unset — the payout stays SUBMITTED."""
        try:
            resp = self._rpc_http().get(f"{self.blockchain_rpc_url}/rpc/transaction/{payout_hash}", timeout=5)
            if resp.status_code == 200:
                body = resp.json()
                sealed_height = body.get("block_height")
                st = (body.get("status") or "").lower()
                failed = bool(st and st not in ("pending", "confirmed", "success", ""))
                return sealed_height, failed
        # status probe — a fetch failure leaves the payout SUBMITTED
        except Exception as e:  # noqa: BLE001
            logger.warning("payout status fetch failed for %s: %s", payout_hash, e)
        return None, False

    def _triage_submitted_deposit(self, d: dict, head: int | None) -> bool:
        """Seal/abandon triage for one SUBMITTED deposit; True when the row
        was resolved this pass (completed, alerted, abandoned, or skipped)."""
        tx_hash = d["eth_tx_hash"]
        payout_hash = d.get("ait_tx_hash")
        signed_raw = d.get("signed_tx")
        if not signed_raw:
            # Corrupt row — signed with an unknown key shape we cannot
            # rebroadcast; alert rather than guess. Throttled (#1706):
            # the row stays SUBMITTED, so an unthrottled critical would
            # repeat every poll cycle forever.
            self._float_alert(
                f"submitted_no_env:{tx_hash}",
                f"ALERT: deposit {tx_hash} is SUBMITTED with no stored envelope",
            )
            return True
        sealed_height = None
        failed_on_chain = False
        if payout_hash:
            sealed_height, failed_on_chain = self._probe_payout_status(payout_hash)
        if failed_on_chain:
            # A sealed-FAILED apply verdict moved no value, so the envelope
            # is dead by revert — but only the nonce-slot proof can say
            # WHICH tx consumed the slot (#2830). Alert for visibility,
            # then fall through to abandon_payout like any stuck row.
            self._float_alert(
                f"submitted_failed:{tx_hash}",
                f"ALERT: payout {payout_hash} for deposit {tx_hash} sealed with failed status — "
                "auto-abandon re-queues it once the nonce proof holds",
            )
        elif sealed_height and head and head - int(sealed_height) >= self.payout_seal_depth:
            # CAS (#1839): a write-off/abandon landing since the snapshot
            # must not be flipped back to COMPLETED by a stale read.
            if update_deposit(
                tx_hash,
                status=BridgeDepositStatus.COMPLETED,
                error_message="",
                expected_statuses={BridgeDepositStatus.SUBMITTED},
            ):
                logger.info("Payout %s sealed at height %s — deposit %s COMPLETED", payout_hash, sealed_height, tx_hash)
            else:
                logger.info("Deposit %s left SUBMITTED before seal write — skipping COMPLETED", tx_hash)
            return True
        # The abandon proof, automated: if the payout account's chain
        # nonce has passed the envelope's nonce and the envelope hash is
        # not sealed, the envelope can never land — free the row for a
        # fresh ledger-first payout instead of rebroadcasting a dead
        # envelope until the counter runs out.
        abandoned, why = self.abandon_payout(tx_hash)
        if abandoned:
            logger.warning("Sweep auto-abandoned stuck payout for deposit %s — %s", tx_hash, why)
            return True
        # A sealed-failed row the proof cannot clear stays SUBMITTED and
        # alerted — resolved for this pass: rebroadcasting a dead envelope
        # helps nothing. Everything else falls through to rebroadcast.
        return failed_on_chain

    def _rebroadcast_if_stale(self, d: dict, head: int | None) -> None:
        """Rebroadcast the stored envelope once the seal window has passed.
        Every skip path leaves the row SUBMITTED for the next poll."""
        tx_hash = d["eth_tx_hash"]
        payout_hash = d.get("ait_tx_hash")
        signed_raw = d.get("signed_tx")
        # Not sealed deep enough (or not sealed at all). A NULL
        # submitted_height means the sign-time head fetch failed —
        # unknown age must read as OLDEST, not as "now": falling back
        # to the current head would keep the row inside the seal
        # window forever and it would never be rebroadcast (#1436,
        # same defect class as the stuck-payout alert below). A
        # successful rebroadcast writes the real height back.
        submitted_height = int(d.get("submitted_height") or 0)
        rebroadcast_count = int(d.get("rebroadcast_count") or 0)
        if head is None:
            return  # can't judge distance — try next poll
        if head - int(submitted_height) <= self.rebroadcast_blocks:
            return  # still within the seal window
        if rebroadcast_count >= self.max_rebroadcasts:
            self._float_alert(
                f"submitted_unsealed:{tx_hash}",
                f"ALERT: payout {payout_hash} for deposit {tx_hash} unsealed after "
                f"{rebroadcast_count} rebroadcasts — staying SUBMITTED",
            )
            return
        # Fresh status check before rebroadcast (#1839): the snapshot `d`
        # may be stale — an operator write-off (--envelope-dead) or
        # abandon landing since would make this POST pay a dead row.
        current = get_deposit(tx_hash)
        if not current or current.get("status") != BridgeDepositStatus.SUBMITTED.value:
            logger.info("Deposit %s left SUBMITTED since snapshot — skipping rebroadcast", tx_hash)
            return
        envelope = json.loads(signed_raw)
        derived = self._envelope_tx_hash(envelope)
        expected = d.get("envelope_hash") or d.get("ait_tx_hash")
        # compare canonicalized — the stored hash keeps whatever
        # spelling the RPC returned (#668)
        if expected and canon_tx_hash(derived) != canon_tx_hash(expected):
            logger.error("Stored envelope hash mismatch for %s (expected %s) — refusing rebroadcast", derived, expected)
            return
        # Serialize against admin mutations (#1918): the fresh-check →
        # POST → count-write sequence is check-then-act — an admin command
        # holding the ledger lock could write-off or abandon the row
        # between the re-check and the POST, and this rebroadcast would
        # then pay a dead row. Non-blocking like the payout paths: a held
        # lock defers the rebroadcast to the next poll.
        lock_fd = try_admin_lock()
        if lock_fd is None:
            logger.info("Deposit %s rebroadcast deferred — admin mutation holds the ledger lock", tx_hash)
            return
        try:
            posted = self._post_signed_tx(envelope)
            new_count = rebroadcast_count + 1
            if posted:
                # #1721: the chain's tx hash differs from the client-derived
                # envelope hash — adopt whatever the RPC reported here too,
                # or the seal probe keeps polling a hash that can never
                # resolve and the abandon proof "proves" a landed payout dead.
                self._adopt_posted_hash(tx_hash, posted, derived)
                logger.warning(
                    "Rebroadcast unsealed payout %s for deposit %s (attempt %s) — identical envelope",
                    payout_hash,
                    tx_hash,
                    new_count,
                )
                update_deposit(
                    tx_hash,
                    rebroadcast_count=new_count,
                    submitted_height=head,
                    error_message="",
                    expected_statuses={BridgeDepositStatus.SUBMITTED},
                )
            else:
                update_deposit(
                    tx_hash,
                    rebroadcast_count=new_count,
                    error_message="Rebroadcast failed",
                    expected_statuses={BridgeDepositStatus.SUBMITTED},
                )
                if self._post_rejection_is_nonce_conflict():
                    self._float_alert(
                        f"rebroadcast_nonce:{tx_hash}",
                        f"ALERT: rebroadcast of payout {payout_hash} for deposit {tx_hash} rejected — "
                        f"nonce slot occupied ({(self._last_post_rejection or '')[:160]}). "
                        "Auto-abandon will re-queue the deposit once the nonce proof holds",
                    )
        finally:
            os.close(lock_fd)

    def _account_nonce(self, address: str) -> int | None:
        """On-chain nonce of an account from the local RPC."""
        try:
            import httpx

            resp = self._rpc_http().get(f"{self.blockchain_rpc_url}/rpc/account/{address}", timeout=5)
            if resp.status_code == 200:
                nonce = parse_account_nonce(resp.json())
                if nonce is None:
                    # Malformed ≠ nonce 0: report unreadable so the abandon
                    # proof refuses rather than comparing against a lie.
                    logger.warning("account nonce fetch returned malformed payload for %s", address)
                return nonce
        except (httpx.HTTPError, AttributeError, TypeError, ValueError) as e:
            logger.warning("account nonce fetch failed for %s: %s", address, e)
        return None

    @staticmethod
    def _addr_key(addr: object) -> str:
        """Case/``0x``-insensitive address key for on-chain comparisons."""
        s = str(addr or "").strip().lower()
        return s[2:] if s.startswith("0x") else s

    @staticmethod
    def _chain_tx_matches_envelope(row: dict, envelope: dict) -> bool:
        """True when a chain transaction row IS the stored payout envelope.

        The chain's tx hash can differ from the client-derived envelope hash
        (#1721 — the server injects ``value`` before hashing), so content —
        not hash — is the identity proof. Only fields the server preserves
        verbatim may disqualify: a false negative here is the dangerous
        direction (a landed payout judged dead → double payment).
        """

        def _i(v: object) -> int | None:
            try:
                return int(v)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return None

        env_type = str(envelope.get("type") or "TRANSFER").upper()
        if str(row.get("type") or "TRANSFER").upper() != env_type:
            return False
        if BridgeMonitor._addr_key(row.get("sender")) != BridgeMonitor._addr_key(envelope.get("from")):
            return False
        if BridgeMonitor._addr_key(row.get("recipient")) != BridgeMonitor._addr_key(envelope.get("to")):
            return False
        env_amount = _i(envelope.get("amount"))
        row_amount = _i(row.get("value"))
        if row_amount is None:
            row_amount = _i((row.get("payload") or {}).get("amount"))
        if env_amount is None or row_amount is None or env_amount != row_amount:
            return False
        env_fee = _i(envelope.get("fee"))
        row_fee = _i(row.get("fee"))
        if env_fee is not None and row_fee is not None and env_fee != row_fee:
            return False
        return True

    _PAYOUT_TX_PAGE_SIZE = 500
    # 20 pages = 10k account transactions of history — far beyond any real
    # payout account; exceeding it fails closed like the old page cap did.
    _PAYOUT_TX_MAX_PAGES = 20

    def _payout_account_tx_page(self, before_id: int | None) -> list[dict] | None:
        """One newest-first page of payout-account transactions, or None on failure."""
        try:
            params: dict[str, str | int] = {"sender": self.genesis_wallet_address, "limit": self._PAYOUT_TX_PAGE_SIZE}
            if before_id is not None:
                params["before_id"] = before_id
            resp = self._rpc_http().get(
                f"{self.blockchain_rpc_url}/rpc/transactions",
                params=params,
                timeout=10,
            )
            if resp.status_code != 200:
                logger.warning("payout account tx query failed: HTTP %s", resp.status_code)
                return None
            rows = resp.json()
            return rows if isinstance(rows, list) else None
        # probe boundary — None fails closed
        except Exception as e:  # noqa: BLE001
            logger.warning("payout account tx query failed: %s", e)
            return None

    def _payout_account_txs(self, need_nonce: int | None = None) -> list[dict] | None:
        """Payout-account transactions covering ``need_nonce``, or None on failure.

        ``/rpc/transactions?sender=`` is the only read that identifies WHICH
        transaction consumed a nonce slot — the tx-hash probes cannot, because
        the stored ``ait_tx_hash`` may be a client-derived hash the chain
        never indexed (#1721). The endpoint pages newest-first with
        ``before_id``; a full 500-row page used to mean "incomplete → None"
        forever once the account had 500 transactions (#3697). Now a full
        page is accepted as soon as the fetched sealed history reaches back
        to ``need_nonce`` (minimum sealed nonce <= it), and older pages are
        walked with ``before_id`` otherwise. Returns None (never a partial
        guess) when the answer is unavailable, the page walk exceeds
        ``_PAYOUT_TX_MAX_PAGES``, or ``need_nonce`` is None and a page comes
        back full — callers fail closed.
        """
        rows: list[dict] = []
        before_id: int | None = None
        for _ in range(self._PAYOUT_TX_MAX_PAGES):
            page = self._payout_account_tx_page(before_id)
            if page is None:
                return None
            rows.extend(page)
            if len(page) < self._PAYOUT_TX_PAGE_SIZE:
                # Short or empty page: the account's whole history is fetched.
                return rows
            if need_nonce is None:
                # Caller needs complete history and the page is full — the
                # slot occupant may sit on an unfetched page.
                logger.warning("payout account tx query hit the 500-row page cap — slot proof incomplete")
                return None
            sealed_nonces = [
                n for r in rows if r.get("block_height") is not None for n in [self._row_nonce(r)] if n is not None
            ]
            if sealed_nonces and min(sealed_nonces) <= need_nonce:
                return rows
            ids = [r.get("transaction_id") for r in page]
            ids = [i for i in ids if isinstance(i, int)]
            if not ids:
                logger.warning("payout account tx page lacks transaction_id cursors — slot proof incomplete")
                return None
            before_id = min(ids)
        logger.warning(
            "payout account tx history exceeded %d pages — slot proof incomplete",
            self._PAYOUT_TX_MAX_PAGES,
        )
        return None

    @staticmethod
    def _row_nonce(row: dict) -> int | None:
        try:
            n = int(row.get("nonce"))
        except (TypeError, ValueError):
            return None
        return n

    def _nonce_slot_verdict(self, envelope: dict) -> tuple[str, dict | None]:
        """What consumed the envelope's nonce slot on chain.

        ``chain_nonce > env_nonce`` proves SOME transaction from the payout
        account sealed at ``env_nonce`` — the question the hash probes cannot
        answer is whether that transaction is THIS envelope (#1721).

        Returns ``("ours", row)`` when a sealed tx matching the envelope
        content sits at its nonce — the payout landed (confirmed or
        sealed-failed) under whatever hash the chain assigned.
        ``("other", row)`` when a *different* confirmed tx holds the slot —
        the envelope can never land. ``("unknown", None)`` when the slot
        occupant cannot be identified; callers must fail closed.
        """
        env_nonce = self._row_nonce(envelope)
        if env_nonce is None or env_nonce < 0:
            return "unknown", None
        rows = self._payout_account_txs(need_nonce=env_nonce)
        if rows is None:
            return "unknown", None
        slot = [r for r in rows if self._row_nonce(r) == env_nonce and r.get("block_height") is not None]
        for r in slot:
            if self._chain_tx_matches_envelope(r, envelope):
                return "ours", r
        confirmed = [r for r in slot if str(r.get("status") or "").lower() in ("confirmed", "success")]
        if confirmed:
            return "other", confirmed[0]
        return "unknown", None

    def _tx_on_chain(self, tx_hash: str) -> bool | None:
        """True if tx_hash is sealed in a block, False if absent/mempool, None if unknown."""
        try:
            import httpx

            resp = self._rpc_http().get(f"{self.blockchain_rpc_url}/rpc/transaction/{tx_hash}", timeout=5)
            if resp.status_code == 200:
                return resp.json().get("block_height") is not None
            if resp.status_code == 404:
                return False
        except (httpx.HTTPError, AttributeError, TypeError, ValueError) as e:
            logger.warning("tx status fetch failed for %s: %s", tx_hash, e)
        return None

    def _abandon_block_reason(self, tx_hash: str, d: dict, envelope: dict, env_nonce: int) -> str | None:
        """Why a nonce-passed SUBMITTED payout must NOT be abandoned — or None.

        Runs only after the account nonce has passed the envelope nonce, so
        SOME transaction from the payout account sealed at ``env_nonce``.
        Two witnesses, cheapest first:

        1. Hash probes on every spelling the ledger holds — ``ait_tx_hash``
           may be a stale client-derived value (#1721), so ``envelope_hash``
           and the freshly derived hash get probed too. Any sealed hit
           refuses outright.
        2. The authoritative proof — ``_nonce_slot_verdict`` identifies
           WHICH transaction consumed the nonce slot by content. "ours"
           means the envelope landed under the hash the chain assigned
           (adopted into ``ait_tx_hash`` so the seal probe resolves);
           "other" means a different confirmed tx holds the slot and the
           envelope is dead; anything less fails closed.
        """
        probe_hashes = {
            canon_tx_hash(h) for h in (d.get("ait_tx_hash"), d.get("envelope_hash"), self._envelope_tx_hash(envelope)) if h
        }
        for h in probe_hashes:
            if self._tx_on_chain(h):
                _, hash_failed = self._probe_payout_status(h)
                if not hash_failed:
                    return f"payout {h} IS sealed on chain — the deposit will complete normally; refusing"
                # Sealed under a held spelling but FAILED at apply: the
                # revert moved no value, so the envelope is dead — the
                # nonce-slot verdict below still has to prove the slot
                # holder is this envelope before re-signing is allowed.
        verdict, slot_tx = self._nonce_slot_verdict(envelope)
        if verdict == "ours":
            slot_status = str((slot_tx or {}).get("status") or "").lower()
            if slot_status not in ("", "pending", "confirmed", "success"):
                # Our envelope sealed-FAILED at its nonce slot: the apply
                # verdict rejected it, no value moved, the nonce is spent
                # — dead by revert and safe to re-sign (#2830). Confirmed,
                # pending or unknown status still refuses: funds may have
                # moved and re-signing is the #1721 double-payment.
                return None
            # The envelope landed under a hash the ledger may never have
            # recorded. Re-signing here is the double-payment #1721
            # demonstrated twice on-chain.
            landed_hash = str((slot_tx or {}).get("tx_hash") or "")
            if landed_hash and canon_tx_hash(landed_hash) != canon_tx_hash(d.get("ait_tx_hash") or ""):
                update_deposit(tx_hash, ait_tx_hash=landed_hash, expected_statuses={BridgeDepositStatus.SUBMITTED})
                logger.warning(
                    "Deposit %s: adopted on-chain payout hash %s (stored %s was stale)",
                    tx_hash,
                    landed_hash,
                    d.get("ait_tx_hash"),
                )
            return (
                f"payout envelope IS on chain as {landed_hash} at nonce {env_nonce} "
                "— the deposit will complete normally; refusing to re-sign"
            )
        if verdict != "other":
            return (
                "cannot prove which transaction consumed the envelope's nonce slot "
                "(account tx query unavailable or incomplete) — refusing to re-sign"
            )
        return None

    def abandon_payout(self, tx_hash: str) -> tuple[bool, str]:
        """Abandon a stuck SUBMITTED payout so it may be re-signed.

        Re-signing is only safe when the stored envelope can no longer
        land, which requires BOTH: the payout account's on-chain nonce
        has already passed the envelope's nonce, AND the transaction that
        consumed that nonce slot is proven NOT to be this envelope.

        #1721: ``ait_tx_hash`` may hold the client-derived hash the chain
        never indexed (rebroadcast never adopted the posted hash, or the
        process died between POST-ack and the adopt write), so "hash not
        sealed" alone proves nothing — a landed envelope looked dead and
        the sweep double-paid. The slot-content proof in
        ``_nonce_slot_verdict`` is the authoritative check; the hash probes
        remain as a cheap early exit and extra witness.
        """
        d = get_deposit(tx_hash)
        if not d:
            return False, f"no deposit row {tx_hash}"
        if d.get("status") != BridgeDepositStatus.SUBMITTED.value:
            return False, f"deposit {tx_hash} is {d.get('status')}, not submitted"
        signed_raw = d.get("signed_tx")
        if not signed_raw:
            return False, f"deposit {tx_hash} has no stored envelope"
        try:
            envelope = json.loads(signed_raw)
            env_nonce = int(envelope.get("nonce", -1))
        except (ValueError, TypeError, AttributeError) as e:
            return False, f"deposit {tx_hash} has an unreadable stored envelope ({e}) — refusing"
        if env_nonce < 0:
            # nonce=0 is a real first-send nonce; anything negative means the
            # envelope carries no usable nonce, so the "account nonce passed
            # the envelope nonce" proof cannot hold — refuse, don't skip it.
            return False, f"deposit {tx_hash} envelope has no usable nonce ({env_nonce}) — refusing"
        payout_hash = d.get("ait_tx_hash") or d.get("envelope_hash") or self._envelope_tx_hash(envelope)
        chain_nonce = self._account_nonce(self.genesis_wallet_address)
        if chain_nonce is None:
            return False, "cannot read payout account nonce — refusing"
        if chain_nonce <= env_nonce:
            return False, (
                f"payout account nonce {chain_nonce} has not passed envelope nonce {env_nonce} "
                "— the envelope can still land; refusing to re-sign"
            )
        reason = self._abandon_block_reason(tx_hash, d, envelope, env_nonce)
        if reason is not None:
            return False, reason
        # The envelope can never land: a different confirmed transaction
        # holds its nonce slot and no hash spelling is sealed. Free the row
        # for a fresh payout — the retry path builds it ledger-first. The
        # envelope fields are cleared (empty string = falsy) so no path
        # hands the dead envelope back to the sweep. The SUBMITTED CAS
        # (#1839) arbitrates a writer that moved the row since the read.
        return self._abandon_outcome_write(tx_hash, payout_hash, chain_nonce, env_nonce, d)

    def _abandon_outcome_write(
        self, tx_hash: str, payout_hash: str, chain_nonce: int, env_nonce: int, d: dict
    ) -> tuple[bool, str]:
        """Persist a proven-dead abandon: PENDING_RETRY, or terminal FAILED
        once the shared payout-attempt budget is spent (#3039).

        A successful abandon is a spent payout attempt — the dead envelope
        consumed a nonce (and, when it sealed-failed at apply, a fee)
        without paying. Spending one unit of the retry budget per abandon
        makes the abandon→requeue→re-sign→fail cycle terminate at FAILED +
        alert instead of looping forever and head-of-line blocking every
        payout queued behind it. The SUBMITTED CAS (#1839) arbitrates a
        writer that moved the row since the proof read.
        """
        retry_count = int(d.get("retry_count") or 0) + 1
        budget_exhausted = retry_count >= _MAX_PAYOUT_ATTEMPTS
        if budget_exhausted:
            error_message = (
                f"Payout attempt budget exhausted ({retry_count}/{_MAX_PAYOUT_ATTEMPTS}) — "
                f"abandoned payout {payout_hash} (account nonce {chain_nonce} > envelope nonce "
                f"{env_nonce}); funds received but not paid — resolve via write-off/manual-payout"
            )
        else:
            error_message = (
                f"Abandoned payout {payout_hash}: account nonce {chain_nonce} > envelope nonce {env_nonce}, "
                "envelope not sealed — safe to re-sign"
            )
        if not update_deposit(
            tx_hash,
            signed_tx="",
            envelope_hash="",
            ait_tx_hash="",
            status=BridgeDepositStatus.FAILED if budget_exhausted else BridgeDepositStatus.PENDING_RETRY,
            expected_statuses={BridgeDepositStatus.SUBMITTED},
            error_message=error_message,
            retry_count=retry_count,
            clear_fields=["next_retry_at"],
        ):
            return False, f"deposit {tx_hash} left SUBMITTED before the abandon write — refusing"
        if budget_exhausted:
            logger.critical(
                "ALERT: deposit %s payout attempt budget exhausted (%s/%s) — funds received but not paid: %s",
                tx_hash,
                retry_count,
                _MAX_PAYOUT_ATTEMPTS,
                error_message,
            )
            return True, f"payout {payout_hash} abandoned; deposit {tx_hash} FAILED — retry budget exhausted"
        return (
            True,
            f"payout {payout_hash} abandoned (attempt {retry_count}/{_MAX_PAYOUT_ATTEMPTS}); "
            f"deposit {tx_hash} queued for a fresh payout",
        )


def main() -> None:
    """Main entry point."""
    monitor = BridgeMonitor()
    asyncio.run(monitor.run())


if __name__ == "__main__":
    main()
