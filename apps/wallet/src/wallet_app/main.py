from __future__ import annotations

import asyncio
import base64
import os
from collections.abc import AsyncGenerator, Callable, Collection
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse

from aitbc.aitbc_logging import configure_logging, get_logger  # noqa: E402
from aitbc.middleware import RequestValidationMiddleware, register_request_validation_error_handler  # noqa: E402
from aitbc.utils.chain_id import resolve_chain_id  # noqa: E402
from aitbc.async_tasks import create_task_with_logging
from aitbc.rate_limiting import RateLimitMiddleware, client_ip_for_rate_limit

from .api_jsonrpc import router as jsonrpc_router
from .api_rest import router as receipts_router
from .bridge import (
    init_db,
    start_exchange_settlement_monitoring,
    start_monitoring,
    start_sell_monitoring,
    start_withdrawal_monitoring,
)
from .settings import settings
from aitbc_errors import AITBCError

configure_logging(level="INFO", service_name="wallet", to_file=True)
logger = get_logger(__name__)

# Expected failure surface for the startup auto-import fallbacks below:
# daemon HTTP I/O (httpx), env/wallet file I/O and JSON decode
# (OSError/ValueError), lazy imports (incl. the optional decrypt helper),
# hex/base64 decode, and data-shape errors. RuntimeError covers
# abort-style raises; genuine BaseExceptions still propagate (#1862).
_OPS_ERRORS = (
    ImportError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    httpx.HTTPError,
    AITBCError,
)


def _daemon_auth_headers() -> dict[str, str]:
    """Headers for the daemon's own loopback calls to its REST API.

    Every /v1/wallets route is admin-gated, so these in-process bootstrap calls
    have to present the same key any other caller would. Returns empty when auth
    is switched off, which is the local-development case.
    """
    if not settings.auth_enabled or not settings.api_key:
        return {}
    return {"X-API-Key": settings.api_key}


def _daemon_base_url() -> str:
    """Loopback base URL of THIS daemon's REST API (#3297).

    Mirrors the ``__main__`` bind resolution — ``WALLET_BIND_HOST`` /
    ``WALLET_BIND_PORT`` over the ``HOST``/``PORT`` settings — so the
    startup imports hit the port the service actually bound instead of a
    hardcoded ``localhost:8108``. Wildcard binds collapse to 127.0.0.1;
    IPv6 literals get URL brackets.
    """
    host = os.getenv("WALLET_BIND_HOST") or settings.host or "127.0.0.1"
    try:
        port = int(os.getenv("WALLET_BIND_PORT") or settings.port)
    except (TypeError, ValueError):
        port = settings.port
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    elif ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


async def _wait_for_local_daemon(client: httpx.AsyncClient, base_url: str, *, attempts: int = 30) -> bool:
    """Poll ``/health`` until this daemon answers (#3297).

    The import tasks start in ``lifespan`` — before uvicorn is serving —
    so the first call can race the bind. /health is unauthenticated and
    only answers once the app is up, which makes it the readiness signal
    the old ConnectError-only retry was approximating.
    """
    for attempt in range(attempts):
        try:
            r = await client.get(f"{base_url}/health")
            if r.status_code == 200:
                return True
        except _OPS_ERRORS:
            pass
        if attempt < attempts - 1:
            await asyncio.sleep(1.0)
    return False


def _genesis_wallet_env() -> dict[str, str]:
    """Parse ``AITBC_NODE_ENV_FILE`` (default ``/etc/aitbc/node.env``)."""
    env = {}
    node_env_file = os.getenv("AITBC_NODE_ENV_FILE", "/etc/aitbc/node.env")
    if os.path.exists(node_env_file):
        with open(node_env_file) as f:
            for line in f:
                line = line.strip()
                if line and (not line.startswith("#")) and ("=" in line):
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
    return env


