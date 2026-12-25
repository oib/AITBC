#!/usr/bin/env python3
"""Verify live AITBC SQLite DB schemas match their code-defined models.

Run after migrations (e.g. from run-migrations.sh or update.sh) to catch drift
such as a stamped alembic_version that does not actually include all columns.

Covers the SQLite databases used by the production services:
  coordinator, blockchain (per-island chain.db), keystore, wallet_ledger,
  governance, trading, gpu, edge, market, exchange and hermes coin requests.

Any other non-empty .db files found under the data directory are reported as
unverified warnings so they are not silently ignored.

Postgres-backed databases are NOT verified by this SQLite tool; they are checked
by run-migrations.sh with `alembic upgrade head` and an optional `alembic current`
head check.
"""

from __future__ import annotations

import argparse
import importlib
import io
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from collections.abc import Collection

logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
logger = logging.getLogger("verify-db-schema")
logger.propagate = False
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setLevel(logging.NOTSET)
    logger.addHandler(_handler)


def _aitbc_root() -> Path:
    return Path(os.environ.get("AITBC_ROOT", "/opt/aitbc"))


def _data_dir() -> Path:
    return Path(os.environ.get("AITBC_DATA_DIR", "/var/lib/aitbc/data"))


def _setup_pythonpath() -> None:
    root = _aitbc_root()
    paths = [str(root)]
    for app in (root / "apps").glob("*"):
        if app.is_dir():
            src = app / "src"
            if src.is_dir():
                paths.append(str(src))
    pkg_src = root / "packages/py"
    if pkg_src.is_dir():
        paths.extend(str(d) for d in pkg_src.rglob("src") if d.is_dir())
    for p in paths:
        if p not in sys.path:
            sys.path.insert(0, p)


@contextmanager
def _suppress_import_noise():
    old_level = logging.root.level
    logging.root.setLevel(logging.CRITICAL)
    old_stdout = sys.stdout
    old_stderr = sys.stderr
    sys.stdout = io.StringIO()
    sys.stderr = io.StringIO()
    try:
        yield
    finally:
        logging.root.setLevel(old_level)
        sys.stdout = old_stdout
        sys.stderr = old_stderr


def _actual_tables(db_path: Path) -> set[str]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30.0)
    try:
        cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name != 'sqlite_sequence'")
        return {row[0] for row in cur.fetchall()}
    finally:
        conn.close()


def _actual_columns(db_path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30.0)
    try:
        cur = conn.execute(f'PRAGMA table_info("{table}")')
        return {row[1] for row in cur.fetchall()}
    finally:
        conn.close()


def _resolve_metadata(metadata_attr: str) -> Any:
    parts = metadata_attr.split(".")
    mod = importlib.import_module(parts[0])
    obj = mod
    for part in parts[1:]:
        obj = getattr(obj, part)
    return obj


def _load_metadata(modules: list[str], metadata_attrs: list[str]) -> list[Any]:
    with _suppress_import_noise():
        for mod in modules:
            importlib.import_module(mod)
    return [_resolve_metadata(attr) for attr in metadata_attrs]


def _expected_schema(metadata_list: list[Any]) -> dict[str, set[str]]:
    expected: dict[str, set[str]] = {}
    for metadata in metadata_list:
        for table in metadata.tables:
            if table not in expected:
                expected[table] = set()
            expected[table] |= {c.name for c in metadata.tables[table].columns}
    return expected


def _expected_columns(metadata_list: list[Any], table: str) -> dict[str, Any] | None:
    cols: dict[str, Any] = {}
    for metadata in metadata_list:
        if table not in metadata.tables:
            continue
        for c in metadata.tables[table].columns:
            if c.name not in cols:
                cols[c.name] = c
    return cols if cols else None


