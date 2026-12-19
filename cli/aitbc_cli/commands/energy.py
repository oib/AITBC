"""Energy operator and provider CLI commands.

Commands:
  aitbc energy operator info     - Show configured operator key/address
  aitbc energy operator verify   - Verify an energy quote's operator signature
  aitbc energy provider register - Register a GPU energy profile (EVM or native rail)
  aitbc energy provider profile  - Read a registered energy profile (EVM or native rail)
  aitbc energy provider rate     - Read or publish the AIT/EUR rate (EVM or native rail)
  aitbc energy floor             - Compute or check the energy floor (EVM or native rail)
  aitbc energy suggest           - Hardware-based energy profile and price suggestion

Rail selection is automatic: when ``EVM_RPC_URL`` + ``ENERGY_PRICING_CONTRACT_ADDRESS``
are configured the EVM ``IEnergyPricing`` contract is used; otherwise commands talk to
the coordinator's ``/v1/market/native-energy/*`` endpoints (miner auth for writes).
"""

from __future__ import annotations

import json
import math
import os
import sys

import click
import httpx

from aitbc.exceptions import AITBCError
from ..config import get_config
from ..utils.wallet_secret import wallet_password_options
from ..utils import error, info, output, success, warning
from ..utils.energy_quote import (
    expected_quote_chain_id,
    parse_quote,
    verify_quote,
    verify_quote_against_oracle,
)
from ..utils.http_client import AITBCHTTPClient, NetworkError, auth_client_kwargs, get_logger, http_error_detail
from ..utils.error_handling import CLIError, abort

# Expected failure surface for the command handlers below: filesystem/JSON,
# data-shape, runtime, optional-dependency imports, HTTP-client errors and
# both error hierarchies (CLIError, aitbc_errors.AITBCError). RuntimeError
# covers generic runtime failures; abort() raises CLIError (already listed),
# preserving the previous re-abort behaviour. BaseExceptions still propagate
# (#1864).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    CLIError,
    AITBCError,
    httpx.HTTPError,
)

logger = get_logger(__name__)


def _evm_energy_configured() -> bool:
    """True when the CLI can reach the EVM IEnergyPricing contract."""
    config = get_config()
    return bool(config.evm_rpc_url and config.energy_pricing_contract_address)


def _coordinator_base() -> str:
    """Coordinator API base URL (native pricing rail lives here)."""
    config = get_config()
    url = (
        getattr(config, "coordinator_url", None) or getattr(config, "coordinator_api_url", None) or "http://localhost:8203"
    ).rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    return url.rstrip("/")


def _resolve_miner_id(explicit: str | None) -> str:
    """Miner identity for ``X-Miner-ID``: explicit flag, ``MINER_ID`` env,
    then the miner service env files (same sources the shop dashboard uses).
    Empty string means "send no header" — the coordinator then derives its
    ``miner_<hash>`` fallback for unbound keys."""
    if explicit:
        return explicit
    env = os.environ.get("MINER_ID")
    if env:
        return env
    try:
        from .dashboard import _miner_env

        return _miner_env().get("MINER_ID") or ""
    # env-file parsing is best-effort identity resolution
    except Exception:  # noqa: BLE001
        return ""


def _register_miner_id(miner_id: str | None) -> str | None:
    """Resolve the X-Miner-ID for a native profile write, warning when nothing
    resolves so the derived ``miner_<hash>`` fallback is a visible choice."""
    resolved = _resolve_miner_id(miner_id)
    if not resolved:
        warning(
            "No miner id resolved — the coordinator will derive miner_<hash> from the API key. "
            "Pass --miner-id or set MINER_ID if the profile is owned by a specific miner (#2764)."
        )
    return resolved or None


def _coordinator_client(ctx, *, miner: bool = False, timeout: int = 30) -> AITBCHTTPClient:
    """HTTP client for the coordinator, with miner-credential auth when needed."""
    explicit = ctx.obj.get("api_key") if ctx.obj else None
    kwargs = auth_client_kwargs(explicit, getattr(get_config(), "api_key", None), credential="miner" if miner else "client")
    return AITBCHTTPClient(base_url=_coordinator_base(), timeout=timeout, **kwargs)


def _native_energy_request(
    ctx,
    method: str,
    path: str,
    *,
    miner: bool = False,
    credential: str | None = None,
    miner_id: str | None = None,
    params: dict | None = None,
    json_body: dict | None = None,
    timeout: int = 15,
) -> dict:
    """Call a ``/v1/market/native-energy/*`` endpoint.

    Native pricing state lives on the hub coordinator; a node's local
    coordinator may be EVM-railed or lack the tables, so fall back to the
    hub mount (``hub_coordinator_url()``) when the local call fails.
    """
    from aitbc.config.hub import hub_coordinator_url

    def _norm(url: str | None) -> str:
        u = (url or "").rstrip("/")
        return u[:-3] if u.endswith("/v1") else u

    bases: list[str] = []
    for candidate in (
        getattr(get_config(), "native_coordinator_url", None),  # priority override
        _coordinator_base(),
        hub_coordinator_url(),
    ):
        base = _norm(candidate)
        if base and base not in bases:
            bases.append(base)

    kwargs = _native_energy_kwargs(ctx, credential, miner)

    last: NetworkError | None = None
    auth_errors: list[NetworkError] = []
    for base in bases:
        client_kwargs = dict(kwargs)
        merged_headers = dict(client_kwargs.pop("headers", None) or {})
        if miner_id:
            # MinerDep accepts a caller-asserted X-Miner-ID on unbound keys
            # (#2764); without it the coordinator derives miner_<hash> and
            # GPURegistry ownership checks 403.
            merged_headers["X-Miner-ID"] = miner_id
        if merged_headers:
            client_kwargs["headers"] = merged_headers
        client = AITBCHTTPClient(base_url=base, timeout=timeout, **client_kwargs)
        try:
            if method == "get":
                return client.get(path, params=params)
            return client.post(path, json=json_body)
        except NetworkError as e:
            last = e
            if _is_auth_rejection(e):
                auth_errors.append(e)
            logger.debug("native-energy %s %s via %s failed: %s", method, path, base, e)
    raise _native_energy_failure(last, auth_errors, credential, miner)