async def _post_genesis_wallet(
    client: httpx.AsyncClient,
    daemon_url: str,
    *,
    private_key_hex: str,
    address: str,
    chain_id: str,
    password: str,
) -> None:
    """List daemon wallets, then POST the genesis import when absent."""
    r = await client.get(f"{daemon_url}/v1/wallets")
    if r.status_code != 200:
        logger.warning("Treasury (genesis) wallet import aborted: wallet list failed (%s %s)", r.status_code, r.text[:200])
        return
    existing = {w["wallet_id"] for w in r.json().get("items", [])}
    if "genesis" in existing:
        return
    secret_b64 = base64.b64encode(bytes.fromhex(private_key_hex)).decode()
    payload = {
        "wallet_id": "genesis",
        "chain_id": chain_id,
        "password": password,
        "secret_key": secret_b64,
        "metadata": {"address": address, "original_address": address, "chain_id": chain_id},
    }
    r = await client.post(f"{daemon_url}/v1/wallets", json=payload)
    if r.status_code in (200, 201):
        logger.info("Auto-imported treasury (genesis) wallet: %s", address)
    elif r.status_code == 400 and "already exists" in r.text:
        pass
    else:
        logger.warning("Treasury (genesis) wallet import failed: %s %s", r.status_code, r.text)


async def _import_genesis_wallet_from_env() -> None:
    """Auto-import the treasury (genesis) wallet from node.env into daemon on startup if not already present."""
    import httpx

    env = _genesis_wallet_env()
    private_key_hex = env.get("GENESIS_PRIVATE_KEY", "")
    address = env.get("GENESIS_ADDRESS", "")
    chain_id = env.get("CHAIN_ID") or resolve_chain_id()
    if not private_key_hex or not address:
        return
    password = os.getenv("WALLET_IMPORT_PASSWORD")
    if not password:
        logger.warning("WALLET_IMPORT_PASSWORD not set, skipping treasury (genesis) wallet auto-import")
        return
    try:
        daemon_url = _daemon_base_url()
        async with httpx.AsyncClient(timeout=5, headers=_daemon_auth_headers()) as client:
            # #3297: wait for the daemon to actually serve — this task runs
            # in lifespan, before uvicorn binds, and the old code fired a
            # single request at a hardcoded :8108 with no retry.
            if not await _wait_for_local_daemon(client, daemon_url):
                logger.warning("Daemon did not become ready at %s; treasury (genesis) wallet auto-import skipped", daemon_url)
                return
            await _post_genesis_wallet(
                client,
                daemon_url,
                private_key_hex=private_key_hex,
                address=address,
                chain_id=chain_id,
                password=password,
            )
    except _OPS_ERRORS as e:
        logger.warning("Could not auto-import treasury (genesis) wallet: %s", e)


async def _import_file_wallets() -> None:
    """Auto-import wallets from wallet directory into daemon on startup."""
    from pathlib import Path

    wallet_dir = Path(os.getenv("WALLET_DIR") or os.getenv("AITBC_WALLET_DIR") or "/var/lib/aitbc/wallets")
    if not wallet_dir.exists():
        return
    sell_escrow_wallet = os.getenv("SELL_ESCROW_WALLET_PATH", "/var/lib/aitbc/wallets/ait-sell-escrow.json")
    non_import_paths = {Path(sell_escrow_wallet).expanduser().resolve()} if sell_escrow_wallet else set()
    excluded_names = _file_import_exclusions()
    wallet_files = []
    for path in wallet_dir.glob("*.json"):
        if path.resolve() in non_import_paths:
            continue
        # #4592: /var/lib/aitbc/wallets is a shared drop-point — ops-signer,
        # bridge tooling and stress harnesses keep directly-consumed key
        # files there. Without an exclusion mechanism every restart logged
        # import warnings for files never meant for the daemon, masking
        # real failures.
        if path.name in excluded_names or path.stem in excluded_names:
            logger.info("Wallet file %s excluded from auto-import via WALLET_IMPORT_EXCLUDE", path.name)
            continue
        wallet_files.append(path)
    if not wallet_files:
        return
    keystore_password = os.getenv("WALLET_IMPORT_PASSWORD")
    if not keystore_password:
        logger.warning("WALLET_IMPORT_PASSWORD not set, skipping file wallet auto-import")
        return
    file_passwords = _file_import_passwords()

    try:
        daemon_url = _daemon_base_url()
        async with httpx.AsyncClient(timeout=5, headers=_daemon_auth_headers()) as client:
            # #3297: same readiness wait as the genesis import — replaces
            # the old 10x2s ConnectError retry, which both raced the bind
            # and targeted a hardcoded :8108.
            if not await _wait_for_local_daemon(client, daemon_url):
                logger.warning("Daemon did not become ready at %s; file wallet auto-import skipped", daemon_url)
                return
            await _import_file_wallets_pass(wallet_files, file_passwords, keystore_password, daemon_url, wallet_dir)
    except _OPS_ERRORS as e:
        logger.warning("Could not auto-import file wallets: %s", e)


