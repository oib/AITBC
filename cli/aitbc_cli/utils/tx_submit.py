"""Shared signed-transaction submit helper (#4433).

Every ``POST /rpc/transaction`` site must treat a post-send failure as
"outcome unknown", not "failed": the node may have mempool-accepted the
tx, and a blind retry signs a NEW nonce (the pending-floor lookahead
skips past the in-flight tx) — a second payment. On an ambiguous
outcome the helper prints the precomputed canonical tx hash plus a
check-before-retry line, then aborts. Definite refusals (4xx, pre-send
transport errors) still raise ``NetworkError`` for the caller's own
message.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import click

from aitbc.exceptions import AmbiguousRequestError, NetworkError

from .error_handling import abort


def canonical_tx_hash(tx: dict[str, Any]) -> str:
    """The hash the node assigns at mempool admission.

    ``mempool.add`` computes sha256 over the canonical JSON of the posted
    body, so the CLI can reproduce it before submit — an ambiguous
    outcome still names the tx to reconcile.
    """
    canonical = json.dumps(tx, sort_keys=True, separators=(",", ":")).encode()
    return "0x" + hashlib.sha256(canonical).hexdigest()


def submit_unknown_message(tx: dict[str, Any]) -> str:
    tx_hash = canonical_tx_hash(tx)
    return (
        f"Transaction submit outcome unknown — the node may have accepted tx {tx_hash}. "
        f"Check `aitbc transactions status {tx_hash}` before retrying: while it is "
        "pending a retry signs a NEW nonce and pays twice."
    )


def submit_signed_tx(
    ctx: click.Context | None,
    client: Any,
    tx: dict[str, Any],
    *,
    endpoint: str = "/rpc/transaction",
) -> dict[str, Any]:
    """POST the signed tx; ambiguous post-send outcomes abort with the hash.

    ``client`` is the caller's already-configured ``AITBCHTTPClient`` —
    tests patch the class at each command module, so the helper must not
    build its own. Returns the node's response body — ``transaction_hash``
    is guaranteed present (a 200 without one is the same ambiguous class:
    the node may still have admitted the tx). Raises ``NetworkError`` for
    definite failures so callers keep their own refusal messages, and
    ``CLIError`` (via ``abort``) for the unknown-outcome case — callers
    with a broad ``except`` must re-raise ``CLIError`` first.
    """
    try:
        result: dict[str, Any] = client.post(endpoint, json=tx)
    except AmbiguousRequestError as e:
        abort(ctx, submit_unknown_message(tx), from_exception=e)
        raise click.Abort() from e  # unreachable — abort() always raises
    except NetworkError:
        raise
    if not result.get("transaction_hash"):
        abort(ctx, submit_unknown_message(tx))
        raise click.Abort()  # unreachable — abort() always raises
    return result
