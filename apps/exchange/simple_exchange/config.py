"""AITBC simple-exchange runtime configuration (no secrets).

Values are read from the environment or from `/etc/aitbc/blockchain.env` via
`python-dotenv`. No private keys, seeds, or API tokens are stored in this file.
"""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path
from dataclasses import dataclass
from typing import Any

_logger = logging.getLogger(__name__)

# Expected failure surface for the best-effort env-file load below: missing
# dotenv (ImportError), unreadable/missing file (OSError), and data-shape
# errors. RuntimeError covers abort-style raises that must keep propagating
# semantics for anything outside this set; genuine BaseExceptions still do.
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    TypeError,
    AttributeError,
    RuntimeError,
)


@dataclass(frozen=True)
class BridgeConfig:
    """Public bridge configuration used by handlers.

    The custodian model is the current default: ETH->AIT deposits are accepted
    by a hub-controlled deposit address. Multisig custody is governed by
    ``multisig_threshold`` + ``signers`` — withdrawal verification reads those
    directly. #3078 removed the ``custodian``/``multisig_enabled`` booleans:
    they fed status output only and their env vars (BRIDGE_CUSTODIAN_MODE,
    BRIDGE_MULTISIG_ENABLED) switched nothing.
    """

    bridge_eth_address: str = ""
    bridge_contract_address: str = ""
    deposit_enabled: bool = True
    withdraw_enabled: bool = False
    multisig_threshold: int = 0
    signers: tuple[str, ...] = ()
    safe_address: str = ""
    fee_rate: float = 0.005
    min_eth_deposit: str = "0.001"
    eth_network: str = "sepolia"

    @property
    def status_message(self) -> str:
        if self.bridge_contract_address:
            return "Bridge contract deployed on-chain"
        if self.bridge_eth_address:
            return "Bridge configured in trusted-custodian mode; contract not deployed"
        return "Bridge not configured; set BRIDGE_ETH_ADDRESS or deploy a contract"

    def as_status(self) -> dict[str, Any]:
        return {
            "bridge": "CrossChainBridge",
            "status": "deployed" if self.bridge_contract_address else "configured",
            "direction": "ETH -> AIT (deposits only)",
            "supported_chains": ["ethereum", "aitbc"],
            "deposit_address": self.bridge_eth_address or None,
            "withdraw_address": None,
            "withdraw_enabled": self.withdraw_enabled,
            "fee_rate": self.fee_rate,
            "contract_address": self.bridge_contract_address or None,
            "multisig_threshold": self.multisig_threshold,
            "multisig_signers_count": len(self.signers),
            "safe_address": self.safe_address or None,
            "message": self.status_message,
            "note": ("Withdrawals (AIT -> ETH) are currently disabled. Only ETH deposits to AIT are supported."),
        }


def _env_list(name: str, default: str = "") -> tuple[str, ...]:
    value = os.getenv(name, default)
    if not value:
        return ()
    return tuple(s.strip() for s in value.replace(";", ",").split(",") if s.strip())


def _load_bridge_config() -> BridgeConfig:
    # Do not load a shared env file.  The aitbc-exchange systemd unit uses
    # EnvironmentFile=/etc/aitbc/%N.env, so bridge variables are already in the
    # process environment.  During tests conftest sets AITBC_SKIP_ENV_FILES=1;
    # honour it so we do not leak /etc/aitbc/blockchain.env values (e.g.
    # BLOCKCHAIN_RPC_URL) into other service Settings objects.
    if os.getenv("AITBC_SKIP_ENV_FILES") != "1":
        try:
            from dotenv import load_dotenv

            # Best-effort load of an exchange-specific env file.  The operator
            # may set BRIDGE_ENV_FILE; otherwise we try the service env file.
            env_file = os.getenv("BRIDGE_ENV_FILE", "/etc/aitbc/aitbc-exchange.env")
            if Path(env_file).exists():
                load_dotenv(env_file, override=False)
        except _OPS_ERRORS:
            _logger.debug("bridge env file load failed", exc_info=True)

    threshold_raw = os.getenv("BRIDGE_MULTISIG_THRESHOLD", "0")
    try:
        threshold = int(threshold_raw)
    except ValueError:
        threshold = 0

    signers = _env_list("BRIDGE_SIGNERS", "")
    if not signers and os.getenv("BRIDGE_MULTISIG_SIGNERS"):
        signers = _env_list("BRIDGE_MULTISIG_SIGNERS", "")
    if not signers and os.getenv("BRIDGE_MULTISIG_VALIDATORS"):
        # #3235: hub's blockchain.env names the validator list
        # BRIDGE_MULTISIG_VALIDATORS — the exchange never read it, so the
        # intended signer set silently resolved to empty (threshold 2, 0
        # signers). Read it as a fallback until the env is renamed.
        signers = _env_list("BRIDGE_MULTISIG_VALIDATORS", "")

    # #3078: BRIDGE_MULTISIG_ENABLED / BRIDGE_CUSTODIAN_MODE removed — they
    # only fed status dicts; withdrawal verification keys off threshold +
    # signers directly, and the exchange is trusted-custodian by design.

    fee_raw = os.getenv("BRIDGE_FEE_RATE", "0.005")
    try:
        fee_rate = float(fee_raw)
    except ValueError:
        fee_rate = 0.005
    # #2842: float() accepts 'nan'/'inf'/'-1'/'5.0' — a NaN fee makes the
    # deposit estimate raise InvalidOperation (500) and a rate > 1 shows a
    # >100% fee with negative net. A fee rate is a fraction in [0, 1];
    # anything else falls back to the default.
    if not math.isfinite(fee_rate) or not 0.0 <= fee_rate <= 1.0:
        _logger.warning("Invalid BRIDGE_FEE_RATE %r — falling back to 0.005", fee_raw)
        fee_rate = 0.005

    return BridgeConfig(
        bridge_eth_address=os.getenv("BRIDGE_ETH_ADDRESS", ""),
        bridge_contract_address=os.getenv("BRIDGE_CONTRACT_ADDRESS", ""),
        deposit_enabled=os.getenv("BRIDGE_DEPOSIT_ENABLED", "true").lower() in ("1", "true", "yes"),
        withdraw_enabled=os.getenv("BRIDGE_WITHDRAW_ENABLED", "false").lower() in ("1", "true", "yes"),
        multisig_threshold=threshold,
        signers=signers,
        safe_address=os.getenv("BRIDGE_SAFE_ADDRESS", ""),
        fee_rate=fee_rate,
        min_eth_deposit=os.getenv("MIN_ETH_DEPOSIT", "0.001"),
        eth_network=os.getenv("ETH_NETWORK", "sepolia"),
    )


bridge_config = _load_bridge_config()