def _file_import_exclusions() -> set[str]:
    """Filenames/stems excluded from daemon auto-import (#4592).

    ``WALLET_IMPORT_EXCLUDE`` is a comma-separated list matching either the
    exact filename (``ops.json``) or its stem (``ops``). Entries are
    case-sensitive like the filesystem itself.
    """
    raw = os.getenv("WALLET_IMPORT_EXCLUDE", "")
    return {entry.strip() for entry in raw.split(",") if entry.strip()}


def _file_import_passwords() -> list[str]:
    """Candidate passwords for decrypting encrypted wallet files, deduped."""
    file_passwords = []
    for env_name in [
        "WALLET_FILE_PASSWORD",
        "AITBC_WALLET_PASSWORD",
        "WALLET_IMPORT_PASSWORD",
    ]:
        val = os.getenv(env_name)
        if val and val not in file_passwords:
            file_passwords.append(val)
    return file_passwords


async def _import_file_wallets_pass(
    wallet_files: list, file_passwords: list[str], keystore_password: str, daemon_url: str, wallet_dir
) -> None:
    """One import pass: list daemon wallets, then POST each file wallet that
    is not already present."""
    async with httpx.AsyncClient(timeout=5, headers=_daemon_auth_headers()) as client:
        r = await client.get(f"{daemon_url}/v1/wallets")
        if r.status_code != 200:
            # #3297: an auth failure here used to read as "no wallets
            # imported" — every POST then failed silently downstream.
            logger.warning("File wallet auto-import aborted: wallet list failed (%s %s)", r.status_code, r.text[:200])
            return
        existing = {w["wallet_id"] for w in r.json().get("items", [])}
        imported = 0
        for wallet_file in wallet_files:
            if await _import_one_file_wallet(client, wallet_file, existing, file_passwords, keystore_password, daemon_url):
                imported += 1
        if imported > 0:
            logger.info("Auto-imported %s wallet(s) from %s", imported, wallet_dir)


async def _import_one_file_wallet(
    client: httpx.AsyncClient,
    wallet_file,
    existing: set,
    file_passwords: list[str],
    keystore_password: str,
    daemon_url: str,
) -> bool:
    """Import a single wallet JSON file via the daemon; True when imported."""
    import json

    try:
        with open(wallet_file) as f:
            data = json.load(f)
        wallet_id = data.get("wallet_id") or wallet_file.stem
        address = data.get("address", "")
        raw_private_key = data.get("private_key", "")
        if isinstance(raw_private_key, dict):
            decrypted = _decrypt_private_key_dict(raw_private_key, file_passwords, wallet_file.name)
            if decrypted is None:
                return False
            raw_private_key = decrypted
        if not isinstance(raw_private_key, str):
            logger.warning(
                "Skipping wallet %s: private_key field is not a string (got %s)",
                wallet_file.name,
                type(raw_private_key).__name__,
            )
            return False
        # Strip a literal '0x'/'0X' prefix only. str.lstrip() treats its
        # argument as a set of characters to strip, not a fixed prefix, so
        # the previous .lstrip("0x") silently dropped any leading '0' or
        # 'x' characters -- e.g. "0x00ab..." became "ab...", corrupting a
        # key that legitimately starts with zero bytes.
        private_key_hex = raw_private_key[2:] if raw_private_key[:2] in ("0x", "0X") else raw_private_key
        chain_id = data.get("chain_id") or resolve_chain_id()
        if wallet_id in existing:
            return False
        if not private_key_hex:
            return False
        secret_b64 = base64.b64encode(bytes.fromhex(private_key_hex)).decode()
        payload = {
            "wallet_id": wallet_id,
            "chain_id": chain_id,
            "password": keystore_password,
            "secret_key": secret_b64,
            "metadata": {"address": address, "imported_from": str(wallet_file), "original_address": address},
        }
        r = await client.post(f"{daemon_url}/v1/wallets", json=payload)
        if r.status_code in (200, 201):
            logger.info("Auto-imported wallet: %s (%s)", wallet_id, address)
            return True
        # #3297: non-2xx rejections (auth, validation) were previously
        # silent — the file just counted as not-imported.
        logger.warning("Wallet %s import rejected by daemon: %s %s", wallet_file.name, r.status_code, r.text[:200])
        return False
    except _OPS_ERRORS as e:
        logger.warning("Failed to import wallet %s: %s", wallet_file.name, e)
        return False