def _native_energy_kwargs(ctx, credential: str | None, miner: bool) -> dict:
    """Resolve ``AITBCHTTPClient`` kwargs for a native-energy call.

    #4735: native-energy reads sit at ``AuthLevel.ANY`` and writes at
    MINER/ADMIN — but a host with only a wallet login (no miner env, no
    admin token) resolved *no* credential at all and ate a bare 401. Any
    authenticated role satisfies the read floor, so fall back to the
    client credential rather than send nothing; writes still fail closed
    at the MINER/ADMIN gates.
    """
    explicit = (getattr(ctx, "obj", None) or {}).get("api_key")
    effective = credential or ("miner" if miner else "client")
    kwargs = auth_client_kwargs(explicit, getattr(get_config(), "api_key", None), credential=effective)
    if not kwargs and effective != "client":
        kwargs = auth_client_kwargs(explicit, getattr(get_config(), "api_key", None), credential="client")
    return kwargs


def _is_auth_rejection(exc: Exception) -> bool:
    """True when the failure carries a 401/403 — credential, not route, is wrong."""
    text = str(exc)
    return "401" in text or "403" in text or "Unauthorized" in text or "Forbidden" in text


def _auth_rejection_hint(credential: str | None, miner: bool) -> str:
    """Name the credential class the native-energy rail actually accepts (#4735)."""
    role = "miner" if miner or credential == "miner" else (credential or "client")
    return (
        f"auth rejected — this endpoint needs the {role} service credential "
        "(pass --api-key, set the matching env var, or use the service env on "
        "a miner/shop node); a wallet-login JWT mints client/admin roles only"
    )


def _error_detail_text(exc: Exception) -> str:
    """Server ``detail`` when extractable, else the whole error string."""
    return http_error_detail(exc) or str(exc)


def _miner_binding_hint(exc: Exception) -> str | None:
    """Targeted hint when the refusal is the miner-key binding, not the key
    itself (#4914): the player passed a valid miner key and got 'Invalid API
    key' while the coordinator log named the X-Miner-ID mismatch."""
    detail = _error_detail_text(exc)
    if "x-miner-id" not in detail.lower() and "miner" not in detail.lower():
        return None
    if "not bound" in detail.lower() or "omit x-miner-id" in detail.lower():
        return (
            "the API key is not bound to a miner id — set MINER_API_KEY_BINDINGS "
            "on the coordinator, or drop X-Miner-ID (unset MINER_ID / --miner-id)"
        )
    if "bound" in detail.lower() or "does not match" in detail.lower():
        return "the API key is bound to a different miner — pass --miner-id or set MINER_ID to the miner this key is bound to"
    return None


def _native_energy_failure(
    last: NetworkError | None,
    auth_errors: list[NetworkError],
    credential: str | None,
    miner: bool,
) -> NetworkError:
    """Pick the refusal that names the actual cause and annotate it.

    A miner-binding mismatch beats a later fallback base's generic
    'Invalid API key' (#4914 — the /c/v1 gateway 401 masked the
    coordinator's 403), and an auth rejection survives a later base's
    connection failure."""
    reported = last
    if auth_errors:
        reported = next((e for e in auth_errors if _miner_binding_hint(e)), auth_errors[0])
    if reported is not None and _is_auth_rejection(reported):
        hint = _miner_binding_hint(reported) or _auth_rejection_hint(credential, miner)
        reported = NetworkError(f"{reported} — {hint}")
    return reported or NetworkError("no coordinator reachable")


@click.group()
def energy():
    """Energy pricing operator and provider commands."""


@energy.group()
def operator():
    """Operator commands for energy quote signing and verification."""


@operator.command("info")
@click.pass_context
def operator_info(ctx):
    """Show the configured energy operator address and signing status."""
    config = get_config()
    addr = config.energy_operator_address
    if addr:
        success(f"Operator address: {addr}")
    else:
        warning("No operator address configured (ENERGY_OPERATOR_ADDRESS)")
    info(f"Quote domain: {config.energy_quote_domain}")
    info(f"Native chain: {config.native_chain_id or '(resolved per command)'}")
    info(f"EVM chain ID: {config.energy_pricing_chain_id}")
    if config.energy_pricing_contract_address:
        info(f"Pricing contract: {config.energy_pricing_contract_address}")
    if config.energy_rental_contract_address:
        info(f"Rental contract: {config.energy_rental_contract_address}")
    if config.evm_rpc_url:
        info(f"EVM RPC URL: {config.evm_rpc_url}")


