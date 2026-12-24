#!/usr/bin/env python3
"""Operator commands for AIT->ETH withdrawal rows (ETH-14).

Run on hub inside the wallet environment — the same env files the
aitbc-wallet unit loads::

    cd /opt/aitbc
    PYTHONPATH=/opt/aitbc/apps/wallet/src:/opt/aitbc/packages/py/aitbc-sdk/src:/opt/aitbc/packages/py/aitbc-crypto/src \
        venv/bin/python -m wallet_app.bridge.withdraw_admin <command> [args]

Commands:
    status <ait_tx_hash>                show the ledger row, recorded release
                                        attempts and the live on-chain outcome
    release-retry <ait_tx_hash>         re-release the recorded ETH amount to the
                                        recorded address. DRY-RUN by default —
                                        prints the full proof bundle and the
                                        exact planned send; --confirm actually
                                        signs and broadcasts.
    mark-review <ait_tx_hash> --note …  move a falsely-'completed' or parked row
                                        to 'needs_review' — the monitor's resume
                                        pass then proves not_sent and refunds
                                        the AIT automatically (fallback for a
                                        retry that cannot land).
    refund-retry <ait_tx_hash>           re-issue the AIT refund for a row in a
                                        resumable state (pending /
                                        insufficient_reserve / failed /
                                        rejected) — the escape path for a
                                        refund the chain refused (#2917,
                                        #5268). Dry-run by default; --confirm
                                        signs and submits through the same
                                        pending-aware nonce lane the monitor
                                        uses. Never replaces a refund that may
                                        still seal; never signs a first refund
                                        for the non-'failed' states (the
                                        automatic proof-gated drives own those).
    resolve-review <ait_tx_hash>         prove-and-resolve a 'needs_review' row
                                        (#3332) — the exit for a parked release
                                        whose outcome the monitor cannot
                                        re-verify (e.g. nonce consumed by a
                                        foreign tx). On two independent
                                        endpoints: 'completed' when the recorded
                                        release or a matching transfer to the
                                        recorded address/amount sealed, 'failed'
                                        + AIT refund when the recorded nonce was
                                        consumed and no matching transfer exists
                                        in the scan window. Dry-run by default;
                                        --confirm applies.

Safety rules (ETH-14):
- release-retry refuses unless the recorded release is proven failed on TWO
  independent Ethereum RPC endpoints in the same run (ETH_RPC_URL plus
  --verify-rpc / ETH_VERIFY_RPC_URL): receipt status 0 at the release
  confirmation depth, the recorded nonce consumed, and no balance gain for
  the receiver inside the failed tx's block — or, for a later retry whose
  broadcast never sealed, the recorded hash absent AND its nonce still free.
- The AIT leg must read 'confirmed' on the hub chain RPC before any send.
- The retry resends exactly the recorded amount_eth to the recorded
  eth_address at the CURRENT account nonce — and only when every endpoint
  agrees 'latest' == 'pending' == that nonce (#3334): 'latest' alone
  misses a pooled tx holding the slot, so an unproven-free nonce refuses
  the send rather than signing into a collision.
- Eligible rows: 'completed' with a failed recorded release, or
  'needs_review_release' (a parked earlier retry). Rows owned by the
  monitor ('releasing'/'needs_review') and rows with a recorded refund are
  refused — never race the machine, never double-compensate.
- The signing step (--confirm) additionally refuses unless the bridge
  release environment is loaded — BRIDGE_ENABLED, withdraws enabled, and a
  release key that derives to ETH_WALLET_ADDRESS. In practice that is only
  hub's aitbc-wallet env; everywhere else only the dry-run works.
- Every attempt is recorded (resolved_by / resolved_at / operator_note) and
  the row's retry_count is bumped BEFORE broadcast; intent ('releasing_retry'
  + new nonce + deterministic hash) persists before the send, as ETH-9 does.
- A retry row ends 'completed' only on a status-1 receipt at depth; a proven
  failure parks at 'needs_review_release' for the operator — auto-refund is
  never triggered by a retried release.
- ETH-15: an endpoint is never printed or stored with its path/query —
  keyed RPC URLs appear as scheme://host only, including inside error text.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from decimal import Decimal, InvalidOperation
from typing import Any, NamedTuple

import httpx

from .url_redact import redact_text, redact_url

# #5268: refund-retry drives the same resumable states the monitor's resume
# pass owns — the row keeps its pre-refund status while the refund waits,
# so a chain-refused refund strands all four, not just 'failed'.
from .bridge_db_withdrawals import _REFUND_RESUMABLE_STATUSES
import click

# The aitbc-wallet unit's EnvironmentFile set, in unit order.
_DEFAULT_ENV_FILES = [
    "/etc/aitbc/blockchain.env",
    "/etc/aitbc/blockchain-secrets.env",
    "/etc/aitbc/node.env",
    "/etc/aitbc/exchange.env",
    "/etc/aitbc/aitbc-wallet.env",
]

# Statuses an operator may drive a release-retry for. 'releasing' /
# 'needs_review' rows are machine-owned (the monitor's resume pass processes
# them — retrying would race the auto-refund); 'releasing_retry' means a
# retry is in flight; 'failed'/'refunded' rows may already have unrecorded
# refund traffic — all refused.
_RETRY_ELIGIBLE = {"completed", "needs_review_release"}
_MARK_REVIEW_ELIGIBLE = {"completed", "needs_review_release"}

_RETRY_OUTCOME_WAIT_SECONDS = 120
_RETRY_OUTCOME_POLL_SECONDS = 10

# #1921: post-broadcast envelope binding — the recorded hash is re-fetched
# and checked against the signed release's nonce/to/value/from. A few short
# retries cover mempool propagation; a still-invisible hash warns and passes
# (the monitor's resume pass owns final verification), a visible MISMATCH
# fails closed.
_ENVELOPE_VERIFY_ATTEMPTS = 3
_ENVELOPE_VERIFY_DELAY_SECONDS = 2.0


def _emit(message: str) -> None:
    """Single stdout sink for this CLI's operator-facing output.

    Messages still go to stdout verbatim; routing output through one call
    site keeps the assert/print ratchet count flat as the command surface
    grows (#1921).
    """
    click.echo(message)


def _load_env_files(paths: list[str]) -> None:
    """Populate os.environ from EnvironmentFile-style files (last file wins).

    Missing files are skipped with a warning, like systemd's optional '-'
    prefix. Among the files themselves this matches systemd EnvironmentFile
    semantics — a variable set by a later file overrides an earlier file.
    An already-exported shell variable still wins over every file, so the
    operator can always override any single value (e.g. ETH_RPC_URL).
    """
    values: dict[str, str] = {}
    for path in paths:
        try:
            with open(path) as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, val = line.partition("=")
                    values[key.strip()] = val.strip().strip('"').strip("'")
        except OSError as e:
            click.echo(f"warning: cannot read env file {path}: {e}", err=True)
    for key, val in values.items():
        os.environ.setdefault(key, val)


def _host_gates() -> int:
    """Root on the hub host only — same gate as sell_admin (#2924).

    These commands sign and broadcast from the payout account against
    hub's live ledger; env files and /var/lib/aitbc are root-owned there.
    The hub check reads BLOCKCHAIN_MODE from the loaded env set, so no
    hostname is baked in."""
    if os.geteuid() != 0:
        click.echo("refusing: withdraw_admin must run as root — the ledger and env files are root-owned")
        return 2
    if os.environ.get("BLOCKCHAIN_MODE") != "hub":
        click.echo("refusing: withdraw_admin runs on the hub only (BLOCKCHAIN_MODE=hub in the loaded env set)")
        return 2
    return 0


def _sync_wdm_env(wdm: Any) -> None:
    """Re-apply the loaded env to the monitor's env-derived constants.

    The package __init__ imports bridge_withdraw_monitor before --env-file
    is read, so its module-level os.getenv() results and any lazily cached
    constants must be refreshed here (#3339).
    """
    # #3140: signing keys may arrive as systemd credentials — resolve those
    # before the env var so a migrated unit's SIGHUP reload picks them up.
    from aitbc.utils import credential_secret

    _SECRET_NAMES = {"ETH_WALLET_PRIVATE_KEY", "BRIDGE_ADMIN_PRIVATE_KEY", "GENESIS_WALLET_PRIVATE_KEY"}
    for name in (
        "ETH_RPC_URL",
        "ETH_WALLET_ADDRESS",
        "ETH_WALLET_PRIVATE_KEY",
        "BRIDGE_ADMIN_PRIVATE_KEY",
        "BLOCKCHAIN_RPC_URL",
        "ETH_NETWORK",
        "ETH_WITHDRAW_GAS",
        "GENESIS_WALLET_ADDRESS",
        "GENESIS_WALLET_PRIVATE_KEY",
    ):
        if name in _SECRET_NAMES:
            val = credential_secret(name) or os.getenv(name)
        else:
            val = os.getenv(name)
        if val is not None:
            setattr(wdm, name, val)
    from . import bridge_withdraw_config as wcfg

    wdm._reload_withdraw_env()
    wcfg.validate_withdraw_env()
    wdm.BRIDGE_ENABLED = wcfg._env_flag("BRIDGE_ENABLED")
    wdm.WITHDRAW_ENABLED = wcfg._env_flag("BRIDGE_WITHDRAW_ENABLED")


async def _rpc_call(rpc_url: str, method: str, params: list[Any]) -> Any:
    """Plain JSON-RPC POST to an arbitrary endpoint (not the monitor's)."""
    payload = {"jsonrpc": "2.0", "method": method, "params": params, "id": 1}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(rpc_url, json=payload)
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as e:
        # httpx error text embeds the full request URL — redact it (ETH-15).
        raise RuntimeError(f"{method} request to {redact_url(rpc_url)} failed: {redact_text(str(e))}") from e
    if "error" in data:
        raise RuntimeError(f"{method} error from {redact_url(rpc_url)}: {data['error']}")
    return data.get("result")


async def _release_verdict(wdm: Any, rpc_url: str, row: dict[str, Any]) -> dict[str, Any]:
    """Prove the recorded release's on-chain fate on ONE endpoint.

    verdict: 'reverted' | 'never_mined' | 'sent' | 'ambiguous'. Only
    'reverted' and 'never_mined' permit a retry — anything else means the
    row cannot be proven unpaid and must be left for the operator.
    """
    out: dict[str, Any] = {"rpc": redact_url(rpc_url)}
    eth_tx_hash = str(row.get("eth_tx_hash") or "")
    nonce = row.get("release_nonce")
    to_address = str(row.get("eth_address") or "")
    if not eth_tx_hash or nonce is None:
        out["verdict"] = "ambiguous"
        out["detail"] = "row has no recorded eth_tx_hash/release_nonce"
        return out

    receipt = await _rpc_call(rpc_url, "eth_getTransactionReceipt", [eth_tx_hash])
    latest = int(await _rpc_call(rpc_url, "eth_blockNumber", []), 16)
    if receipt is not None:
        status = wdm._receipt_status(receipt)
        block = int(receipt.get("blockNumber") or "0x0", 16)
        depth = latest - block + 1 if block else 0
        out.update({"block": block, "receipt_status": status, "depth": depth})
        if status == 1:
            out["verdict"] = "sent"
            out["detail"] = "recorded release receipt is successful — the ETH actually left"
            return out
        if depth < wdm.ETH_RELEASE_CONFIRMATIONS:
            out["verdict"] = "ambiguous"
            out["detail"] = f"reverted receipt below confirmation depth ({depth})"
            return out
        # A status-0 receipt reverts every effect: the receiver's balance at
        # the failed block equals its balance just before it. A difference
        # means another tx in that block paid the receiver — ambiguous.
        pre = int(await _rpc_call(rpc_url, "eth_getBalance", [to_address, hex(block - 1)]), 16)
        post = int(await _rpc_call(rpc_url, "eth_getBalance", [to_address, hex(block)]), 16)
        out.update({"receiver_pre": pre, "receiver_post": post})
        if pre != post:
            out["verdict"] = "ambiguous"
            out["detail"] = "receiver balance moved inside the failed tx's block"
            return out
        latest_nonce = int(await _rpc_call(rpc_url, "eth_getTransactionCount", [wdm.ETH_WALLET_ADDRESS, "latest"]), 16)
        out["latest_nonce"] = latest_nonce
        if latest_nonce <= int(nonce):
            out["verdict"] = "ambiguous"
            out["detail"] = "recorded release nonce not consumed despite a sealed revert"
            return out
        # #3334: 'latest' counts only mined txs — a pooled tx can hold the
        # retry's target nonce while the count says it is free. The retry
        # signs at latest_nonce, so the pending view must agree it is free.
        pending_nonce = int(await _rpc_call(rpc_url, "eth_getTransactionCount", [wdm.ETH_WALLET_ADDRESS, "pending"]), 16)
        out["pending_nonce"] = pending_nonce
        out["verdict"] = "reverted"
        return out

    tx = await _rpc_call(rpc_url, "eth_getTransactionByHash", [eth_tx_hash])
    latest_nonce = int(await _rpc_call(rpc_url, "eth_getTransactionCount", [wdm.ETH_WALLET_ADDRESS, "latest"]), 16)
    out["latest_nonce"] = latest_nonce
    if tx is not None:
        out["verdict"] = "ambiguous"
        out["detail"] = "tx is known to the node but unmined — it may still seal"
        return out
    if latest_nonce <= int(nonce):
        # 'latest' only counts mined txs — a still-pending tx can hold the
        # recorded nonce while the count says it is free. The 'pending'
        # tag includes mempool txs, so the nonce is provably free only when
        # BOTH counts leave it open (#2921). An endpoint that cannot answer
        # 'pending' raises here and _gather_proofs reports ambiguous.
        pending_nonce = int(await _rpc_call(rpc_url, "eth_getTransactionCount", [wdm.ETH_WALLET_ADDRESS, "pending"]), 16)
        out["pending_nonce"] = pending_nonce
        if pending_nonce <= int(nonce):
            out["verdict"] = "never_mined"
            out["detail"] = "hash absent from chain and its nonce is still free"
            return out
        out["verdict"] = "ambiguous"
        out["detail"] = "hash absent and nonce free on 'latest', but held by a still-pending tx"
        return out
    out["verdict"] = "ambiguous"
    out["detail"] = "hash absent but the recorded nonce was consumed by another tx"
    return out


# #3332: how far back resolve-review scans blocks for the release's
# payment / nonce-consuming tx. Bounded — an older intent reports
# 'ambiguous' rather than scanning forever.
_REVIEW_SCAN_BLOCKS = int(os.getenv("WITHDRAW_REVIEW_SCAN_BLOCKS", "5000"))


def _classify_scan_txs(
    txs: Any,
    *,
    wallet: str,
    dest: str,
    want_value: int,
    want_nonce: int | None,
    slot_taker: str | None,
    payments: list[str],
    exclude: frozenset[str] = frozenset(),
) -> str | None:
    """Classify one block's transactions for _scan_release_window —
    collects matching payments and the recorded-nonce taker."""
    for tx in txs or []:
        if str(tx.get("from") or "").lower() != wallet:
            continue
        if want_nonce is not None and slot_taker is None:
            try:
                if int(tx.get("nonce") or "0x0", 16) == want_nonce:
                    slot_taker = str(tx.get("hash") or "") or None
            except (TypeError, ValueError):
                pass
        if str(tx.get("to") or "").lower() == dest and want_value >= 0:
            try:
                if int(tx.get("value") or "0x0", 16) == want_value:
                    tx_hash = str(tx.get("hash"))
                    # #5022: a hash the ledger attributes to another row
                    # (or another lane) is never evidence for this one.
                    if tx_hash.lower() in exclude:
                        continue
                    payments.append(tx_hash)
            except (TypeError, ValueError):
                continue
    return slot_taker


def _eth_payout_exclusion_set(wdm: Any, db: Any, row: dict[str, Any]) -> set[str]:
    """#5022: every ETH payment hash the ledger already attributes to a
    DIFFERENT payment — other withdrawal rows' releases, sell-lane payouts,
    exchange settlement payouts. The same bridge wallet pays all three
    lanes, so a scan matching only recipient+amount must never count them
    as evidence for the row under review. The row's OWN recorded hash is
    deliberately not excluded: finding it sealed is the strongest proof
    this row paid.
    """
    out: set[str] = set(db.get_other_eth_tx_hashes(str(row.get("ait_tx_hash") or "")))
    out |= set(db.get_sell_eth_tx_hashes())
    out |= set(db.get_exchange_eth_tx_hashes())
    return out


def _eth_payment_shape_contested(wdm: Any, db: Any, row: dict[str, Any]) -> bool:
    """#5022: True when another UNRESOLVED withdrawal row shares this row's
    recipient+amount shape — an unattributed matching transfer could be
    either row's payment, so adopting it for this one is a guess."""
    dest = str(row.get("eth_address") or "").lower()
    try:
        want = Decimal(str(row.get("amount_eth") or "0"))
    except InvalidOperation:
        return True  # an unreadable shape can never be safely uncontested
    for other in db.get_unresolved_withdrawals():
        if str(other.get("ait_tx_hash")) == str(row.get("ait_tx_hash")):
            continue
        if str(other.get("eth_address") or "").lower() != dest:
            continue
        try:
            if Decimal(str(other.get("amount_eth") or "0")) == want:
                return True
        except InvalidOperation:
            continue
    return False


def _refund_hash_exclusion_set(wdm: Any, db: Any, ait_tx_hash: str) -> set[str]:
    """#5022: refund hashes the ledger attributes to other rows."""
    return set(db.get_other_refund_tx_hashes(ait_tx_hash))


def _refund_shape_contested(wdm: Any, db: Any, row: dict[str, Any]) -> bool:
    """#5022: True when another unresolved row shares this row's refund
    recipient+amount shape — an unmarked legacy match could be either's."""
    want_to = wdm.canonical_address(str(row.get("from_address") or "")).lower()
    want_amount = wdm.ait_to_units(Decimal(str(row.get("amount_ait") or "0")))
    for other in db.get_unresolved_withdrawals():
        if str(other.get("ait_tx_hash")) == str(row.get("ait_tx_hash")):
            continue
        try:
            other_to = wdm.canonical_address(str(other.get("from_address") or "")).lower()
            if other_to != want_to:
                continue
            if wdm.ait_to_units(Decimal(str(other.get("amount_ait") or "0"))) == want_amount:
                return True
        except (InvalidOperation, TypeError, ValueError):
            continue
    return False


async def _scan_release_window(wdm: Any, db: Any, rpc_url: str, row: dict[str, Any], head: int) -> dict[str, Any]:
    """Scan blocks head..head-_REVIEW_SCAN_BLOCKS for the withdrawal's ETH.

    Two things prove the release's fate when the recorded hash is dead
    (nonce consumed by another tx):

    - a *matching transfer*: any sealed tx from ETH_WALLET_ADDRESS to the
      recorded eth_address carrying exactly amount_eth — a replacement or
      re-sent payout still paid the user ('sent').
    - the *nonce taker*: the sealed tx sitting at the recorded
      release_nonce — its existence proves the slot was consumed; with no
      matching transfer in the window the ETH provably never left
      ('unpaid').

    Anything short of both is 'ambiguous' — never guessed.
    """
    out: dict[str, Any] = {"scan_blocks": 0}
    wallet = str(wdm.ETH_WALLET_ADDRESS or "").lower()
    dest = str(row.get("eth_address") or "").lower()
    try:
        want_value = int(Decimal(str(row.get("amount_eth") or "0")) * Decimal(10**18))
    except InvalidOperation:
        want_value = -1
    nonce = row.get("release_nonce")
    want_nonce = int(nonce) if nonce is not None else None
    lo = max(0, head - _REVIEW_SCAN_BLOCKS + 1)

    # #5022: attribution evidence is endpoint-independent — computed once
    # per scan rather than per block.
    exclude = frozenset(h.lower() for h in _eth_payout_exclusion_set(wdm, db, row))
    contested = _eth_payment_shape_contested(wdm, db, row)

    slot_taker: str | None = None
    pending_payments: list[str] = []
    scanned = 0
    for num in range(head, lo - 1, -1):
        block = await _rpc_call(rpc_url, "eth_getBlockByNumber", [hex(num), True])
        scanned += 1
        if block:
            slot_taker = _classify_scan_txs(
                block.get("transactions"),
                wallet=wallet,
                dest=dest,
                want_value=want_value,
                want_nonce=want_nonce,
                slot_taker=slot_taker,
                payments=pending_payments,
                exclude=exclude,
            )
        # A sealed status-1 receipt proves payment — stop scanning.
        for ph in pending_payments:
            r = await _rpc_call(rpc_url, "eth_getTransactionReceipt", [ph])
            if r is not None and wdm._receipt_status(r) == 1:
                if contested and ph.lower() != str(row.get("eth_tx_hash") or "").lower():
                    # #5022: an unattributed transfer while another
                    # unresolved row shares the recipient+amount shape —
                    # either row could own it; never guessed. The row's OWN
                    # recorded intent hash is exempt: it is attributable to
                    # this row by construction, however crowded the shape.
                    out.update(
                        {
                            "verdict": "ambiguous",
                            "detail": (
                                f"matching transfer {ph} sealed successful but unattributed — "
                                "another unresolved row shares recipient+amount; attribution contested"
                            ),
                            "scan_blocks": scanned,
                        }
                    )
                    return out
                out.update(
                    {
                        "verdict": "sent",
                        "detail": f"matching transfer {ph} sealed successful",
                        "scan_blocks": scanned,
                        "payment_tx": ph,
                    }
                )
                return out
        pending_payments.clear()

    out["scan_blocks"] = scanned
    if slot_taker is not None:
        out.update(
            {
                "verdict": "unpaid",
                "detail": (
                    f"recorded nonce consumed by sealed tx {slot_taker}; no matching transfer in the last {scanned} blocks"
                ),
                "nonce_taker": slot_taker,
            }
        )
    else:
        out.update(
            {
                "verdict": "ambiguous",
                "detail": (
                    f"no matching transfer and no nonce-consuming tx found in the last "
                    f"{scanned} blocks (window {_REVIEW_SCAN_BLOCKS})"
                ),
            }
        )
    return out


async def _review_verdict(wdm: Any, db: Any, rpc_url: str, row: dict[str, Any]) -> dict[str, Any]:
    """Prove a 'needs_review' row's release fate on ONE endpoint (#3332).

    verdict: 'sent' | 'unpaid' | 'ambiguous'. 'sent' — the recorded
    release sealed successful, or a matching transfer paid inside the
    scan window. 'unpaid' — the recorded nonce was consumed by a sealed
    tx and no matching transfer exists in the window. Anything else is
    'ambiguous' and the row stays for the operator.
    """
    out: dict[str, Any] = {"rpc": redact_url(rpc_url)}
    eth_tx_hash = str(row.get("eth_tx_hash") or "")
    if not eth_tx_hash:
        out["verdict"] = "ambiguous"
        out["detail"] = "row has no recorded eth_tx_hash"
        return out

    receipt = await _rpc_call(rpc_url, "eth_getTransactionReceipt", [eth_tx_hash])
    head = int(await _rpc_call(rpc_url, "eth_blockNumber", []), 16)
    if receipt is not None:
        status = wdm._receipt_status(receipt)
        block = int(receipt.get("blockNumber") or "0x0", 16)
        depth = head - block + 1 if block else 0
        out.update({"block": block, "receipt_status": status, "depth": depth})
        if status == 1:
            if depth >= wdm.ETH_RELEASE_CONFIRMATIONS:
                out["verdict"] = "sent"
                out["detail"] = "recorded release sealed successful"
                return out
            out["verdict"] = "ambiguous"
            out["detail"] = f"successful receipt below confirmation depth ({depth})"
            return out
        # status 0: the recorded send reverted — it cannot have paid, but
        # a replacement may still have; fall through to the window scan.
    else:
        tx = await _rpc_call(rpc_url, "eth_getTransactionByHash", [eth_tx_hash])
        if tx is not None:
            out["verdict"] = "ambiguous"
            out["detail"] = "recorded hash known to the node but unmined — it may still seal"
            return out

    scan = await _scan_release_window(wdm, db, rpc_url, row, head)
    out.update(scan)
    return out


async def _ait_rpc_get(url: str) -> Any:
    """GET a hub chain-rpc endpoint (seam for tests)."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPError as e:
        raise RuntimeError(f"chain RPC request to {redact_url(url)} failed: {redact_text(str(e))}") from e


async def _ait_leg_confirmed(wdm: Any, ait_tx_hash: str) -> tuple[bool, str]:
    """The AIT BRIDGE_WITHDRAW tx must be sealed on the hub chain."""
    url = f"{wdm.BLOCKCHAIN_RPC_URL}/rpc/transaction/{ait_tx_hash}"
    data = await _ait_rpc_get(url)
    if not isinstance(data, dict):
        return False, f"unexpected chain response: {data!r}"
    status = data.get("status")
    height = data.get("block_height")
    if status == "confirmed" and height is not None:
        return True, f"AIT tx sealed at block {height}"
    return False, f"AIT tx status={status} block_height={height}"


def _print_row(row: dict[str, Any]) -> None:
    for key in (
        "id",
        "ait_tx_hash",
        "from_address",
        "eth_address",
        "amount_ait",
        "fee_ait",
        "net_ait",
        "amount_eth",
        "status",
        "eth_tx_hash",
        "release_nonce",
        "refund_tx_hash",
        "error",
        "created_at",
        "released_at",
        "completed_at",
        "refunded_at",
        "retry_count",
    ):
        click.echo(f"  {key}: {row.get(key)}")


def _print_verdicts(verdicts: list[dict[str, Any]]) -> None:
    for v in verdicts:
        extras = {k: val for k, val in v.items() if k not in ("rpc", "verdict", "detail")}
        click.echo(f"  {v['rpc']}: {v['verdict']}  {extras}")
        if v.get("detail"):
            click.echo(f"    detail: {v['detail']}")


async def _gather_proofs(
    wdm: Any,
    row: dict[str, Any],
    verify_rpc: str | None,
    *,
    require_pair: bool = True,
    verdict_fn: Any = None,
) -> list[dict[str, Any]] | None:
    """Run the release-verdict bundle on ETH_RPC_URL plus a second endpoint.

    Returns the per-endpoint verdicts, or None when the setup itself is
    missing (caller prints). For mutating commands two *independent*
    endpoints are mandatory — a single-RPC verdict is never enough to
    move money. ``status`` passes ``require_pair=False`` and accepts
    whatever endpoints are configured. ``verdict_fn`` swaps the per-endpoint
    prover (default ``_release_verdict``; ``resolve-review`` uses
    ``_review_verdict``).
    """
    fn = verdict_fn or _release_verdict
    urls = [u for u in (wdm.ETH_RPC_URL, verify_rpc) if u]
    if require_pair and len(set(urls)) < 2:
        click.echo("refusing: two independent Ethereum RPC endpoints are required")
        click.echo("  set --verify-rpc or ETH_VERIFY_RPC_URL to a second public endpoint")
        return None
    verdicts = []
    for url in dict.fromkeys(urls):
        try:
            verdicts.append(await fn(wdm, url, row))
        # verdict probe — an unreadable endpoint reports rpc error, never raises
        except Exception as e:  # noqa: BLE001
            detail = f"rpc error: {redact_text(str(e))}"
            if "historical state" in detail or "-32000" in detail:
                # The receiver-balance proof reads state at the failed
                # block — a pruned endpoint can never answer it.
                detail += " — endpoint is not archive-capable (proof needs state at the failed block)"
            verdicts.append({"rpc": redact_url(url), "verdict": "ambiguous", "detail": detail})
    return verdicts


def _proofs_allow_retry(verdicts: list[dict[str, Any]]) -> bool:
    return all(v.get("verdict") in ("reverted", "never_mined") for v in verdicts)


def _proofs_share_nonce(verdicts: list[dict[str, Any]]) -> int | None:
    """#3334: the retry signs at the shared account nonce — provably free
    only when EVERY endpoint agrees on 'latest' AND 'pending' and the two
    counts are equal. 'latest' alone misses a pooled tx holding the slot;
    'pending' alone misses a just-mined one. Disagreement or a pending
    count above latest refuses the send."""
    latest = {v.get("latest_nonce") for v in verdicts}
    pending = {v.get("pending_nonce") for v in verdicts}
    if len(latest) != 1 or len(pending) != 1:
        return None
    shared_latest = latest.pop()
    shared_pending = pending.pop()
    if shared_latest is None or shared_pending is None or int(shared_latest) != int(shared_pending):
        return None
    return int(shared_latest)


def _release_environment_ok(wdm: Any) -> bool:
    """The signing step may only run where the release environment is
    loaded — in practice hub's aitbc-wallet env: BRIDGE_ENABLED, withdraws
    not disabled, and a release key present. Anywhere else --confirm
    refuses (a dry-run still works everywhere for inspection)."""
    if not wdm.BRIDGE_ENABLED:
        click.echo("refusing: BRIDGE_ENABLED is not set in this environment — this is not the releasing host")
        return False
    if not wdm.WITHDRAW_ENABLED:
        click.echo("refusing: BRIDGE_WITHDRAW_ENABLED=false — releases are disabled on this host")
        return False
    key, error = wdm._validate_release_key()
    if not key:
        click.echo(f"refusing: {error} — a live retry can only sign where the release key is configured")
        return False
    return True


async def _cmd_status(wdm: Any, db: Any, ait_tx_hash: str, verify_rpc: str | None) -> int:
    row = db.get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    if not row:
        click.echo(f"no withdrawal row {ait_tx_hash}")
        return 1
    _print_row(row)
    attempts = db.get_release_attempts(ait_tx_hash)
    if attempts:
        click.echo("release attempts:")
        for a in attempts:
            click.echo(
                f"  #{a['id']} {a['resolved_at']} by={a['resolved_by']} "
                f"outcome={a['outcome']} nonce={a['release_nonce']} eth_tx={a['eth_tx_hash']}"
            )
            if a.get("operator_note"):
                click.echo(f"      note: {a['operator_note']}")
    click.echo("live outcome:")
    click.echo(f"  monitor view: {await wdm._verify_release_outcome(ait_tx_hash)}")
    verdicts = await _gather_proofs(wdm, row, verify_rpc, require_pair=False)
    if verdicts:
        _print_verdicts(verdicts)
    return 0


def _retry_eligibility_error(row: dict[str, Any]) -> str | None:
    """Why this row may not be retried, or None when it may."""
    if row.get("refund_tx_hash"):
        return "refund already recorded — a retry would double-compensate"
    if row["status"] not in _RETRY_ELIGIBLE:
        return (
            f"status={row['status']} is not retryable "
            f"(allowed: {sorted(_RETRY_ELIGIBLE)}; monitor-owned or in-flight rows are left alone)"
        )
    return None


async def _release_retry_preflight(wdm: Any, row: dict[str, Any], verify_rpc: str | None) -> tuple[int, int, int] | None:
    """Prove the recorded release failed and price the retry.

    Returns (nonce, gas_limit, gas_price), or None when any proof is
    missing — every refusal prints its reason. Pure reads; no writes.
    """
    verdicts = await _gather_proofs(wdm, row, verify_rpc)
    if verdicts is None:
        return None
    click.echo("release-fate proofs:")
    _print_verdicts(verdicts)
    if not _proofs_allow_retry(verdicts):
        click.echo("refusing: recorded release is not proven failed on all endpoints")
        return None
    nonce = _proofs_share_nonce(verdicts)
    if nonce is None:
        click.echo("refusing: endpoints disagree on the current account nonce")
        return None

    ok, detail = await _ait_leg_confirmed(wdm, str(row["ait_tx_hash"]))
    click.echo(f"AIT leg: {detail}")
    if not ok:
        click.echo("refusing: the AIT withdraw tx is not sealed on the hub chain")
        return None

    to_address = str(row["eth_address"])
    amount_eth = Decimal(str(row["amount_eth"]))
    try:
        gas_limit = await wdm._release_gas_limit(to_address, amount_eth)
        gas_price = await wdm._eth_gas_price()
    # fail closed — unbounded gas refuses the release
    except Exception as e:  # noqa: BLE001
        click.echo(f"refusing: cannot bound release gas safely: {redact_text(str(e))}")
        return None
    click.echo("planned retry:")
    click.echo(f"  to: {to_address}")
    click.echo(f"  amount_eth: {amount_eth}  (recorded value, never re-quoted)")
    click.echo(f"  nonce: {nonce}  (current account nonce; latest==pending on every endpoint proves the slot free)")
    click.echo(f"  gas_limit: {gas_limit}")
    click.echo(f"  gas_price: {gas_price} wei  (~{Decimal(gas_limit * gas_price) / Decimal(10**18)} ETH worst case)")
    return nonce, gas_limit, gas_price


def _canon_hash(value: object) -> str:
    """0x-stripped lowercase hash for recorded-vs-broadcast comparison."""
    s = str(value or "").lower()
    return s[2:] if s.startswith("0x") else s


def _envelope_field_mismatches(tx: dict[str, Any], row: dict[str, Any], nonce: int, wdm: Any) -> list[str]:
    """Field-level diff between the fetched transaction and the signed release."""
    mismatches: list[str] = []

    def _check(label: str, actual: Any, expected: Any) -> None:
        if str(actual).lower() != str(expected).lower():
            mismatches.append(f"{label} {actual} != {expected}")

    try:
        _check("nonce", int(tx.get("nonce") or "0x0", 16), int(nonce))
    except (TypeError, ValueError):
        mismatches.append(f"unparseable nonce {tx.get('nonce')!r}")
    for field, expected in (("to", str(row["eth_address"])), ("from", str(wdm.ETH_WALLET_ADDRESS))):
        try:
            _check(field, wdm.canonical_address(str(tx.get(field) or "")), wdm.canonical_address(expected))
        # probe — an unparseable address is a mismatch
        except Exception:  # noqa: BLE001
            mismatches.append(f"unparseable {field} {tx.get(field)!r}")
    try:
        expected_value = int(Decimal(str(row["amount_eth"])) * Decimal(10**18))
        _check("value", int(tx.get("value") or "0x0", 16), expected_value)
    except (TypeError, ValueError, InvalidOperation):
        mismatches.append(f"unparseable value {tx.get('value')!r}")
    return mismatches


async def _fetch_broadcast_tx(wdm: Any, tx_hash: str) -> tuple[Any, Exception | None]:
    """eth_getTransactionByHash with a few short retries for mempool lag."""
    tx = None
    rpc_error: Exception | None = None
    for _ in range(_ENVELOPE_VERIFY_ATTEMPTS):
        try:
            tx = await _rpc_call(wdm.ETH_RPC_URL, "eth_getTransactionByHash", [tx_hash])
        # probe — report and retry, never raise
        except Exception as e:  # noqa: BLE001
            rpc_error = e
        if tx is not None:
            break
        await asyncio.sleep(_ENVELOPE_VERIFY_DELAY_SECONDS)
    return tx, rpc_error


async def _verify_retry_envelope(wdm: Any, db: Any, row: dict[str, Any], tx_hash: str, nonce: int) -> bool:
    """#1921: the hash recorded for the retry must bind to the exact envelope
    that was signed — otherwise on-chain verification checks a transaction
    that never paid (paid-but-unverified).

    (1) The row's recorded ``eth_tx_hash`` must be the broadcast envelope
        hash — ``update_withdrawal_status`` COALESCEs the pair, so a racing
        writer could otherwise leave the wrong hash recorded.
    (2) When the transaction is visible, its nonce/to/value/from must match
        the release this run signed. Not-yet-propagated is a warning, not a
        failure; a visible mismatch fails closed.
    """
    fresh = db.get_withdrawal_by_ait_tx_hash(str(row["ait_tx_hash"]))
    recorded = (fresh or {}).get("eth_tx_hash")
    if _canon_hash(recorded) != _canon_hash(tx_hash):
        _emit(f"envelope check FAILED: row records eth_tx_hash={recorded} but this run broadcast {tx_hash}")
        return False

    tx, rpc_error = await _fetch_broadcast_tx(wdm, tx_hash)
    if tx is None:
        detail = f" ({redact_text(str(rpc_error))})" if rpc_error else ""
        _emit(
            f"warning: broadcast hash not visible on {redact_url(wdm.ETH_RPC_URL)}{detail} — "
            "envelope binding unverified; the resume pass owns final verification"
        )
        return True

    mismatches = _envelope_field_mismatches(tx, row, nonce, wdm)
    if mismatches:
        _emit(f"envelope check FAILED: recorded hash {tx_hash} resolves to a different transaction: {'; '.join(mismatches)}")
        return False
    _emit(f"envelope check: recorded hash {tx_hash} binds nonce={nonce} to={row['eth_address']} value={row['amount_eth']} ETH")
    return True


class _RetrySend(NamedTuple):
    """A broadcast retry awaiting its receipt verdict."""

    row: dict[str, Any]
    tx_hash: str
    nonce: int
    attempt_id: int


async def _release_retry_locked(wdm: Any, db: Any, args: argparse.Namespace) -> _RetrySend | None:
    """The --confirm critical section, run while holding the ETH-release flock.

    Re-reads the row (it may have moved since the first read), re-checks
    eligibility, re-runs the two-endpoint proof preflight, records the
    attempt, broadcasts and verifies the envelope binding. Returns the
    broadcast details for the outcome wait, or None after reporting the
    refusal/failure.
    """
    ait_tx_hash = args.ait_tx_hash
    row = db.get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    if not row:
        _emit(f"no withdrawal row {ait_tx_hash}")
        return None
    _print_row(row)

    eligible_error = _retry_eligibility_error(row)
    if eligible_error:
        _emit(f"refusing: {eligible_error}")
        return None

    plan = await _release_retry_preflight(wdm, row, args.verify_rpc)
    if plan is None:
        return None
    nonce, gas_limit, gas_price = plan

    operator = args.operator or getpass.getuser()
    attempt_id = db.record_release_attempt(ait_tx_hash, resolved_by=operator, operator_note=args.note.strip())
    _emit(f"attempt #{attempt_id} recorded (retry_count bumped) — signing and broadcasting")
    try:
        tx_hash = await wdm._release_eth_for_withdrawal(
            str(row["id"]),
            ait_tx_hash,
            str(row["eth_address"]),
            Decimal(str(row["amount_eth"])),
            intent_status="releasing_retry",
            nonce=nonce,
            gas_limit=gas_limit,
            gas_price=gas_price,
            expected_statuses={row["status"]},
        )
    # attempt containment — a failed broadcast is recorded, never raised
    except Exception as e:  # noqa: BLE001
        db.update_release_attempt(attempt_id, outcome=f"failed: {redact_text(str(e))}")
        _emit(f"release attempt failed before/at broadcast: {redact_text(str(e))}")
        _emit("row stays eligible for another proven retry or mark-review")
        return None
    db.update_release_attempt(attempt_id, eth_tx_hash=tx_hash, release_nonce=nonce, outcome="broadcast")

    # #1921: the recorded hash must bind to the envelope actually signed —
    # a mismatch means verification would check a tx that never paid.
    if not await _verify_retry_envelope(wdm, db, row, tx_hash, nonce):
        db.update_release_attempt(attempt_id, outcome="envelope mismatch — recorded hash does not bind to the signed release")
        _emit("row stays 'releasing_retry'; the monitor's resume pass owns it")
        return None
    return _RetrySend(row=row, tx_hash=tx_hash, nonce=nonce, attempt_id=attempt_id)


async def _await_retry_outcome(wdm: Any, db: Any, row: dict[str, Any], tx_hash: str, nonce: int, attempt_id: int) -> int:
    """Watch the broadcast retry for a bounded window; resolve the row."""
    ait_tx_hash = str(row["ait_tx_hash"])
    waited = 0
    while True:
        outcome = await wdm._verify_release_outcome(ait_tx_hash)
        if outcome == "sent":
            # The retry left the row 'releasing_retry' — CAS on it (#1918).
            completed = await wdm._update_status_with_retry(
                ait_tx_hash, "completed", eth_tx_hash=tx_hash, expected_statuses={"releasing_retry"}
            )
            db.update_release_attempt(attempt_id, outcome="sent")
            if completed:
                click.echo(f"withdrawal {row['id']} completed — receipt verified at depth")
            else:
                # #3342: the CAS lost — another writer owns the row now;
                # do not claim a completion that was never persisted.
                click.echo(
                    f"receipt verified at depth but the 'completed' write lost CAS — row {row['id']} moved on; check its status"
                )
            return 0
        if outcome == "not_sent":
            parked = db.update_withdrawal_status(
                ait_tx_hash,
                "needs_review_release",
                error="release retry proven unsent — operator decision required",
                expected_statuses={"releasing_retry"},
            )
            db.update_release_attempt(attempt_id, outcome="not_sent")
            if parked:
                click.echo("retry proven unsent — row parked at needs_review_release")
                click.echo("fallback: mark-review for the AIT refund path, or retry again once provable")
            else:
                # #3342: CAS lost — the row moved on under another writer.
                click.echo(
                    "retry proven unsent but the 'needs_review_release' write lost CAS — row moved on; check its status"
                )
            return 1
        if waited >= _RETRY_OUTCOME_WAIT_SECONDS:
            break
        await asyncio.sleep(_RETRY_OUTCOME_POLL_SECONDS)
        waited += _RETRY_OUTCOME_POLL_SECONDS
    click.echo("still unverifiable — row stays 'releasing_retry'; the monitor's resume pass owns it")
    db.update_release_attempt(attempt_id, outcome="broadcast (unconfirmed at wait end)")
    return 0


async def _cmd_release_retry(wdm: Any, db: Any, args: argparse.Namespace) -> int:
    ait_tx_hash = args.ait_tx_hash
    row = db.get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    if not row:
        _emit(f"no withdrawal row {ait_tx_hash}")
        return 1
    _print_row(row)

    if not args.confirm:
        # Dry-run is read-only — no lock needed; the proofs are advisory.
        eligible_error = _retry_eligibility_error(row)
        if eligible_error:
            _emit(f"refusing: {eligible_error}")
            return 1
        plan = await _release_retry_preflight(wdm, row, args.verify_rpc)
        if plan is None:
            return 1
        _emit("dry-run: no write, no send. Re-run with --confirm --note '…' to release.")
        return 0

    if not _release_environment_ok(wdm):
        return 1
    if not args.note or not args.note.strip():
        _emit("refusing: --confirm requires --note (a written justification is mandatory)")
        return 2

    # #1921 (WITHDRAW-RETRY-LOCK-1): eligibility→proofs→record→broadcast runs
    # under the cross-process ETH-release flock (<db>.eth_release.lock) that
    # every monitor release lane also holds — a concurrent --confirm or the
    # wallet monitor cannot interleave a nonce→sign→broadcast on the same
    # ETH_WALLET_ADDRESS nonce. Monitor holds are seconds; a busy lock
    # refuses outright (the bridge-admin convention) — re-run when free.
    lock_fd = db.try_eth_release_lock()
    if lock_fd is None:
        _emit(
            "refusing: another ETH release holds the withdraw-release lock — a monitor lane or a concurrent retry is in flight; re-run when it finishes"
        )
        return 1
    try:
        send = await _release_retry_locked(wdm, db, args)
    finally:
        db.release_eth_release_lock(lock_fd)
    if send is None:
        return 1

    _emit(f"broadcast: {send.tx_hash} — waiting for a status-1 receipt (up to {_RETRY_OUTCOME_WAIT_SECONDS}s)")
    return await _await_retry_outcome(wdm, db, send.row, send.tx_hash, send.nonce, send.attempt_id)


async def _cmd_mark_review(wdm: Any, db: Any, args: argparse.Namespace) -> int:
    ait_tx_hash = args.ait_tx_hash
    row = db.get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    if not row:
        click.echo(f"no withdrawal row {ait_tx_hash}")
        return 1
    _print_row(row)

    if row.get("refund_tx_hash"):
        click.echo("refusing: refund already recorded")
        return 1
    if row["status"] not in _MARK_REVIEW_ELIGIBLE:
        click.echo(f"refusing: status={row['status']} not eligible (allowed: {sorted(_MARK_REVIEW_ELIGIBLE)})")
        return 1
    if not args.note or not args.note.strip():
        click.echo("refusing: --note is required (the reason lands in the row's error field)")
        return 2

    # The flip is still gated on the recorded release being proven unsent —
    # the resume pass re-verifies before refunding, so this is belt on braces.
    verdicts = await _gather_proofs(wdm, row, args.verify_rpc)
    if verdicts is None:
        return 1
    _print_verdicts(verdicts)
    if not _proofs_allow_retry(verdicts):
        click.echo("refusing: recorded release is not proven failed on all endpoints")
        return 1

    if not args.confirm:
        click.echo("dry-run: would set 'needs_review' — the monitor then proves not_sent and refunds")
        return 0
    # CAS on the status this command read and gated on (#1918) — an admin
    # write must not clobber a status the monitor moved since.
    marked = db.update_withdrawal_status(
        ait_tx_hash, "needs_review", error=args.note.strip(), expected_statuses={row["status"]}
    )
    if marked:
        click.echo("row → needs_review; next monitor poll proves the release unsent and refunds the AIT")
    else:
        # #3342: the write lost — the row moved on since the proofs ran.
        click.echo("refusing: 'needs_review' write lost CAS — the row moved on since it was read; re-run to inspect")
        return 1
    return 0


def _refund_shape_match(wdm: Any, tx: Any, sender: str, want_to: str, want_amount: int) -> bool:
    """True when the tx carries the refund shape: refund sender, the
    bridge_withdrawal_failed reason, exact recipient and amount — the
    shared predicate behind both mempool matchers (#5022)."""
    if not isinstance(tx, dict):
        return False
    if str(tx.get("from") or tx.get("sender") or "").lower() != sender:
        return False
    payload = tx.get("payload")
    if not isinstance(payload, dict) or payload.get("reason") != "bridge_withdrawal_failed":
        return False
    if str(tx.get("to") or "").lower() != want_to:
        return False
    amount_raw = tx.get("amount")
    if amount_raw is None:
        return False
    try:
        return int(amount_raw) == want_amount
    except (TypeError, ValueError):
        return False


def _refund_tx_hash(wdm: Any, tx: Any) -> str | None:
    """The tx hash, recomputed over the admitted body minus response-only
    decoration when the mempool entry omits it (#2741)."""
    if not isinstance(tx, dict):
        return None
    found = tx.get("tx_hash") or tx.get("transaction_hash")
    if not found:
        found = wdm._compute_tx_hash({k: v for k, v in tx.items() if k != "state"})
    return str(found) if found else None


def _refund_payload_marker(tx: Any) -> str | None:
    """The payload withdrawal marker of a tx, when present and well-formed."""
    if not isinstance(tx, dict):
        return None
    payload = tx.get("payload")
    if not isinstance(payload, dict):
        return None
    marker = payload.get("withdrawal")
    return str(marker) if marker else None


def _mempool_refund_exact_match(
    wdm: Any,
    txs: list[Any],
    sender: str,
    ait_tx_hash: str,
    want_to: str,
    want_amount: int,
) -> str | None:
    """#5022: a pending refund whose payload carries THIS withdrawal's hash —
    exact attribution by construction, immune to shape collisions.

    New refunds record ``payload.withdrawal``; the marker is written inside
    the same signed envelope the lane broadcasts, so only the bridge wallet
    itself can place it. The recipient+amount shape is verified all the
    same: the marker attributes intent, but only a correctly-shaped
    transfer actually repays the row.
    """
    for tx in txs:
        if _refund_payload_marker(tx) != ait_tx_hash:
            continue
        if not _refund_shape_match(wdm, tx, sender, want_to, want_amount):
            continue
        found = _refund_tx_hash(wdm, tx)
        if found:
            return found
    return None


def _mempool_refund_match(
    wdm: Any,
    txs: list[Any],
    sender: str,
    want_to: str,
    want_amount: int,
    *,
    exclude: frozenset[str] = frozenset(),
) -> str | None:
    """First pending TRANSFER matching the refund shape, or None.

    #5022: legacy-shape matching (pre-marker envelopes) never adopts a hash
    the ledger already attributes to another row."""
    for tx in txs:
        if not _refund_shape_match(wdm, tx, sender, want_to, want_amount):
            continue
        found = _refund_tx_hash(wdm, tx)
        if not found:
            continue
        if found.lower() in exclude:
            # #5022: the ledger records this hash on another row — it is
            # that row's refund, never evidence for this one.
            continue
        return found
    return None


def _mempool_existing_refund(
    wdm: Any,
    db: Any,
    txs: list[Any],
    sender: str,
    ait_tx_hash: str,
    want_to: str,
    want_amount: int,
    row: dict[str, Any],
) -> str | None:
    """The mempool half of the refund-existence proof (#5022).

    Exact attribution first — a refund whose payload carries this
    withdrawal's hash is this row's by construction, even when another
    unresolved row shares the shape. Legacy unmarked matches never adopt
    a hash the ledger attributes to another row; an unattributed match
    while the shape is contested refuses as ambiguous — adopting guesses,
    signing fresh risks a double-refund when it was this row's own.
    """
    exact = _mempool_refund_exact_match(wdm, txs, sender, ait_tx_hash, want_to, want_amount)
    if exact:
        return exact
    exclude = frozenset(h.lower() for h in _refund_hash_exclusion_set(wdm, db, ait_tx_hash))
    found = _mempool_refund_match(wdm, txs, sender, want_to, want_amount, exclude=exclude)
    if not found:
        return None
    if _refund_shape_contested(wdm, db, row):
        raise RuntimeError(
            f"mempool refund {found} matches recipient+amount but is unattributed — "
            "another unresolved row shares the shape; refusing as ambiguous"
        )
    return found


async def _find_existing_refund(wdm: Any, db: Any, ait_tx_hash: str) -> tuple[str, bool] | None:
    """#3330: prove an AIT refund for this row already exists on chain.

    Scans the refund sender's pending mempool for a TRANSFER carrying
    reason 'bridge_withdrawal_failed' to the recorded recipient for the
    recorded amount, then falls back to the row's recorded refund_tx_hash
    via the canonical tx endpoint. Returns ``(hash, sealed)`` — sealed
    only for a confirmed-in-block match, False for a pooled one (#5109) —
    or None when absence is proven. Raises on probe failure — absence
    must be proven, never assumed, before a second refund may be signed."""
    fresh = db.get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    if not fresh:
        return None
    sender = (wdm.GENESIS_WALLET_ADDRESS or "").lower()
    want_to = wdm.canonical_address(str(fresh["from_address"])).lower()
    want_amount = wdm.ait_to_units(Decimal(str(fresh["amount_ait"])))
    async with httpx.AsyncClient(timeout=10.0) as client:
        txs, probe_error = await wdm.pending_mempool_txs(
            client.get,
            base_url=wdm.BLOCKCHAIN_RPC_URL,
            chain_id=wdm.resolve_chain_id(),
            limit=wdm._REFUND_MEMPOOL_LIMIT,
            timeout=None,  # the AsyncClient already carries the 10s timeout
            sender=sender,
        )
    if txs is None:
        # Absence must be proven, never assumed — a probe miss refuses the
        # retry rather than risk a second refund for an already-paid row.
        raise RuntimeError(f"refund-existence mempool probe failed: {probe_error}")
    mempool_hit = _mempool_existing_refund(wdm, db, txs, sender, ait_tx_hash, want_to, want_amount, fresh)
    if mempool_hit:
        return (mempool_hit, False)
    recorded = fresh.get("refund_tx_hash")
    if recorded:
        sealed = await wdm._fetch_withdraw_tx(str(recorded))
        if sealed:
            # #4428: a 200 is not proof the refund paid — the node also
            # answers 200 for a durable rejected row and for a live
            # mempool entry. Only a confirmed+sealed hash may be adopted;
            # rejected is a dead envelope (replace it); anything else —
            # pending, unclassifiable — refuses the retry.
            tx_status = sealed.get("status")
            if sealed.get("state") == "pending" or tx_status == "pending":
                raise RuntimeError(f"recorded refund {recorded} is still pending on chain — refusing to sign a second refund")
            if tx_status == "confirmed" and sealed.get("block_height") is not None:
                return (str(recorded), True)
            if tx_status == "rejected":
                return None
            raise RuntimeError(
                f"recorded refund {recorded} has unclassifiable chain status {tx_status!r} — refusing to sign a second refund"
            )
    return None


async def _cmd_refund_retry(wdm: Any, db: Any, args: argparse.Namespace) -> int:
    """Re-issue the AIT refund for a withdrawal row (#2917, #5268).

    'failed' is the terminal state _refund_withdrawal writes when the refund
    submission itself fails — the AIT burn is never returned and no other
    path revisits the row. #5268: the same replacement must also reach rows
    in the other resumable states — the row keeps its pre-refund status
    while the refund waits (#5109), so a refund the chain refused strands
    'pending'/'insufficient_reserve'/'rejected' rows exactly as it strands
    'failed' ones, and the monitor's finish pass deliberately leaves every
    rejected-dead envelope to this command. The retry runs the monitor's
    own refund lane, so the pending-aware nonce and the CAS guards apply
    unchanged — the probe inside the lock adjudicates the recorded envelope
    (sealed adopts, pooled refuses, rejected/absent replaces) exactly as it
    does for 'failed' rows.

    One boundary per state: a first refund is never signed here for the
    non-'failed' states. Their refund-owed proofs differ per lane (the
    rejected drive's canonical-burn finality gate, the release paths' own
    failure proofs) and belong to the automatic drives — this command
    replaces envelopes for rows whose refund was already started (the
    intent on the row is the proof the decision was taken), and drives
    'failed' rows, for which the status transition itself is the
    terminal-release proof.
    """
    ait_tx_hash = args.ait_tx_hash
    row = db.get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    if not row:
        _emit(f"no withdrawal row {ait_tx_hash}")
        return 1
    _print_row(row)

    if row["status"] == "refunded":
        _emit("refusing: already refunded — a retry would double-pay")
        return 1
    if row["status"] not in _REFUND_RESUMABLE_STATUSES:
        _emit(f"refusing: status={row['status']} — refund-retry only drives rows in {', '.join(_REFUND_RESUMABLE_STATUSES)}")
        return 1
    if row["status"] != "failed" and not row.get("refund_tx_hash"):
        _emit(
            f"refusing: status={row['status']} carries no refund intent — the first refund belongs to the "
            "automatic proof-gated drives; refund-retry replaces envelopes for rows whose refund already started"
        )
        return 1

    amount_ait = Decimal(str(row["amount_ait"]))
    recipient = row["from_address"]
    if not args.confirm:
        _emit(
            f"dry-run: would refund {amount_ait} AIT to {recipient} via the pending-aware refund nonce. "
            "Re-run with --confirm --note '…'."
        )
        return 0
    if not args.note or not args.note.strip():
        _emit("refusing: --confirm requires --note (a written justification is mandatory)")
        return 2
    if not wdm.GENESIS_WALLET_ADDRESS or not wdm.GENESIS_WALLET_PRIVATE_KEY:
        _emit("refusing: GENESIS_WALLET_ADDRESS/PRIVATE_KEY not configured — the refund sender is unavailable here")
        return 1

    reason = f"operator refund-retry ({args.operator or getpass.getuser()}): {args.note.strip()}"
    # #3330: the probe runs inside _refund_withdrawal's release flock —
    # serialized against any monitor refund in flight. A matching
    # TRANSFER already on chain (mempool, or the recorded hash sealed)
    # adopts as 'refunded' instead of paying a second time; a recorded
    # hash that proves absent is a dead envelope and is replaced.
    # #5268: the CAS predicate is the status this pass actually read —
    # the same shape the resume pass uses for its four resumable states.
    await wdm._refund_withdrawal(
        ait_tx_hash,
        recipient,
        amount_ait,
        reason,
        expected_statuses={row["status"]},
        chain_probe=lambda: _find_existing_refund(wdm, db, ait_tx_hash),
    )
    after = db.get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    _emit(f"row status now: {after['status'] if after else 'missing'}")
    if after and after["status"] == "refunded":
        return 0
    # #5109: a freshly broadcast refund is in flight, not 'refunded' — the
    # row carrying refund intent IS the success shape now: the monitor's
    # resume list owns the envelope until the seal earns the status.
    if after and after.get("refund_tx_hash"):
        _emit(
            f"refund {after['refund_tx_hash']} in flight — the monitor finishes it; 'refunded' is written when the envelope seals"
        )
        return 0
    return 1


async def _cmd_resolve_review(wdm: Any, db: Any, args: argparse.Namespace) -> int:
    """#3332: prove-and-resolve a 'needs_review' withdrawal — the exit the
    row never had. 'sent' on every endpoint completes the row; 'unpaid'
    on every endpoint fails it and refunds the AIT; anything else
    refuses and the row stays parked."""
    ait_tx_hash = args.ait_tx_hash
    row = db.get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    if not row:
        _emit(f"no withdrawal row {ait_tx_hash}")
        return 1
    _print_row(row)

    if row.get("refund_tx_hash"):
        _emit("refusing: refund already recorded")
        return 1
    if row["status"] != "needs_review":
        _emit(f"refusing: status={row['status']} — resolve-review only drives 'needs_review' rows")
        return 1
    if not args.note or not args.note.strip():
        _emit("refusing: --note is required (the reason lands in the row's error field)")
        return 2

    verdicts = await _gather_proofs(wdm, row, args.verify_rpc, verdict_fn=lambda w, url, r: _review_verdict(w, db, url, r))
    if verdicts is None:
        return 1
    _print_verdicts(verdicts)
    all_sent = all(v.get("verdict") == "sent" for v in verdicts)
    all_unpaid = all(v.get("verdict") == "unpaid" for v in verdicts)
    if not (all_sent or all_unpaid):
        _emit("refusing: endpoints do not agree — need 'sent' or 'unpaid' on every endpoint")
        return 1

    # #5022: the adopted scan payment lands on the row. Endpoints must not
    # disagree about WHICH transfer paid — two distinct adopted hashes is
    # not proof, it's a contested attribution.
    adopted = {v.get("payment_tx") for v in verdicts if v.get("payment_tx")}
    if all_sent and len(adopted) > 1:
        _emit("refusing: endpoints adopted different payment transfers — attribution contested")
        return 1
    payment_tx = adopted.pop() if adopted else None

    if not args.confirm:
        if all_sent:
            _emit("dry-run: would mark 'completed' — a matching ETH transfer is proven on every endpoint")
        else:
            _emit("dry-run: would mark 'failed' and refund the AIT — the ETH provably never left")
        _emit("Re-run with --confirm to apply.")
        return 0
    return await _apply_review_resolution(wdm, db, args, row, all_sent, payment_tx)


async def _apply_review_resolution(
    wdm: Any,
    db: Any,
    args: argparse.Namespace,
    row: dict[str, Any],
    all_sent: bool,
    payment_tx: str | None = None,
) -> int:
    """The --confirm half of resolve-review: 'completed' on proven payment,
    'failed' + AIT refund on proven non-payment. CAS on 'needs_review'
    throughout — a row that moved on is never clobbered. An adopted
    scan-window payment is stored on the row (#5022) — the attribution
    the verdict relied on stays auditable, and the recorded hash joins
    the exclusion set protecting every other row."""
    ait_tx_hash = args.ait_tx_hash
    if all_sent:
        ok = db.update_withdrawal_status(
            ait_tx_hash,
            "completed",
            error=args.note.strip(),
            expected_statuses={"needs_review"},
            eth_tx_hash=payment_tx or None,
        )
        if not ok:
            _emit("refusing: 'completed' write lost CAS — the row moved on; re-check status")
            return 1
        _emit("row → completed — the ETH payment is proven on every endpoint")
        return 0

    if not wdm.GENESIS_WALLET_ADDRESS or not wdm.GENESIS_WALLET_PRIVATE_KEY:
        _emit("refusing: GENESIS_WALLET_ADDRESS/PRIVATE_KEY not configured — the refund sender is unavailable here")
        return 1
    failed = db.update_withdrawal_status(ait_tx_hash, "failed", error=args.note.strip(), expected_statuses={"needs_review"})
    if not failed:
        _emit("refusing: 'failed' write lost CAS — the row moved on; re-check status")
        return 1
    reason = f"operator resolve-review ({args.operator or getpass.getuser()}): {args.note.strip()}"
    await wdm._refund_withdrawal(
        ait_tx_hash,
        row["from_address"],
        Decimal(str(row["amount_ait"])),
        reason,
        expected_statuses={"failed"},
    )
    after = db.get_withdrawal_by_ait_tx_hash(ait_tx_hash)
    _emit(f"row status now: {after['status'] if after else 'missing'}")
    if after and after["status"] == "refunded":
        return 0
    # #5268: same #5109 shape refund-retry already reports — a freshly
    # broadcast refund is in flight, not 'refunded': the row carrying the
    # refund intent IS the success shape, the monitor's resume list owns
    # the envelope until the seal earns the status. Exiting 1 here read as
    # a failure and invited exactly the double-driving the row forbids.
    if after and after.get("refund_tx_hash"):
        _emit(
            f"refund {after['refund_tx_hash']} in flight — the monitor finishes it; 'refunded' is written when the envelope seals"
        )
        return 0
    return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="withdraw_admin",
        description="Operator commands for AIT->ETH withdrawal rows (see module docstring).",
    )
    parser.add_argument(
        "--env-file",
        action="append",
        default=None,
        help="EnvironmentFile to load (repeatable; default: the aitbc-wallet unit's set)",
    )
    parser.add_argument("--db", default=None, help="bridge sqlite path (default: the service's DB_PATH)")
    parser.add_argument(
        "--verify-rpc",
        default=None,
        help="second independent Ethereum RPC endpoint (or ETH_VERIFY_RPC_URL) — required for mutating commands",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="show ledger row, attempts, live outcome")
    p_status.add_argument("ait_tx_hash")

    p_retry = sub.add_parser("release-retry", help="re-release a proven-failed release (dry-run default)")
    p_retry.add_argument("ait_tx_hash")
    p_retry.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_retry.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_retry.add_argument("--confirm", action="store_true", help="actually sign and broadcast")

    p_review = sub.add_parser("mark-review", help="move a row to needs_review (auto-refund lane)")
    p_review.add_argument("ait_tx_hash")
    p_review.add_argument("--note", default=None, help="reason recorded on the row")
    p_review.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_review.add_argument("--confirm", action="store_true", help="perform the status write")

    p_refund = sub.add_parser("refund-retry", help="re-issue the AIT refund for a resumable-state row (dry-run default)")
    p_refund.add_argument("ait_tx_hash")
    p_refund.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_refund.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_refund.add_argument("--confirm", action="store_true", help="actually sign and broadcast the refund")

    p_resolve = sub.add_parser(
        "resolve-review",
        help="prove-and-resolve a 'needs_review' row: completed if a matching ETH transfer exists, refund otherwise (dry-run default)",
    )
    p_resolve.add_argument("ait_tx_hash")
    p_resolve.add_argument("--note", default=None, help="reason recorded on the row — mandatory")
    p_resolve.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_resolve.add_argument("--confirm", action="store_true", help="apply the resolution")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    _load_env_files(args.env_file or _DEFAULT_ENV_FILES)
    if _host_gates():
        return 2

    from . import bridge_db as db
    from . import bridge_withdraw_monitor as wdm

    _sync_wdm_env(wdm)
    # #3337: bridge_db computed DB_PATH at import — before --env-file was
    # read — so re-resolve it from the loaded env set, then refuse a
    # missing ledger rather than let init_db create an empty one (and its
    # .eth_release.lock) at the shell-env default, like sell_admin does.
    db.DB_PATH = db.default_db_path()
    db_target = args.db or db.DB_PATH
    if not os.path.exists(db_target):
        click.echo(f"refusing: no bridge ledger at {db_target} — the command runs where the ledger exists")
        return 2
    if args.db:
        db.DB_PATH = args.db
    db.init_db()
    args.verify_rpc = args.verify_rpc or os.getenv("ETH_VERIFY_RPC_URL")

    if args.command == "status":
        return asyncio.run(_cmd_status(wdm, db, args.ait_tx_hash, args.verify_rpc))
    if args.command == "release-retry":
        return asyncio.run(_cmd_release_retry(wdm, db, args))
    if args.command == "mark-review":
        return asyncio.run(_cmd_mark_review(wdm, db, args))
    if args.command == "refund-retry":
        return asyncio.run(_cmd_refund_retry(wdm, db, args))
    if args.command == "resolve-review":
        return asyncio.run(_cmd_resolve_review(wdm, db, args))
    return 2


if __name__ == "__main__":
    sys.exit(main())
