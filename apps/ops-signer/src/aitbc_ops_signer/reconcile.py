"""Operator reconcile path for hashless ledger rows (#3491).

A spend whose send outcome was never recorded (ambiguous send, crash
between admit and ``record_tx_hash``) keeps ``tx_hash`` NULL. Those
rows are never auto-pruned and keep blocking identical retries — the
dedupe that prevents double-pay depends on them. The socket protocol
deliberately exposes no client-callable reconcile, so an operator
resolves each row here, against the chain, by hand:

    python -m aitbc_ops_signer.reconcile list
    python -m aitbc_ops_signer.reconcile fill <row_id> <tx_hash>
    python -m aitbc_ops_signer.reconcile clear <row_id>

``fill`` records the hash the send actually landed under. ``clear``
deletes the row — use only after proving the send never landed
(e.g. the nonce was never consumed); clearing a live send removes
the dedupe and frees cap headroom for a double-pay.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

import click

from .config import Config
from .ledger import DailyLedger

# #5108: a hash written at pool admission proves nothing about payment — the
# pool evicts dead transactions long before the ledger's 7-day retention
# prune, so an unsealed hash older than this horizon is operator signal, not
# in-flight noise. One hour is deliberately far past any realistic sealing
# delay; the flag exists for deployments whose chain behaves otherwise.
DEFAULT_CHECK_MIN_AGE_SECONDS = 3600.0


def unsealed_hashed_rows(
    ledger: DailyLedger,
    probe,
    *,
    min_age_seconds: float = DEFAULT_CHECK_MIN_AGE_SECONDS,
    now: float | None = None,
) -> list[dict]:
    """Hashed spend rows older than the horizon whose chain read is not sealed.

    ``probe`` is ``callable(tx_hash) -> "sealed" | "pending" | "absent" | None``
    — the signer's read-only chain probe shape. Rows the probe cannot decide
    (None) are listed with ``chain_status`` "unknown": an unreadable chain is
    operator signal too, never a reason to hide the row. Read-only — the
    decision to pay again stays with the operator, per the audit.
    """
    import time as _time

    cutoff = (_time.time() if now is None else now) - min_age_seconds
    out: list[dict] = []
    for row in ledger.hashed_spends():
        if row["ts"] >= cutoff:
            continue
        status = probe(row["tx_hash"])
        if status == "sealed":
            continue
        out.append({**row, "chain_status": status if isinstance(status, str) else "unknown"})
    return out


def _chain_probe(config: Config):
    """The real chain probe for the CLI: read-only, no wallet material."""
    from aitbc.network.client import AITBCHTTPClient

    def probe(tx_hash: str) -> str | None:
        try:
            http = AITBCHTTPClient(base_url=config.rpc_url, timeout=30)
            try:
                # Any: the annotation promises dict but the wire can answer
                # otherwise — the isinstance below is a real runtime check.
                tx: Any = http.get(f"/rpc/transaction/{tx_hash}")
            except Exception as e:  # noqa: BLE001
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status == 404:
                    return "absent"
                return None
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(tx, dict):
            return None
        block_height = tx.get("block_height")
        if tx.get("status") == "confirmed" and isinstance(block_height, int) and not isinstance(block_height, bool):
            return "sealed"
        return "pending"

    return probe


def _cmd_check(min_age_seconds: float) -> int:
    config = Config.from_env()
    ledger = DailyLedger(config.ledger_path)
    rows = unsealed_hashed_rows(ledger, _chain_probe(config), min_age_seconds=min_age_seconds)
    if not rows:
        click.echo("no unsealed hashed rows")
        return 0
    for r in rows:
        click.echo(
            f"id={r['id']} ts={r['ts']:.0f} amount_units={r['amount_units']} memo={r['memo']} "
            f"to={r['to_addr']} tx_hash={r['tx_hash']} chain_status={r['chain_status']}"
        )
    return 0


def _cmd_list() -> int:
    rows = DailyLedger(Config.from_env().ledger_path).unreconciled()
    if not rows:
        click.echo("no unreconciled rows")
        return 0
    for r in rows:
        click.echo(f"id={r['id']} ts={r['ts']:.0f} amount_units={r['amount_units']} memo={r['memo']} to={r['to_addr']}")
    return 0


def _cmd_fill(row_id: int, tx_hash: str) -> int:
    ledger = DailyLedger(Config.from_env().ledger_path)
    if ledger.reconcile(row_id, tx_hash):
        click.echo(f"row {row_id}: tx_hash recorded")
        return 0
    click.echo(f"row {row_id}: not found or already has a tx_hash", err=True)
    return 1


def _cmd_clear(row_id: int) -> int:
    DailyLedger(Config.from_env().ledger_path).release(row_id)
    click.echo(f"row {row_id}: cleared")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aitbc_ops_signer.reconcile")
    parser.add_argument("command", choices=["list", "fill", "clear", "check"])
    parser.add_argument("args", nargs="*")
    parser.add_argument("--min-age-seconds", type=float, default=DEFAULT_CHECK_MIN_AGE_SECONDS)
    ns = parser.parse_args(argv)
    if ns.command == "check":
        if ns.args:
            parser.error("check takes no positional arguments")
        return _cmd_check(ns.min_age_seconds)
    if ns.command == "list":
        if ns.args:
            parser.error("list takes no arguments")
        return _cmd_list()
    if ns.command == "fill":
        if len(ns.args) != 2:
            parser.error("fill needs <row_id> <tx_hash>")
        return _cmd_fill(int(ns.args[0]), ns.args[1])
    if len(ns.args) != 1:
        parser.error("clear needs <row_id>")
    return _cmd_clear(int(ns.args[0]))


if __name__ == "__main__":
    sys.exit(main())