@operator.command("verify")
@click.option("--quote-file", type=click.Path(exists=True), required=True, help="JSON file containing an energy quote")
@click.option("--check-oracle", is_flag=True, help="Also verify against the on-chain IEnergyPricing oracle")
@click.pass_context
def operator_verify(ctx, quote_file, check_oracle):
    """Verify an energy quote's operator signature and freshness."""
    try:
        with open(quote_file, encoding="utf-8") as f:
            quote_dict = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        abort(ctx, f"Cannot read energy quote file {quote_file}: {e}")

    config = get_config()
    parsed = parse_quote(quote_dict)

    chain_caveat = False
    expected_src = ""
    if check_oracle and config.evm_rpc_url and config.energy_pricing_contract_address:
        result = verify_quote_against_oracle(
            parsed,
            rpc_url=config.evm_rpc_url,
            contract_address=config.energy_pricing_contract_address,
            chain_id=config.energy_pricing_chain_id,
            operator_address=config.energy_operator_address,
            max_rate_age_seconds=config.energy_max_rate_age_seconds,
        )
    else:
        expected_id, expected_src = expected_quote_chain_id(
            ctx, config.blockchain_rpc_url or "http://localhost:8202", strict=False
        )
        chain_caveat = expected_id is None
        result = verify_quote(
            parsed,
            expected_operator_address=config.energy_operator_address,
            expected_domain=config.energy_quote_domain,
            expected_chain_id=expected_id,
            max_rate_age_seconds=config.energy_max_rate_age_seconds,
        )

    if result.valid:
        success("Quote is valid")
        if chain_caveat:
            warning("chain binding not checked: chain id unresolved")
        info(f"Digest: {result.digest_hex}")
        info(f"Operator verified: {result.operator_verified}")
        if result.breakdown:
            info(f"Buyer charge: {result.breakdown['buyer_charge_units']} units")
            info(f"Provider credit: {result.breakdown['provider_credit_units']} units")
            info(f"Platform fee: {result.breakdown['platform_fee_units']} units")
    else:
        src_note = f"; expected id from {expected_src}" if expected_src else ""
        error(f"Quote verification failed: {result.refusal_reason} ({result.refusal_code}{src_note})")
        sys.exit(1)


@energy.group()
def provider():
    """Provider commands for GPU energy profile and rate management."""


@provider.command("register")
@click.option("--resource-id", required=True, help="Canonical resource ID")
@click.option("--provider-address", required=True, help="Provider wallet address")
@click.option("--model-id", required=True, help="GPU model ID")
@click.option("--tbp-watts", type=int, required=True, help="GPU TBP (total board power) in watts")
@click.option("--eur-per-kwh", type=float, required=True, help="EUR per kWh tariff")
@click.option("--wallet", help="Wallet name for signing")
@click.option("--wallet-path", help="Direct wallet file path")
@click.option(
    "--miner-id",
    default=None,
    help="Miner identity sent as X-Miner-ID on the native rail (default: MINER_ID env / miner env files)",
)
@wallet_password_options
@click.option("--json-output", is_flag=True, help="Output raw JSON")
@click.pass_context
def provider_register(
    ctx,
    resource_id,
    provider_address,
    model_id,
    tbp_watts,
    eur_per_kwh,
    wallet,
    wallet_path,
    miner_id,
    password,
    password_file,
    password_stdin,
    json_output,
):
    """Register a GPU energy profile (EVM contract or native rail)."""
    config = get_config()
    if not _evm_energy_configured():
        try:
            result = _native_energy_request(
                ctx,
                "post",
                "/v1/market/native-energy/profile",
                miner=True,
                miner_id=_register_miner_id(miner_id),
                json_body={
                    "resource_id": resource_id,
                    "provider": provider_address,
                    "model_id": model_id,
                    "tbp_watts": tbp_watts,
                    "eur_per_kwh": eur_per_kwh,
                },
            )
        except NetworkError as e:
            error(f"Native profile registration failed: {e}")
            sys.exit(1)
        if json_output:
            output(json.dumps(result, indent=2))
        else:
            success(f"Native energy profile registered for {resource_id} ({tbp_watts}W, {eur_per_kwh} EUR/kWh)")
        return
    if not config.evm_rpc_url:
        error("EVM RPC URL not configured (set EVM_RPC_URL)")
        sys.exit(1)
    if not config.energy_pricing_contract_address:
        error("IEnergyPricing contract address not configured")
        sys.exit(1)

    from ..utils.wallet_loader import load_wallet_for_payment

    addr, private_key, _ = load_wallet_for_payment(
        ctx,
        wallet_name=wallet,
        wallet_path=wallet_path,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        require_private_key=True,
    )

    if private_key is None:
        error("A private key is required to register an energy profile")
        sys.exit(1)

    # Build and submit the registerEnergyProfile call via the EVM client.
    # We use the IEnergyPricing ABI directly since it's a separate contract.
    from aitbc.ethereum_rpc import EthereumConfig, EthereumRPCClient
    from aitbc.market.energy_oracle import DEFAULT_ENERGY_PRICING_ABI

    rpc = EthereumRPCClient(EthereumConfig(rpc_url=config.evm_rpc_url, network=str(config.energy_pricing_chain_id)))
    scale = 10**18
    eur_scaled = int(eur_per_kwh * scale)
    data = rpc.encode_function_call(
        abi=DEFAULT_ENERGY_PRICING_ABI,
        function_name="registerEnergyProfile",
        args=[resource_id, provider_address, model_id, tbp_watts, eur_scaled],
    )
    nonce = rpc._get_web3().eth.get_transaction_count(addr)
    gas_price = int(rpc.get_gas_price()["wei"])
    try:
        est = rpc.estimate_gas(
            {
                "from": addr,
                "to": config.energy_pricing_contract_address,
                "data": data,
                "value": 0,
            }
        )
    except ValueError as e:
        error(f"eth_estimateGas failed for registerEnergyProfile: {e}")
        sys.exit(1)
    tx = {
        "to": config.energy_pricing_contract_address,
        "from": addr,
        "nonce": nonce,
        "gas": math.ceil(est * 5 / 4),
        "gasPrice": gas_price,
        "chainId": config.energy_pricing_chain_id,
        "data": data,
        "value": 0,
    }
    raw = rpc.sign_transaction(tx, private_key)
    tx_hash = rpc.send_raw_transaction(raw)
    receipt = rpc.wait_for_transaction(tx_hash, timeout=120)
    if receipt is None or int(receipt.get("status", 0)) != 1:
        error(f"Registration transaction failed: {tx_hash}")
        sys.exit(1)

    if json_output:
        output(json.dumps({"tx_hash": tx_hash, "status": "confirmed"}, indent=2))
    else:
        success(f"Energy profile registered for {resource_id}")
        info(f"TX hash: {tx_hash}")


