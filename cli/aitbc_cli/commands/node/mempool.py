"""
Mempool abort-requeue dead-letter operator commands (#4884).

``aitbc node mempool dead-letter`` inspects the dead-letter store
(read-only); ``aitbc node mempool requeue`` deliberately returns one row to
the requeue outbox. Requeued rows are admitted only through the node's
normal ``add`` admission path on the next proposal selection — the command
cannot bypass admission and requires ``--confirm``.
"""

import json

import click

from aitbc_cli.utils import error, output, success
from aitbc_cli.utils.http_client import NetworkError

from .chain import _chain_rpc_abort, _rpc_client_for


def dead_letter_command(ctx, chain_id, limit, node_url):
    """List dead-lettered requeue rows — read-only inspect."""
    rpc_url, client = _rpc_client_for(ctx, node_url)
    params = {"limit": limit}
    if chain_id:
        params["chain_id"] = chain_id
    try:
        result = client.get("/rpc/mempool/requeue/dead-letter", params=params)
    except NetworkError as e:
        _chain_rpc_abort(rpc_url, e)
    finally:
        client.close()

    rows = result.get("dead_letters", []) if isinstance(result, dict) else []
    fmt = ctx.obj.get("output", "table") if ctx.obj else "table"
    if fmt == "json":
        output(result, fmt)
        return
    if not rows:
        output("No dead-lettered requeue rows", fmt)
        return
    table = [
        {
            "Tx Hash": r.get("tx_hash", ""),
            "Attempts": r.get("attempts", ""),
            "Terminal Reason": r.get("terminal_reason", ""),
            "Last Error": (r.get("last_error") or "")[:80],
            "Archived At": r.get("archived_at", ""),
        }
        for r in rows
        if isinstance(r, dict)
    ]
    output(table, fmt, title=f"Mempool requeue dead-letter ({result.get('chain_id', '')})")


def requeue_command(ctx, tx_hash, chain_id, node_url, confirm):
    """Requeue one dead-lettered tx back to the outbox (needs confirm)."""
    if not confirm:
        error("Refusing: dead-letter requeue is a deliberate operator action — pass --confirm.")
        raise click.Abort()
    rpc_url, client = _rpc_client_for(ctx, node_url)
    body: dict = {"tx_hash": tx_hash, "confirm": True}
    if chain_id:
        body["chain_id"] = chain_id
    try:
        result = client.post("/rpc/mempool/requeue/dead-letter/requeue", json=body)
    except NetworkError as e:
        _chain_rpc_abort(rpc_url, e)
    finally:
        client.close()

    fmt = ctx.obj.get("output", "table") if ctx.obj else "table"
    if fmt == "json":
        output(result, fmt)
        return
    if isinstance(result, dict) and result.get("requeued"):
        success(
            f"Requeued {result.get('tx_hash', tx_hash)} on {result.get('chain_id', '')} "
            f"(was: {result.get('terminal_reason', 'unknown')}) — admission runs through the normal add path"
        )
    else:
        error(f"Requeue failed: {result}")
        raise click.Abort()


def _parse_seed_content(content_json):
    """Parse --content into a tx-payload dict; aborts on bad input."""
    if not content_json:
        return None
    try:
        content = json.loads(content_json)
    except json.JSONDecodeError as e:
        error(f"--content is not valid JSON: {e}")
        raise click.Abort() from e
    if not isinstance(content, dict):
        error("--content must be a JSON object (the tx payload).")
        raise click.Abort()
    return content


def seed_command(ctx, tx_hash, content_json, chain_id, node_url, confirm, error_label):
    """Seed a requeue-outbox row — sandbox DLQ drills only (#4962)."""
    if not confirm:
        error("Refusing: outbox seeding is a deliberate operator action — pass --confirm.")
        raise click.Abort()
    content = _parse_seed_content(content_json)
    rpc_url, client = _rpc_client_for(ctx, node_url)
    body: dict = {"tx_hash": tx_hash, "confirm": True}
    if content is not None:
        body["content"] = content
    if chain_id:
        body["chain_id"] = chain_id
    if error_label:
        body["error"] = error_label
    try:
        result = client.post("/rpc/mempool/requeue/outbox/seed", json=body)
    except NetworkError as e:
        _chain_rpc_abort(rpc_url, e)
    finally:
        client.close()

    fmt = ctx.obj.get("output", "table") if ctx.obj else "table"
    if fmt == "json":
        output(result, fmt)
        return
    if isinstance(result, dict) and result.get("seeded"):
        success(
            f"Seeded {result.get('tx_hash', tx_hash)} into the requeue outbox on "
            f"{result.get('chain_id', '')} (content: {result.get('content_source', 'explicit')}) — "
            "admission runs through the normal retry_requeue_outbox → add path"
        )
    else:
        error(f"Seed failed: {result}")
        raise click.Abort()