def _decrypt_private_key_dict(raw_private_key: dict, file_passwords: list[str], wallet_name: str) -> str | None:
    """Try each configured file password against an encrypted private_key
    dict; None (already logged) when none decrypts it."""
    decrypted: str | None = None
    for file_password in file_passwords:
        try:
            from aitbc.security.encryption import decrypt_value

            decrypted = decrypt_value(raw_private_key, file_password)
            break
        except _OPS_ERRORS:
            continue
    if decrypted is None:
        logger.warning(
            "Skipping wallet %s: failed to decrypt private_key dict with any configured file password",
            wallet_name,
        )
        return None
    return decrypted


async def _operations_reconcile_loop() -> None:
    """Periodically expire stale pending operation rows.

    Wallet send operations use ``allow_adopt=False``, so expired leases become
    ``uncertain`` for operator resolution rather than silently re-driving a
    possibly-broadcast transaction.
    """
    from .api_rest import get_operations_ledger

    interval = int(os.getenv("WALLET_OPS_SWEEP_INTERVAL_SECONDS", "300"))
    while True:
        try:
            await get_operations_ledger().reconcile_async()
            await asyncio.to_thread(get_operations_ledger().purge)
        except Exception:
            logger.exception("Operation ledger reconciliation failed")
        await asyncio.sleep(interval)


# SECRET-RELOAD-1 (#1776): reload JWT/API-key secrets from env files on SIGHUP.
try:
    from aitbc.auth import install_auth_reload_signal as _install_auth_reload_signal
except ImportError:  # aitbc.auth unavailable in minimal test envs
    _install_auth_reload_signal = None  # type: ignore[assignment]
if _install_auth_reload_signal is not None:
    _install_auth_reload_signal()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    init_db()
    # #5196: the restore window's endpoints are a property of the startup
    # event — measure them before the service accepts a single quote, or a
    # post-startup write becomes the watermark (protection off) and the
    # first lock's arrival becomes the start (first sale held). Must run
    # before uvicorn serves; lifespan startup is exactly that moment.
    from .bridge.bridge_restore_window import freeze_restore_window

    freeze_restore_window()
    # WALLET-BGTASK-1 (#1606): the start_* helpers return the asyncio.Task
    # they spawned (None when disabled or when they fell back to a daemon
    # thread). Keep them so shutdown can cancel the monitor loops instead of
    # letting them outlive the app.
    monitor_tasks = [
        task
        for task in (
            start_monitoring(),
            start_withdrawal_monitoring(),
            start_sell_monitoring(),
            start_exchange_settlement_monitoring(),
        )
        if task is not None
    ]

    background_tasks = [
        task
        for task in (
            create_task_with_logging(_import_genesis_wallet_from_env(), name="import_genesis_wallet"),
            create_task_with_logging(_import_file_wallets(), name="import_file_wallets"),
            create_task_with_logging(_operations_reconcile_loop(), name="operations_reconcile"),
        )
        if task is not None
    ]
    background_tasks.extend(monitor_tasks)
    try:
        yield
    finally:
        for task in background_tasks:
            task.cancel()
        # return_exceptions keeps an already-failed task (its done-callback
        # has logged it) from breaking shutdown.
        await asyncio.gather(*background_tasks, return_exceptions=True)