@provider.command("profile")
@click.option("--resource-id", required=True, help="Canonical resource ID")
@click.option("--json-output", is_flag=True, help="Output raw JSON")
@click.pass_context
def provider_profile(ctx, resource_id, json_output):
    """Read a registered energy profile (EVM contract or native rail)."""
    config = get_config()
    if not _evm_energy_configured():
        try:
            data = _native_energy_request(ctx, "get", f"/v1/market/native-energy/profile/{resource_id}", timeout=10)
        except NetworkError as e:
            error(f"Native energy profile lookup failed: {e}")
            sys.exit(1)
        if json_output:
            output(json.dumps(data, indent=2))
        else:
            info("Rail:        native (coordinator DB)")
            info(f"Resource:    {data.get('resource_id')}")
            info(f"Enabled:     {data.get('enabled')}")
            info(f"Revision:    {data.get('revision')}")
            info(f"Model:       {data.get('model_id')}")
            info(f"Provider:    {data.get('provider')}")
            info(f"TBP:         {data.get('tbp_watts')}W")
            info(f"EUR/kWh:     {data.get('eur_per_kwh')}")
        return
    if not config.evm_rpc_url:
        error("EVM RPC URL not configured (set EVM_RPC_URL)")
        sys.exit(1)
    if not config.energy_pricing_contract_address:
        error("IEnergyPricing contract address not configured")
        sys.exit(1)

    from aitbc.ethereum_rpc import EthereumConfig, EthereumRPCClient
    from aitbc.market.energy_oracle import EVMEnergyOracle

    rpc = EthereumRPCClient(EthereumConfig(rpc_url=config.evm_rpc_url, network=str(config.energy_pricing_chain_id)))
    oracle = EVMEnergyOracle(rpc, config.energy_pricing_contract_address, config.energy_pricing_chain_id)
    profile = oracle.get_profile(resource_id)

    data = {
        "resource_id": resource_id,
        "enabled": profile.enabled,
        "revision": profile.revision,
        "model_id": profile.model_id,
        "provider": profile.provider,
        "tbp_watts": profile.tbp_watts,
        "eur_per_kwh_scaled": profile.eur_per_kwh_scaled,
        "eur_per_kwh": profile.eur_per_kwh_scaled / 1e18,
    }
    if json_output:
        output(json.dumps(data, indent=2))
    else:
        info(f"Resource:    {resource_id}")
        info(f"Enabled:     {profile.enabled}")
        info(f"Revision:    {profile.revision}")
        info(f"Model:       {profile.model_id}")
        info(f"Provider:    {profile.provider}")
        info(f"TBP:         {profile.tbp_watts}W")
        info(f"EUR/kWh:     {profile.eur_per_kwh_scaled / 1e18:.6f}")


def _native_rate_command(ctx, publish, ait_per_eur, source_kind, json_output) -> None:
    """Read or publish the rate via the coordinator's native-energy endpoints."""
    if not publish:
        try:
            data = _native_energy_request(ctx, "get", "/v1/market/native-energy/rate", miner=True, timeout=10)
        except NetworkError as e:
            error(f"Native energy rate lookup failed: {e}")
            sys.exit(1)
        if json_output:
            output(json.dumps(data, indent=2))
        else:
            info("Rail:          native (coordinator DB)")
            info(f"Enabled:       {data.get('enabled')}")
            info(f"Version:       {data.get('version')}")
            info(f"AIT/EUR:       {data.get('ait_per_eur')}")
            info(f"Source:        {data.get('source_kind')}")
        return
    if ait_per_eur is None:
        error("--ait-per-eur is required when --publish is set")
        sys.exit(1)
    try:
        result = _native_energy_request(
            ctx,
            "post",
            "/v1/market/native-energy/rate",
            credential="admin",
            json_body={"ait_per_eur": ait_per_eur, "source_kind": source_kind},
        )
    except NetworkError as e:
        error(f"Native rate publish failed: {e}")
        sys.exit(1)
    if json_output:
        output(json.dumps(result, indent=2))
    else:
        success(f"Native energy rate published: {ait_per_eur} AIT/EUR (v{result.get('version')})")


def _evm_rate_read(oracle, json_output) -> None:
    """Read and display the current on-chain rate."""
    rate = oracle.get_rate()
    data = {
        "enabled": rate.enabled,
        "version": rate.version,
        "ait_per_eur_scaled": rate.ait_per_eur_scaled,
        "ait_per_eur": rate.ait_per_eur_scaled / 1e18,
        "observed_at": rate.observed_at,
        "submitted_at": rate.submitted_at,
        "source_kind": rate.source_kind,
    }
    if json_output:
        output(json.dumps(data, indent=2))
    else:
        info(f"Enabled:       {rate.enabled}")
        info(f"Version:       {rate.version}")
        info(f"AIT/EUR:       {rate.ait_per_eur_scaled / 1e18:.6f}")
        info(f"Observed at:   {rate.observed_at}")
        info(f"Submitted at:  {rate.submitted_at}")
        info(f"Source:        {rate.source_kind}")