def _check_sqlmodel_db(
    db_path: Path,
    metadata_list: list[Any],
    required_tables: list[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    if not db_path.exists():
        return []

    actual = _actual_tables(db_path)
    if not actual:
        # Empty/uninitialised database; its service is probably not linked for this role.
        return []

    expected = _expected_schema(metadata_list)
    for table in sorted(actual):
        exp = expected.get(table)
        if exp is None:
            continue
        missing = exp - _actual_columns(db_path, table)
        if missing:
            errors.append(f"{db_path}: table '{table}' missing columns: {sorted(missing)}")

    for table in required_tables or []:
        if table not in actual:
            exp = _expected_columns(metadata_list, table)
            if exp is not None:
                errors.append(f"{db_path}: required table '{table}' is missing")
    return errors


def _check_static_db(
    db_path: Path,
    expected: dict[str, list[str]],
    required_tables: list[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    if not db_path.exists():
        return []

    actual = _actual_tables(db_path)
    if not actual:
        return []

    required = set(required_tables or list(expected.keys()))
    for table, cols in expected.items():
        if table not in actual:
            if table in required:
                errors.append(f"{db_path}: missing table '{table}'")
            continue
        missing = set(cols) - _actual_columns(db_path, table)
        if missing:
            errors.append(f"{db_path}: table '{table}' missing columns: {sorted(missing)}")
    return errors


def _sqlite_quote_and_type():
    from sqlalchemy import create_engine

    engine = create_engine("sqlite://")
    return engine.dialect.identifier_preparer.quote, engine.dialect


def _render_default_clause(col, dialect) -> str:
    from sqlalchemy import ColumnDefault, literal

    default = col.default
    if not isinstance(default, ColumnDefault) or default.arg is None:
        return ""
    try:
        value = default.arg(None) if default.is_callable else default.arg
        rendered = literal(value, col.type).compile(dialect=dialect, compile_kwargs={"literal_binds": True})
    # unrenderable server default renders as no clause
    except Exception as e:  # noqa: BLE001
        logger.debug("default clause render failed: %s", type(e).__name__)
        return ""
    return f" DEFAULT {rendered}"


def _add_missing_column(db_path: Path, table: str, col, dialect, quote) -> str | None:
    coltype = col.type.compile(dialect=dialect)
    default = _render_default_clause(col, dialect)
    conn = sqlite3.connect(f"file:{db_path}?mode=rw", uri=True, timeout=30.0)
    try:
        if not default and col.nullable is False:
            # The table name is a known identifier from SQLModel metadata and is
            # quoted by the SQLite dialect; this is trusted DDL, not user input.
            (row_count,) = conn.execute(f"SELECT COUNT(*) FROM {quote(table)}").fetchone()  # nosec B608
            if row_count > 0:
                return f"{table}.{col.name} is NOT NULL with no default and the table has {row_count} rows; cannot safely add"
        conn.execute(f"ALTER TABLE {quote(table)} ADD COLUMN {quote(col.name)} {coltype}{default}")
        conn.commit()
        return None
    finally:
        conn.close()


def _repair_sqlmodel_db(
    db_path: Path,
    metadata_list: list[Any],
    required_tables: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    repairs: list[str] = []
    errors: list[str] = []
    if not db_path.exists():
        return [], []

    actual = _actual_tables(db_path)
    if not actual:
        return [], []

    quote, dialect = _sqlite_quote_and_type()
    for table in sorted(actual):
        exp_cols = _expected_columns(metadata_list, table)
        if exp_cols is None:
            continue
        existing = _actual_columns(db_path, table)
        missing = set(exp_cols) - existing
        for col_name in sorted(missing):
            err = _add_missing_column(db_path, table, exp_cols[col_name], dialect, quote)
            if err:
                errors.append(f"{db_path}: {err}")
            else:
                repairs.append(f"{db_path}: added {table}.{col_name}")

    for table in required_tables or []:
        if table not in actual:
            exp_cols = _expected_columns(metadata_list, table)
            if exp_cols is not None:
                errors.append(f"{db_path}: required table '{table}' is missing; cannot create table")
    return repairs, errors


def _active_chain_ids() -> list[str]:
    chain_ids: list[str] = []
    for env_file in ("/etc/aitbc/blockchain.env", "/etc/aitbc/node.env"):
        p = Path(env_file)
        if not p.exists():
            continue
        for line in p.read_text().splitlines():
            m = re.match(r'^CHAIN_ID=["\']?([^"\'\s]+)', line)
            if m:
                chain_ids.append(m.group(1))
    return chain_ids


def _collect_chain_dbs() -> list[Path]:
    data_dir = _data_dir()
    dbs: list[Path] = []
    for chain_id in _active_chain_ids():
        db = data_dir / chain_id / "chain.db"
        if db.exists():
            dbs.append(db)
    # Fall back to legacy root chain.db only if it is actually populated.
    if not dbs:
        root_db = data_dir / "chain.db"
        if root_db.exists() and _actual_tables(root_db):
            dbs.append(root_db)
    return dbs


# Registry of known SQLite databases and how to load their expected schema.
# Metadata is loaded in-process; apps with private metadata are listed first
# to avoid SQLModel global-metadata pollution where possible.
KNOWN_DBS: dict[str, Any] = {
    "coordinator": {
        "type": "sqlmodel",
        "path": _data_dir() / "coordinator.db",
        "modules": ["coordinator_api.main"],
        "metadata": ["sqlmodel.SQLModel.metadata"],
        "required_tables": ["job", "escrow", "miner"],
    },
    "governance": {
        "type": "sqlmodel",
        "path": _data_dir() / "governance_service.db",
        "modules": ["governance_service.domain.governance", "governance_service.domain.base"],
        "metadata": ["governance_service.domain.base.governance_metadata"],
        "required_tables": ["proposals", "votes"],
    },
    "trading": {
        "type": "sqlmodel",
        "path": _data_dir() / "trading_service.db",
        "modules": [
            "trading_service.domain.inter_chain",
            "trading_service.domain.trading",
            "trading_service.domain.base",
        ],
        "metadata": [
            "trading_service.domain.base.trading_metadata",
            "sqlmodel.SQLModel.metadata",
        ],
        "required_tables": ["trade_requests"],
    },
    "gpu": {
        "type": "sqlmodel",
        "path": _data_dir() / "gpu_service.db",
        "modules": [
            "gpu_service.domain.gpu_market",
            "gpu_service.domain.base",
        ],
        "metadata": [
            "gpu_service.domain.base.gpu_metadata",
            "sqlmodel.SQLModel.metadata",
        ],
        "required_tables": ["gpu_registry"],
    },
    "edge": {
        "type": "sqlmodel",
        "path": _data_dir() / "aitbc_edge.db",
        "modules": [
            "aitbc_edge.schemas.database",
            "aitbc_edge.schemas.gpu",
            "aitbc_edge.schemas.island",
            "aitbc_edge.schemas.metrics",
            "aitbc_edge.schemas.serve",
        ],
        "metadata": ["sqlmodel.SQLModel.metadata"],
        "required_tables": ["compute_requests"],
    },
    "market": {
        "type": "sqlmodel",
        "path": _data_dir() / "marketplace_service.db",
        "modules": [
            "market_service.domain.market",
            "market_service.domain.base",
        ],
        "metadata": [
            "market_service.domain.base.market_metadata",
            "sqlmodel.SQLModel.metadata",
        ],
        "required_tables": ["bids", "marketplaceoffer"],
    },
    "exchange": {
        "type": "static",
        "path": _data_dir() / "exchange" / "exchange.db",
        "required_tables": ["trades", "orders"],
        "tables": {
            "trades": ["id", "amount", "price", "total", "created_at"],
            "orders": [
                "id",
                "order_type",
                "amount",
                "price",
                "total",
                "filled",
                "remaining",
                "status",
                "created_at",
                "user_address",
                "tx_hash",
            ],
            "marketplace_offers": [
                "id",
                "item",
                "item_type",
                "price",
                "wallet",
                "status",
                "description",
                "created_at",
            ],
            "marketplace_orders": [
                "id",
                "order_type",
                "item",
                "price",
                "wallet",
                "status",
                "created_at",
            ],
        },
    },
    "hermes": {
        "type": "static",
        "path": _data_dir() / "hermes_coin_requests.db",
        "tables": {
            "coin_requests": [
                "id",
                "sender",
                "recipient",
                "amount",
                "wallet_address",
                "status",
                "approval_mode",
                "approved_by",
                "approved_at",
                "rejection_reason",
                "created_at",
                "expires_at",
                "signed_transaction",
                "transaction_hash",
                "audit_log",
            ],
        },
    },
    # "agent_management" deliberately has no entry: agent_management.db was
    # the deleted aitbc-agent-management app's store (removed v0.10.7); no
    # code path creates that filename post-reset — the agent_executions
    # table is coordinator_api's and lives in coordinator.db. A file by
    # that name is a legacy leftover and surfaces via _auto_discover.
    "agent_coordinator": {
        "type": "static",
        "path": _data_dir() / "agent_coordinator.db",
        "tables": {
            "messages": ["message_id", "data", "sender", "receiver", "timestamp", "status"],
        },
    },
    "agent_coin_requests": {
        "type": "static",
        "path": _data_dir() / "agent_coin_requests.db",
        "tables": {
            "coin_requests": [
                "id",
                "sender",
                "recipient",
                "amount",
                "wallet_address",
                "status",
                "approval_mode",
                "approved_by",
                "approved_at",
                "rejection_reason",
                "created_at",
                "expires_at",
                "signed_transaction",
                "transaction_hash",
                "audit_log",
            ],
        },
    },
    "keystore": {
        "type": "static",
        "path": _data_dir() / "keystore.db",
        "tables": {
            "wallets": [
                "wallet_id",
                "public_key",
                "salt",
                "nonce",
                "ciphertext",
                "metadata",
                "created_at",
                "updated_at",
            ],
            "wallet_access_log": [
                "id",
                "wallet_id",
                "action",
                "timestamp",
                "success",
                "ip_address",
            ],
        },
    },
    "wallet_ledger": {
        "type": "static",
        "path": _data_dir() / "wallet_ledger.db",
        "tables": {
            "wallets": ["wallet_id", "public_key", "metadata"],
            "wallet_events": ["id", "wallet_id", "event_type", "payload", "created_at"],
        },
    },
}


DB_SERVICE_MAP: dict[str, str | None] = {
    "blockchain": "aitbc-blockchain-node",
    "coordinator": "aitbc-coordinator-api",
    "governance": "aitbc-governance",
    "trading": "aitbc-trading",
    "gpu": "aitbc-gpu",
    "edge": "aitbc-edge",
    "market": "aitbc-market",
    "exchange": "aitbc-exchange",
    "hermes": "aitbc-agent-coordinator",
    "agent_coordinator": "aitbc-agent-coordinator",
    "agent_coin_requests": "aitbc-agent-coordinator",
    "keystore": "aitbc-wallet",
    "wallet_ledger": "aitbc-wallet",
}


def _get_node_role() -> str:
    """Read node role from environment files, matching link-systemd.sh logic."""
    env: dict[str, str] = {}
    for env_file in ("/etc/aitbc/blockchain.env", "/etc/aitbc/node.env"):
        p = Path(env_file)
        if not p.exists():
            continue
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip().strip("\"'")
            if key in ("BLOCKCHAIN_MODE", "MARKET_ROLE", "HARDWARE_PROFILE"):
                env[key] = value
    mode = env.get("BLOCKCHAIN_MODE", "follower")
    market = env.get("MARKET_ROLE", "customer")
    hw = env.get("HARDWARE_PROFILE", "nogpu")
    return f"{mode}:{market}:{hw}"


def _get_allowed_services(role: str) -> set[str] | None:
    """Return the set of aitbc-* service basenames for a role, or None for all."""
    if role == "all":
        return None
    parts = role.split(":")
    if len(parts) != 3:
        return None
    mode, market, _ = parts

    infra = {"aitbc-load-secrets", "aitbc-recovery"}
    base = {
        "aitbc-blockchain-node",
        "aitbc-blockchain-rpc",
        "aitbc-wallet",
        "aitbc-recovery",
        "aitbc-monitoring",
        "aitbc-backup",
        "aitbc-trading",
        "aitbc-governance",
    }
    hub = {
        "aitbc-blockchain-p2p",
        "aitbc-coordinator-api",
        "aitbc-api-gateway",
        "aitbc-exchange",
        "aitbc-market",
        "aitbc-bridge-monitor",
        "aitbc-blockchain-event-bridge",
        "aitbc-agent-coordinator",
        "aitbc-blockchain-explorer",
    }
    follower = {"aitbc-blockchain-explorer"}
    shop = {
        "aitbc-gpu",
        "aitbc-miner",
        "aitbc-coordinator-api",
        "aitbc-edge",
        "aitbc-pool-hub",
        "aitbc-market",
    }

    services: set[str] = set(infra) | set(base)
    if mode == "hub":
        services |= hub
    else:
        services |= follower
    if market == "shop":
        services |= shop
    return services


def _systemd_dir() -> Path:
    # Env override so tests drive linkage scenarios from scratch dirs —
    # the real path is only ever the default.
    return Path(os.environ.get("AITBC_SYSTEMD_DIR", "/etc/systemd/system"))


def _is_service_linked(service: str | None) -> bool:
    if not service:
        return True
    return (_systemd_dir() / f"{service}.service").exists()


def _linkage_meaningful() -> bool:
    """True when this host actually links aitbc units through systemd — the
    only situation where linkage says anything about which databases are
    live. A host with no aitbc units at all (dev machines, test fixtures)
    keeps the role-theoretic selection so verification stays possible."""
    return any(_systemd_dir().glob("aitbc-*.service"))


def _role_filter(role: str | None) -> set[str] | None:
    """Return allowed service set for a role.

    If role is None and environment files are present, derive the role from them.
    If no environment files are present, fall back to actually linked systemd units.
    Returns None to mean 'all' (no filtering).
    """
    if role == "all":
        return None
    if role:
        return _get_allowed_services(role)
    env_present = any(Path(f).exists() for f in ("/etc/aitbc/blockchain.env", "/etc/aitbc/node.env"))
    if env_present:
        return _get_allowed_services(_get_node_role())
    systemd_dir = Path("/etc/systemd/system")
    links = list(systemd_dir.glob("aitbc-*.service"))
    if not links:
        return None
    return {link.stem for link in links}


def _known_db_paths(selected: Collection[str] | None = None) -> set[Path]:
    paths: set[Path] = set()
    for name, cfg in KNOWN_DBS.items():
        if selected is not None and name not in selected:
            continue
        if "path" in cfg:
            paths.add(Path(cfg["path"]).resolve())
    return paths


def _auto_discover(checked: set[Path], unselected_known: set[Path] | None = None) -> list[str]:
    """Return warnings for non-empty SQLite files that are not in the known set.

    Skips legacy, backup and test databases (pre-migrate*, backup*, test_*) and
    non-active chain databases so the output is not swamped by old copies.
    Also skips known DBs that belong to services not linked for this node role.
    """
    warnings: list[str] = []
    data_dir = _data_dir()
    if not data_dir.exists():
        return warnings

    active_chain_ids = set(_active_chain_ids())

    for db_path in data_dir.rglob("*.db"):
        rel = db_path.relative_to(data_dir)
        if _auto_discover_skip(db_path, rel, active_chain_ids, checked, unselected_known):
            continue
        if _actual_tables(db_path):
            warnings.append(f"Unverified database (not in schema registry): {db_path}")
    return warnings


def _auto_discover_skip(
    db_path: Path,
    rel: Path,
    active_chain_ids: set[str],
    checked: set[Path],
    unselected_known: set[Path] | None,
) -> bool:
    """True when an auto-discovered .db file should be skipped (see _auto_discover)."""
    resolved = db_path.resolve()
    if resolved in checked:
        return True
    if not db_path.exists():
        return True

    parts = rel.parts
    if any(
        part.lower().startswith("pre-migrate") or "backup" in part.lower() or part.lower().startswith("test_")
        for part in parts
    ):
        return True

    # Skip non-active island chain databases and the legacy root chain.db
    # unless _collect_chain_dbs already added it to the checked set.
    if db_path.name == "chain.db":
        if rel.parent == Path("."):
            return True  # legacy root chain.db; checked if it is the active fallback
        if rel.parent.name not in active_chain_ids:
            return True  # old / test island chain db

    if unselected_known and resolved in unselected_known:
        return True
    return False


def _select_dbs(dbs: list[str] | None, allowed_services: set[str] | None) -> list[str]:
    """Resolve the list of DB names to check for a role."""
    if dbs:
        return list(dbs)
    selected: list[str] = []
    for name in KNOWN_DBS:
        if name == "blockchain":
            continue
        svc = DB_SERVICE_MAP.get(name)
        if allowed_services is None or (svc and svc in allowed_services):
            selected.append(name)
    if allowed_services is None or "aitbc-blockchain-node" in allowed_services:
        selected.append("blockchain")
    return selected


def _check_db_cfg(cfg: dict[str, Any], db_path: Path, repair: bool) -> tuple[list[str], list[str]]:
    """Check (or repair) one known DB. Returns (errors, actions)."""
    if cfg["type"] == "sqlmodel":
        metadata_list = _load_metadata(cfg["modules"], cfg["metadata"])
        if repair:
            repairs, errs = _repair_sqlmodel_db(db_path, metadata_list, cfg.get("required_tables"))
            return errs, repairs
        return _check_sqlmodel_db(db_path, metadata_list, cfg.get("required_tables")), []
    if cfg["type"] == "static":
        return _check_static_db(db_path, cfg["tables"], cfg.get("required_tables")), []
    return [], []


def _check_blockchain_dbs(repair: bool, checked_paths: set[Path]) -> tuple[list[str], list[str], list[str]]:
    """Check (or repair) every active chain database. Returns (errors, warnings, actions)."""
    errors: list[str] = []
    warnings: list[str] = []
    actions: list[str] = []
    chain_dbs = _collect_chain_dbs()
    if not chain_dbs:
        warnings.append("No active chain database found")
        return errors, warnings, actions
    metadata_list = _load_metadata(
        ["aitbc_chain.database"],
        ["aitbc_chain.database.chain_metadata"],
    )
    for db_path in chain_dbs:
        checked_paths.add(db_path.resolve())
        if repair:
            rep, err = _repair_sqlmodel_db(db_path, metadata_list, ["account", "block", "transaction"])
            actions.extend(rep)
            errors.extend(err)
        else:
            errors.extend(_check_sqlmodel_db(db_path, metadata_list, ["account", "block", "transaction"]))
    return errors, warnings, actions


def _apply_linkage_filter(selected: list[str]) -> tuple[list[str], list[str]]:
    """Drop auto-selected databases whose service is not linked on this node.

    #5286: role says which services the node SHOULD run; linkage says which
    it DOES run. A database whose service is not linked is a legacy leftover
    — nothing writes it, nothing migrates it, nothing heals it, so verifying
    it can only fail permanently (node2 carried a coordinator.db from its
    long-retired coordinator-api). The skip is visible whenever a populated
    file is actually present: it is still on disk and the operator should see
    why it is not being verified. Explicit `--db` selection bypasses this —
    an operator naming a database means it.
    """
    if not _linkage_meaningful():
        return list(selected), []
    live: list[str] = []
    warnings: list[str] = []
    for name in selected:
        svc = DB_SERVICE_MAP.get(name)
        if svc and not _is_service_linked(svc):
            cfg = KNOWN_DBS.get(name)
            if cfg and "path" in cfg and Path(cfg["path"]).exists() and _actual_tables(Path(cfg["path"])):
                warnings.append(f"Skipping {cfg['path']}: service {svc} is not linked on this node — legacy database?")
            continue
        live.append(name)
    return live, warnings


def check_all(
    dbs: list[str] | None = None, role: str | None = None, repair: bool = False
) -> tuple[list[str], list[str], list[str]]:
    _setup_pythonpath()
    errors: list[str] = []
    warnings: list[str] = []
    actions: list[str] = []

    allowed_services = _role_filter(role)
    selected = _select_dbs(dbs, allowed_services)

    if dbs is None:
        selected, skip_warnings = _apply_linkage_filter(selected)
        warnings.extend(skip_warnings)

    all_known_paths = _known_db_paths()
    checked_paths: set[Path] = _known_db_paths(set(selected) - {"blockchain"})
    unselected_known_paths = all_known_paths - checked_paths

    for name in selected:
        if name == "blockchain" or name.endswith("-chain"):
            continue
        cfg = KNOWN_DBS.get(name)
        if not cfg:
            warnings.append(f"Unknown DB name: {name}")
            continue

        db_path = Path(cfg["path"])
        checked_paths.add(db_path.resolve())

        errs, acts = _check_db_cfg(cfg, db_path, repair)
        errors.extend(errs)
        actions.extend(acts)

    if "blockchain" in selected:
        b_errors, b_warnings, b_actions = _check_blockchain_dbs(repair, checked_paths)
        errors.extend(b_errors)
        warnings.extend(b_warnings)
        actions.extend(b_actions)

    if dbs is None:
        warnings.extend(_auto_discover(checked_paths, unselected_known_paths))

    return errors, warnings, actions


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify AITBC DB schemas")
    parser.add_argument("--all", action="store_true", help="Check all known databases for this node role")
    parser.add_argument("--db", action="append", help="Check specific DB by name (may be repeated)")
    parser.add_argument(
        "--role", default=None, help="Node role for filtering (e.g. hub:customer:nogpu, follower:shop:gpu, or 'all')"
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    parser.add_argument(
        "--repair",
        action="store_true",
        help="Add missing columns that are nullable or have a default",
    )
    parser.add_argument("--aitbc-root", default=None, help="Override AITBC_ROOT")
    parser.add_argument("--data-dir", default=None, help="Override AITBC data directory")
    return parser


def _resolve_role(role: str | None) -> str | None:
    if role:
        return role
    if any(Path(f).exists() for f in ("/etc/aitbc/blockchain.env", "/etc/aitbc/node.env")):
        return _get_node_role()
    return None


def _emit_report(args: argparse.Namespace, errors: list[str], warnings: list[str], actions: list[str]) -> None:
    if args.json:
        print(json.dumps({"errors": errors, "warnings": warnings, "actions": actions}))
        return
    for a in actions:
        logger.warning(a)
    for w in warnings:
        logger.warning(w)
    for e in errors:
        logger.error(e)
    if not errors and not (warnings or actions):
        logger.info("All checked databases match their expected schema")


def _check_isolated(
    name: str, role: str | None, repair: bool, extra_env: dict[str, str]
) -> tuple[list[str], list[str], list[str]]:
    """Check one database in a fresh subprocess. Returns its (errors, warnings, actions).

    #5286: several services carry same-named copies of one another's tables —
    coordinator-api's gpu_market.py has columns the gpu service's own copy
    deliberately lacks. Every copy registers on SQLModel's ONE process-global
    metadata at import, so checking two databases in a single process unions
    the copies and the second check demands columns the owning service itself
    never creates, never migrates and never heals — a permanent failure no
    repair can fix (node2's gpu_service.db). A subprocess per database makes
    each import closure exactly the owning service's own, which is the only
    correct expectation."""
    cmd = [sys.executable, str(Path(__file__).resolve()), "--db", name, "--json"]
    if repair:
        cmd.append("--repair")
    cmd += ["--role", role or "all"]
    env = {**os.environ, **extra_env}
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=600)
    try:
        report = json.loads(proc.stdout)
        return list(report.get("errors", [])), list(report.get("warnings", [])), list(report.get("actions", []))
    except (ValueError, AttributeError):
        # A checker that cannot even report is a louder failure than any drift:
        # surface the raw output rather than guessing.
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return (
            [
                f"verify-db-schema --db {name} produced no report (rc={proc.returncode}): {detail[-1] if detail else 'no output'}"
            ],
            [],
            [],
        )


def check_all_isolated(role: str | None, repair: bool) -> tuple[list[str], list[str], list[str]]:
    """--all driver: linkage-aware selection in the parent, one subprocess per db."""
    errors: list[str] = []
    warnings: list[str] = []
    actions: list[str] = []

    extra_env: dict[str, str] = {}
    for var in ("AITBC_ROOT", "AITBC_DATA_DIR", "AITBC_SYSTEMD_DIR"):
        if var in os.environ:
            extra_env[var] = os.environ[var]

    # Selection and linkage filtering run once here, import-free; each selected
    # database is then checked in its own process. The linkage warnings are
    # computed by a dry in-process pass that never reaches the metadata loads.
    allowed_services = _role_filter(role)
    selected = _select_dbs(None, allowed_services)
    selected, skip_warnings = _apply_linkage_filter(selected)
    warnings.extend(skip_warnings)

    for name in sorted(selected):
        errs, warns, acts = _check_isolated(name, role, repair, extra_env)
        errors.extend(errs)
        warnings.extend(warns)
        actions.extend(acts)

    checked_paths = _known_db_paths(set(selected) - {"blockchain"})
    if "blockchain" in selected:
        # The chain check runs in the subprocess, so its paths never reach this
        # process's checked set — add them here or auto-discover reports the
        # very chain databases the blockchain checker just verified.
        checked_paths |= {db.resolve() for db in _collect_chain_dbs()}
    all_known = _known_db_paths()
    warnings.extend(_auto_discover(checked_paths, all_known - checked_paths))

    return errors, warnings, actions


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()

    if args.aitbc_root:
        os.environ["AITBC_ROOT"] = args.aitbc_root
    if args.data_dir:
        os.environ["AITBC_DATA_DIR"] = args.data_dir

    if not args.all and not args.db:
        parser.error("use --all or --db <name>")

    role = _resolve_role(args.role)
    if args.all:
        errors, warnings, actions = check_all_isolated(role, repair=args.repair)
    else:
        errors, warnings, actions = check_all(args.db, role=role, repair=args.repair)

    _emit_report(args, errors, warnings, actions)

    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