def create_app() -> FastAPI:
    app = FastAPI(title=settings.app_name, debug=settings.debug, lifespan=lifespan)
    # #1946: key by the trusted-proxy-aware client IP — the raw peer is always
    # loopback behind nginx, which collapsed every caller into one bucket.
    app.add_middleware(RateLimitMiddleware, rate=100, per=60, key_func=client_ip_for_rate_limit)
    # #3908: internal credential API had no app-level body envelope — every
    # POST body was buffered unbounded. Payloads are small JSON-RPC/REST
    # envelopes, so 5MB is generous headroom.
    app.add_middleware(RequestValidationMiddleware, max_request_size=5 * 1024 * 1024)
    # #1676: literal NaN/Infinity JSON bodies must answer a serializable 422,
    # not a 500 — the send endpoint's typed amount/fee fields hit this path.
    register_request_validation_error_handler(app)
    app.include_router(receipts_router, prefix="/v1")
    app.include_router(jsonrpc_router, prefix="/v1")
    from .bridge import router as bridge_router

    app.include_router(bridge_router)

    @app.get("/health")
    def health_check() -> dict[str, str]:
        import sys

        return {
            "status": "ok",
            "env": settings.app_env,
            "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        }

    @app.get("/ready")
    async def ready_check() -> Response:
        """Readiness probe — 503 while an enabled required feature is unavailable.

        Required: the keystore, wallet ledger and operation-ledger databases
        (all local sqlite, proving the data dir is writable and queryable) and
        the blockchain RPC the send/balance routes broadcast through. The
        coordinator URL is deliberately absent — it only serves receipt
        verification, which is not part of the wallet's required surface.
        """
        from aitbc.health_checks import run_readiness_checks

        checks = _wallet_readiness_checks()
        failed = await asyncio.to_thread(run_readiness_checks, checks)
        if failed:
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "service": "wallet", "error": "readiness check failed", "failed": failed},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ready", "service": "wallet", "checks": sorted(checks)},
        )

    return app


def _sqlite_check(path: str | Path, tables: Collection[str]) -> Callable[[], None]:
    """A sqlite database at ``path`` opens read-only and holds ``tables``.

    ``mode=ro`` so the probe cannot create a missing file — plain
    ``sqlite3.connect`` used to mint the DB at umask mode on first boot and
    made a wrong/missing data dir pass readiness (#3307). The table check
    then fails a zero-schema or truncated file.
    """
    import sqlite3

    resolved = Path(path).resolve()

    def check() -> None:
        conn = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        finally:
            conn.close()
        missing = set(tables) - {row[0] for row in rows}
        if missing:
            raise RuntimeError(f"missing tables {sorted(missing)} in {resolved}")

    return check


def _rpc_check() -> None:
    """The blockchain node's RPC answers /health — send and balance routes die without it."""
    import httpx

    resp = httpx.get(f"{settings.blockchain_rpc_url}/health", timeout=3.0)
    resp.raise_for_status()


def _wallet_readiness_checks() -> dict[str, Callable[[], None]]:
    from .api_rest import operations_db_path

    return {
        "keystore_db": _sqlite_check(settings.ledger_db_path.parent / "keystore.db", {"wallets", "wallet_access_log"}),
        "ledger_db": _sqlite_check(settings.ledger_db_path, {"wallets", "wallet_events"}),
        "operations_db": _sqlite_check(operations_db_path(), {"operations"}),
        "blockchain_rpc": _rpc_check,
    }


app = create_app()

if __name__ == "__main__":
    import os

    # Default host is 127.0.0.1; override via WALLET_BIND_HOST for containers.
    host = os.getenv("WALLET_BIND_HOST", settings.host)
    port = int(os.getenv("WALLET_BIND_PORT", settings.port))

    uvicorn.run(app, host=host, port=port, log_level="critical", access_log=False, log_config=None)