def _evm_rate_publish(
    ctx,
    config,
    rpc,
    ait_per_eur,
    observed_at,
    source_kind,
    wallet,
    wallet_path,
    password,
    password_file,
    password_stdin,
    json_output,
) -> None:
    """Sign and submit a publishEnergyRate transaction on the EVM rail."""
    # Publish a new rate.
    if ait_per_eur is None:
        error("--ait-per-eur is required when --publish is set")
        sys.exit(1)
    import time

    if observed_at is None:
        observed_at = int(time.time())

    from ..utils.wallet_loader import load_wallet_for_payment

    addr, private_key, _ = load_wallet_for_payment(
        ctx,
        wallet_name=wallet,
        wallet_path=wallet_path,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        require_private_key=True,
    )
    if private_key is None:
        error("A private key is required to publish a rate")
        sys.exit(1)

    from aitbc.market.energy_oracle import DEFAULT_ENERGY_PRICING_ABI

    scale = 10**18
    ait_scaled = int(ait_per_eur * scale)
    calldata = rpc.encode_function_call(
        abi=DEFAULT_ENERGY_PRICING_ABI,
        function_name="publishEnergyRate",
        args=[ait_scaled, observed_at, source_kind],
    )
    nonce = rpc._get_web3().eth.get_transaction_count(addr)
    gas_price = int(rpc.get_gas_price()["wei"])
    try:
        est = rpc.estimate_gas(
            {
                "from": addr,
                "to": config.energy_pricing_contract_address,
                "data": calldata,
                "value": 0,
            }
        )
    except ValueError as e:
        error(f"eth_estimateGas failed for publishEnergyRate: {e}")
        sys.exit(1)
    tx = {
        "to": config.energy_pricing_contract_address,
        "from": addr,
        "nonce": nonce,
        "gas": math.ceil(est * 5 / 4),
        "gasPrice": gas_price,
        "chainId": config.energy_pricing_chain_id,
        "data": calldata,
        "value": 0,
    }
    raw = rpc.sign_transaction(tx, private_key)
    tx_hash = rpc.send_raw_transaction(raw)
    receipt = rpc.wait_for_transaction(tx_hash, timeout=120)
    if receipt is None or int(receipt.get("status", 0)) != 1:
        error(f"Rate publish transaction failed: {tx_hash}")
        sys.exit(1)

    if json_output:
        output(json.dumps({"tx_hash": tx_hash, "status": "confirmed"}, indent=2))
    else:
        success(f"Energy rate published: {ait_per_eur} AIT/EUR")
        info(f"TX hash: {tx_hash}")


@provider.command("rate")
@click.option("--publish", is_flag=True, help="Publish a new rate (EVM: wallet; native: admin credential)")
@click.option("--ait-per-eur", type=float, help="AIT per EUR rate to publish")
@click.option("--observed-at", type=int, help="Unix timestamp when the rate was observed")
@click.option("--source-kind", default="manual", help="Rate source kind")
@click.option("--wallet", help="Wallet name for signing")
@click.option("--wallet-path", help="Direct wallet file path")
@wallet_password_options
@click.option("--json-output", is_flag=True, help="Output raw JSON")
@click.pass_context
def provider_rate(
    ctx,
    publish,
    ait_per_eur,
    observed_at,
    source_kind,
    wallet,
    wallet_path,
    password,
    password_file,
    password_stdin,
    json_output,
):
    """Read or publish the AIT/EUR energy rate (EVM contract or native rail)."""
    config = get_config()
    if not _evm_energy_configured():
        _native_rate_command(ctx, publish, ait_per_eur, source_kind, json_output)
        return
    if not config.evm_rpc_url:
        error("EVM RPC URL not configured (set EVM_RPC_URL)")
        sys.exit(1)
    if not config.energy_pricing_contract_address:
        error("IEnergyPricing contract address not configured")
        sys.exit(1)

    from aitbc.ethereum_rpc import EthereumConfig, EthereumRPCClient
    from aitbc.market.energy_oracle import EVMEnergyOracle

    rpc = EthereumRPCClient(EthereumConfig(rpc_url=config.evm_rpc_url, network=str(config.energy_pricing_chain_id)))
    oracle = EVMEnergyOracle(rpc, config.energy_pricing_contract_address, config.energy_pricing_chain_id)

    if not publish:
        _evm_rate_read(oracle, json_output)
        return

    _evm_rate_publish(
        ctx,
        config,
        rpc,
        ait_per_eur,
        observed_at,
        source_kind,
        wallet,
        wallet_path,
        password,
        password_file,
        password_stdin,
        json_output,
    )


def _evm_rate_value(config, scale):
    """Read the AIT/EUR rate from the EVM oracle; None when unreachable."""
    from decimal import Decimal

    try:
        from aitbc.ethereum_rpc import EthereumConfig, EthereumRPCClient
        from aitbc.market.energy_oracle import EVMEnergyOracle

        rpc = EthereumRPCClient(EthereumConfig(rpc_url=config.evm_rpc_url, network=str(config.energy_pricing_chain_id)))
        oracle = EVMEnergyOracle(rpc, config.energy_pricing_contract_address, config.energy_pricing_chain_id)
        return Decimal(oracle.get_rate().ait_per_eur_scaled) / scale
    except _OPS_ERRORS as exc:  # oracle unavailable -> reference fallback
        logger.warning("On-chain rate read failed (%s); using reference", exc)
        return None


def _native_rate_value(ctx):
    """Read the published AIT/EUR rate from the coordinator DB; None on failure."""
    from decimal import Decimal

    try:
        result = _native_energy_request(ctx, "get", "/v1/market/native-energy/rate", miner=True, timeout=10)
        native_rate = Decimal(str(result["ait_per_eur"]))
        if native_rate > 0:
            return native_rate
    except _OPS_ERRORS as exc:  # coordinator unavailable -> reference fallback
        logger.warning("Native rate read failed (%s); using reference", exc)
    return None


def _resolve_ait_rate(ctx, config, ait_per_eur, scale):
    """Resolve the AIT/EUR rate: manual flag, on-chain/native rail, or reference."""
    from decimal import Decimal

    if ait_per_eur is not None:
        return Decimal(str(ait_per_eur)), "manual"
    if config.evm_rpc_url and config.energy_pricing_contract_address:
        rate = _evm_rate_value(config, scale)
        if rate is not None:
            return rate, "on-chain rate"
    elif not config.evm_rpc_url:
        # native rail: the published rate lives in the coordinator DB
        rate = _native_rate_value(ctx)
        if rate is not None:
            return rate, "native rate"
    from aitbc.oracles.price_oracle import AIT_REFERENCE_PRICE_EUR

    return Decimal(1) / AIT_REFERENCE_PRICE_EUR, "EUR 0.25 reference"


