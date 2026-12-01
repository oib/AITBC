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

import click

from .config import Config
from .ledger import DailyLedger


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aitbc_ops_signer.reconcile")
    parser.add_argument("command", choices=["list", "fill", "clear"])
    parser.add_argument("args", nargs="*")
    ns = parser.parse_args(argv)
    if ns.command == "list":
        if ns.args:
            parser.error("list takes no arguments")
        rows = DailyLedger(Config.from_env().ledger_path).unreconciled()
        if not rows:
            click.echo("no unreconciled rows")
            return 0
        for r in rows:
            click.echo(f"id={r['id']} ts={r['ts']:.0f} amount_units={r['amount_units']} memo={r['memo']} to={r['to_addr']}")
        return 0
    if ns.command == "fill":
        if len(ns.args) != 2:
            parser.error("fill needs <row_id> <tx_hash>")
        row_id, tx_hash = int(ns.args[0]), ns.args[1]
    else:
        if len(ns.args) != 1:
            parser.error("clear needs <row_id>")
        row_id, tx_hash = int(ns.args[0]), None
    ledger = DailyLedger(Config.from_env().ledger_path)
    if ns.command == "fill":
        if ledger.reconcile(row_id, tx_hash):
            click.echo(f"row {row_id}: tx_hash recorded")
            return 0
        click.echo(f"row {row_id}: not found or already has a tx_hash", err=True)
        return 1
    ledger.release(row_id)
    click.echo(f"row {row_id}: cleared")
    return 0


if __name__ == "__main__":
    sys.exit(main())