def _resolve_tariff(config, eur_per_kwh, region):
    """Resolve the EUR/kWh tariff: flag, env, or the region tariff table."""
    from decimal import Decimal

    from aitbc.market.hardware_catalog import region_tariff

    tariff: Decimal | None = None
    tariff_src = ""
    if eur_per_kwh is not None:
        tariff, tariff_src = Decimal(str(eur_per_kwh)), "manual"
    elif config.energy_eur_per_kwh is not None:
        tariff, tariff_src = Decimal(str(config.energy_eur_per_kwh)), "ENERGY_EUR_PER_KWH"
    else:
        region_code = region or config.shop_region
        tariff = region_tariff(region_code)
        if tariff is not None and region_code:
            tariff_src = f"region table ({region_code.lower()})"
    if tariff is None or tariff <= 0:
        error("No electricity tariff — pass --eur-per-kwh, set ENERGY_EUR_PER_KWH, or use --region")
        sys.exit(1)
    return tariff, tariff_src


def _suggest_hardware(gpu_model, tbp_watts, gpu_count, node_gpu_count, cpu_watts, platform_watts):
    """Probe/resolve GPU + CPU power into a node-power estimate."""
    from aitbc.market.hardware_catalog import (
        BASE_PLATFORM_W,
        estimate_node_power,
        normalize_cpu_model,
        normalize_gpu_model,
        resolve_cpu_watts,
        resolve_gpu_tbp,
    )
    from ..utils.hardware_probe import probe_cpu_model, probe_gpus

    gpus = [] if gpu_model or tbp_watts else probe_gpus()
    primary = gpus[0] if gpus else None
    model_key = normalize_gpu_model(
        gpu_model or (primary.name if primary else ""),
        memory_gb=(primary.memory_gb if primary else None),
    )
    gpu_tbp, gpu_src = resolve_gpu_tbp(
        model_key=model_key,
        power_limit_w=(primary.power_limit_w if primary else None),
        explicit_watts=tbp_watts,
    )
    if gpu_tbp <= 0:
        error("Could not determine GPU TBP — pass --gpu-model/--tbp-watts")
        sys.exit(1)

    cpu_key = normalize_cpu_model(probe_cpu_model() or "")
    cpu_w, cpu_src = resolve_cpu_watts(cpu_key, cpu_watts)
    node_gpus = node_gpu_count or max(1, len(gpus))
    est = estimate_node_power(
        gpu_tbp_w=gpu_tbp,
        gpu_w_source=gpu_src,
        gpu_model_key=model_key or None,
        gpu_count=gpu_count,
        node_gpu_count=node_gpus,
        cpu_watts=cpu_w,
        cpu_w_source=cpu_src,
        platform_watts=platform_watts if platform_watts is not None else BASE_PLATFORM_W,
    )
    return est, model_key, cpu_key, primary


def _register_suggestion(
    ctx,
    *,
    resource_id,
    provider_address,
    model_id,
    model_key,
    register_watts,
    tariff,
    wallet,
    wallet_path,
    miner_id,
    password,
    password_file,
    password_stdin,
    json_output,
) -> None:
    """Submit the suggested profile via the configured rail."""
    if not (resource_id and provider_address):
        error("--register requires --resource-id and --provider-address")
        sys.exit(1)
    if _evm_energy_configured():
        ctx.invoke(
            provider_register,
            resource_id=resource_id,
            provider_address=provider_address,
            model_id=model_id or model_key or resource_id,
            tbp_watts=register_watts,
            eur_per_kwh=float(tariff),
            wallet=wallet,
            wallet_path=wallet_path,
            miner_id=miner_id,
            password=password,
            password_file=password_file,
            password_stdin=password_stdin,
            json_output=json_output,
        )
        return
    # native rail: upsert the profile on the coordinator (miner auth)
    try:
        result = _native_energy_request(
            ctx,
            "post",
            "/v1/market/native-energy/profile",
            miner=True,
            miner_id=_register_miner_id(miner_id),
            json_body={
                "resource_id": resource_id,
                "provider": provider_address,
                "model_id": model_id or model_key or resource_id,
                "tbp_watts": register_watts,
                "eur_per_kwh": float(tariff),
            },
        )
    except NetworkError as e:
        error(f"Native profile registration failed: {e}")
        sys.exit(1)
    if json_output:
        output(json.dumps(result, indent=2))
    else:
        success(f"Native energy profile registered: {resource_id} ({register_watts}W, {tariff} EUR/kWh)")


@energy.command()
@click.option("--resource-id", required=True, help="Canonical resource ID")
@click.option("--gpu-count", type=int, required=True, help="Number of GPUs")
@click.option("--duration-seconds", type=int, required=True, help="Rental duration in seconds")
@click.option("--settlement-unit-scale", type=int, default=10**18, help="Settlement unit scale")
@click.option("--json-output", is_flag=True, help="Output raw JSON")
@click.pass_context
def floor(ctx, resource_id, gpu_count, duration_seconds, settlement_unit_scale, json_output):
    """Compute the energy floor for given rental terms (EVM or native rail)."""
    config = get_config()
    if not (config.evm_rpc_url and config.energy_pricing_contract_address):
        try:
            result = _native_energy_request(
                ctx,
                "get",
                "/v1/market/native-energy/floor",
                params={
                    "resource_id": resource_id,
                    "gpu_count": gpu_count,
                    "duration_seconds": duration_seconds,
                },
                timeout=10,
            )
        except NetworkError as e:
            error(f"Native energy floor lookup failed: {e}")
            sys.exit(1)
        data = {
            "rail": "native",
            "resource_id": resource_id,
            "gpu_count": gpu_count,
            "duration_seconds": duration_seconds,
            "settlement_unit_scale": result.get("settlement_unit_scale"),
            "net_floor_units": result.get("net_floor_units"),
            "net_floor_ait": result.get("net_floor_ait"),
        }
        if json_output:
            output(json.dumps(data, indent=2))
        else:
            info("Rail:        native (coordinator DB)")
            info(f"Resource:    {resource_id}")
            info(f"GPUs:        {gpu_count}")
            info(f"Duration:    {duration_seconds}s")
            info(f"Scale:       {result.get('settlement_unit_scale')}")
            info(f"Net floor:   {result.get('net_floor_units')} units ({result.get('net_floor_ait')} AIT)")
        return

    from aitbc.ethereum_rpc import EthereumConfig, EthereumRPCClient
    from aitbc.market.energy_oracle import EVMEnergyOracle

    rpc = EthereumRPCClient(EthereumConfig(rpc_url=config.evm_rpc_url, network=str(config.energy_pricing_chain_id)))
    oracle = EVMEnergyOracle(rpc, config.energy_pricing_contract_address, config.energy_pricing_chain_id)
    net_floor = oracle.get_floor(
        resource_id=resource_id,
        gpu_count=gpu_count,
        duration_seconds=duration_seconds,
        settlement_unit_scale=settlement_unit_scale,
    )

    data = {
        "rail": "evm",
        "resource_id": resource_id,
        "gpu_count": gpu_count,
        "duration_seconds": duration_seconds,
        "settlement_unit_scale": settlement_unit_scale,
        "net_floor_units": net_floor,
    }
    if json_output:
        output(json.dumps(data, indent=2))
    else:
        info("Rail:        evm (IEnergyPricing contract)")
        info(f"Resource:    {resource_id}")
        info(f"GPUs:        {gpu_count}")
        info(f"Duration:    {duration_seconds}s")
        info(f"Scale:       {settlement_unit_scale}")
        info(f"Net floor:   {net_floor} units")


@energy.command(
    epilog="""Examples:

  aitbc energy suggest --region de

  aitbc energy suggest --gpu-model "RTX 4090" --eur-per-kwh 0.28

  aitbc energy suggest --resource-id gpu-01 --provider-address 0x.. --register --wallet provider"""
)
@click.option("--gpu-model", help="GPU model override (skips nvidia-smi detection)")
@click.option("--tbp-watts", type=int, help="Explicit per-GPU board watts (highest precedence)")
@click.option("--gpu-count", type=int, default=1, help="GPUs covered by one registered resource")
@click.option("--node-gpu-count", type=int, help="Total GPUs in this node (platform draw is shared across them)")
@click.option("--cpu-watts", type=int, help="CPU sustained watts override")
@click.option("--platform-watts", type=int, help="Board/RAM/fans/storage overhead override in watts")
@click.option("--region", help="Region code for the tariff table (or SHOP_REGION env)")
@click.option("--eur-per-kwh", type=float, help="Electricity tariff in EUR/kWh (or ENERGY_EUR_PER_KWH env)")
@click.option("--ait-per-eur", type=float, help="AIT/EUR rate override (default: on-chain rate, else 4.0)")
@click.option(
    "--margin-pct",
    type=float,
    default=100.0,
    show_default=True,
    help="Cost-plus anchor: energy floor plus this margin % (the cost-way price; the multiplier is the value-way one)",
)
@click.option("--duration-seconds", type=int, default=3600, help="Floor horizon in seconds (default 1h)")
@click.option("--resource-id", help="Resource ID used in the printed registration command / --register")
@click.option("--provider-address", help="Provider wallet address (required for --register)")
@click.option("--model-id", help="Model ID for registration (default: detected model)")
@click.option("--wallet", help="Wallet name for signing (with --register)")
@click.option("--wallet-path", help="Direct wallet file path (with --register)")
@click.option(
    "--miner-id",
    default=None,
    help="Miner identity sent as X-Miner-ID on the native rail (with --register; default: MINER_ID env / miner env files)",
)
@wallet_password_options
@click.option("--register", is_flag=True, help="Submit the on-chain energy profile registration")
@click.option("--json-output", is_flag=True, help="Output raw JSON")
@click.pass_context
def suggest(
    ctx,
    gpu_model,
    tbp_watts,
    gpu_count,
    node_gpu_count,
    cpu_watts,
    platform_watts,
    region,
    eur_per_kwh,
    ait_per_eur,
    margin_pct,
    duration_seconds,
    resource_id,
    provider_address,
    model_id,
    wallet,
    wallet_path,
    miner_id,
    password,
    password_file,
    password_stdin,
    register,
    json_output,
):
    """Suggest a hardware-based energy profile and market price.

    Probes the local node (nvidia-smi power limit = real GPU TBP, lscpu CPU
    model), sums the whole-node draw, applies the electricity tariff, and
    prints the resulting energy floor plus two price anchors: the cost-way
    anchor (floor + --margin-pct) and, for catalog GPUs, the compute-
    multiplier market suggestion (1 AIT = one reference compute-hour = EUR
    0.25). The offer price above the floor is the owner's decision.
    """
    from aitbc.market.energy_pricing import (
        FIXED_POINT_SCALE,
        NATIVE_UNITS_PER_AIT,
        compute_energy_net_units,
    )
    from aitbc.market.hardware_catalog import compute_multiplier

    config = get_config()
    scale = int(FIXED_POINT_SCALE)

    # --- hardware -----------------------------------------------------------
    est, model_key, cpu_key, primary = _suggest_hardware(
        gpu_model, tbp_watts, gpu_count, node_gpu_count, cpu_watts, platform_watts
    )

    # --- tariff --------------------------------------------------------------
    from decimal import Decimal

    tariff, tariff_src = _resolve_tariff(config, eur_per_kwh, region)

    # --- AIT/EUR rate ---------------------------------------------------------
    rate, rate_src = _resolve_ait_rate(ctx, config, ait_per_eur, scale)

    # --- floor + suggestion ---------------------------------------------------
    floor_units = compute_energy_net_units(
        tbp_watts=est.register_watts,
        eur_per_kwh_scaled=int(tariff * scale),
        ait_per_eur_scaled=int(rate * scale),
        gpu_count=gpu_count,
        duration_seconds=duration_seconds,
        settlement_unit_scale=NATIVE_UNITS_PER_AIT,
    )
    floor_ait = Decimal(floor_units) / NATIVE_UNITS_PER_AIT
    floor_per_hour = floor_ait * Decimal(3600) / duration_seconds
    node_eur_hour = (Decimal(est.node_wall_watts) / 1000) * tariff

    mult = compute_multiplier(model_key or None)
    suggested = mult if mult is not None else None
    # Cost-way anchor: energy floor plus the owner's margin. For non-catalog
    # rigs there is no multiplier, so this is the price the apply-hint uses.
    cost_plus = floor_per_hour * (Decimal(1) + Decimal(str(margin_pct)) / Decimal(100))
    price_hint = suggested if suggested is not None else cost_plus

    data = {
        "gpu_model": model_key or None,
        "gpu_tbp_watts": est.gpu_tbp_w,
        "gpu_tbp_source": est.gpu_w_source,
        "cpu_watts": est.cpu_watts,
        "cpu_source": est.cpu_w_source,
        "platform_watts": est.platform_watts,
        "node_gpu_count": est.node_gpu_count,
        "node_wall_watts": est.node_wall_watts,
        "register_watts": est.register_watts,
        "eur_per_kwh": str(tariff),
        "tariff_source": tariff_src,
        "ait_per_eur": str(rate),
        "rate_source": rate_src,
        "duration_seconds": duration_seconds,
        "energy_floor_ait": str(floor_ait),
        "energy_floor_ait_per_hour": str(floor_per_hour),
        "node_eur_per_hour": str(node_eur_hour),
        "compute_multiplier": str(mult) if mult is not None else None,
        "suggested_ait_per_hour": str(suggested) if suggested is not None else None,
        "margin_pct": str(margin_pct),
        "cost_plus_ait_per_hour": str(cost_plus),
        "price_hint_ait_per_hour": str(price_hint),
    }
    if json_output:
        output(json.dumps(data, indent=2))
    else:
        info(f"GPU:           {gpu_model or (primary.name if primary else '?')} — TBP {est.gpu_tbp_w}W ({est.gpu_w_source})")
        info(f"CPU:           {cpu_key or '?'} — {est.cpu_watts}W ({est.cpu_w_source})")
        info(f"Platform:      {est.platform_watts}W board/RAM/PSU overhead")
        info(f"Node draw:     {est.node_wall_watts}W at the wall ({est.node_gpu_count} GPU(s))")
        info(f"Register as:   {est.register_watts}W per resource (platform shared over node GPUs)")
        info(f"Tariff:        {tariff} EUR/kWh ({tariff_src})")
        info(f"AIT/EUR:       {rate} ({rate_src})")
        info(f"Energy floor:  {floor_per_hour:.4f} AIT/h ({node_eur_hour:.4f} EUR/h node electricity)")
        info(f"Cost+margin:   {cost_plus:.4f} AIT/h (floor +{margin_pct:g}%, the cost-way anchor)")
        if suggested is not None:
            info(f"Suggested:     {suggested} AIT/h (compute multiplier {suggested}x = EUR {suggested * Decimal('0.25')}/h)")
            if suggested < floor_per_hour:
                warning(f"Suggested price is below the energy floor ({floor_per_hour:.4f} AIT/h) — raise tariff margin")
        else:
            warning(
                f"No compute multiplier for this GPU model — the cost-plus anchor ({cost_plus:.4f} AIT/h) is the price hint; pick your own margin with --margin-pct"
            )
        info("")
        if not register:
            rid = resource_id or "<resource-id>"
            prov = provider_address or "<provider-address>"
            mid = model_id or model_key or "<model-id>"
            info("Apply with:")
            if _evm_energy_configured():
                info(
                    f"  aitbc energy provider register --resource-id {rid} --provider-address {prov} "
                    f"--model-id {mid} --tbp-watts {est.register_watts} --eur-per-kwh {tariff} --wallet <wallet>"
                )
                info("  (native quotes also need POST /v1/market/native-energy/profile with the same watts/tariff)")
            else:
                info(
                    f"  aitbc energy suggest --register --resource-id {rid} --provider-address {prov} "
                    f"--model-id {mid} --tbp-watts {est.register_watts} --eur-per-kwh {tariff}"
                )
                info("  (posts the profile to the coordinator's native-energy endpoint)")
            info(f"  aitbc gpu update --gpu-id <gpu-id> --pricing '{{\"price_per_hour\": {price_hint:.4f}}}'")

    if register:
        # Register first: the "Applied" banner must only appear once the
        # registration call has actually succeeded (#2357).
        _register_suggestion(
            ctx,
            resource_id=resource_id,
            provider_address=provider_address,
            model_id=model_id,
            model_key=model_key,
            register_watts=est.register_watts,
            tariff=tariff,
            wallet=wallet,
            wallet_path=wallet_path,
            miner_id=miner_id,
            password=password,
            password_file=password_file,
            password_stdin=password_stdin,
            json_output=json_output,
        )
        if not json_output:
            info("Applied via --register; next:")
            info(f"  aitbc gpu update --gpu-id <gpu-id> --pricing '{{\"price_per_hour\": {price_hint:.4f}}}'")
