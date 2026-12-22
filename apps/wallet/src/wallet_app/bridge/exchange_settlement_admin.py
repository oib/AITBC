#!/usr/bin/env python3
"""Operator commands for exchange trade settlements parked in needs_review_sweep.

Run on hub inside the wallet environment — the same env files the
aitbc-wallet unit loads::

    cd /opt/aitbc
    PYTHONPATH=/opt/aitbc/apps/wallet/src:/opt/aitbc/packages/py/aitbc-sdk/src:/opt/aitbc/packages/py/aitbc-crypto/src \
        venv/bin/python -m wallet_app.bridge.exchange_settlement_admin <command> [args]

Commands:
    status                                exchange settlement lane enablement +
                                          non-secret config (env-only)
    list [--status S]...                  settlement rows (default: every open status)
    inspect <ref>                         full row + parsed sweep intent (never the
                                          signed blob) + escrow account view
    confirm-swept <ref> --tx H            resolve a 'needs_review_sweep' row whose
                                          outflow DID seal: H is re-verified on-chain
                                          with the driver's own match rule (nonce +
                                          recipient + amount + payload.exs_ref) and
                                          canonical seal gate, then the row re-enters
                                          its sweep lane ('settling'/'refunding') so
                                          the monitor's normal resolve path advances it
    requeue <ref>                         return a 'needs_review_sweep' row to the lane
                                          its persisted intent was in — the monitor
                                          re-runs its normal sweep path next poll
                                          (same nonce+blob re-broadcast, fresh budget)
    redrive <ref> [--lane settle|refund]  prove the parked sweep intent DEAD, clear
                                          escrow_out_*, and return the row to its
                                          lane so the monitor SIGNS A FRESH intent
                                          next poll — the exit for unlandable blobs,
                                          consumed nonces, and blob-less parks
                                          (reorg/anchor refusals) that requeue
                                          cannot help
    write-off <ref> --reason …            terminal abandon; pre-release trade rows only
                                          ('locked'/'queued_reserve' -> 'failed') AND only
                                          once the inbound lock is proven gone — a sealed
                                          lock's escrowed AIT is owed a refund, not an
                                          abandon; order_refund rows are refused outright
    prepay-redrive <tx_hash>              delete the terminal credit:<tx> monitor
                                          mark so the settlement monitor re-posts
                                          prepaid_credit next poll (#3369)
    prepay-refund <tx_hash>               resolve an uncreditable exchange-prepay
                                          deposit: CAS the eth_deposits row to
                                          'rejected' (operator-terminal), verified
                                          absent from exchange.db prepaid_deposits
                                          first — the ETH return itself stays a
                                          deliberate manual send from the float

Row selector: the settlement id (``exs_…``) or the inbound ``lock_tx_hash``.
Prepay verbs take the ETH deposit's tx hash.

Safety rules (mirror sell_admin, ETH-13):
- Root on the hub host only: refuses when euid != 0 and when
  BLOCKCHAIN_MODE != 'hub' in the loaded env set. Refuses when the ledger
  DB does not exist rather than let init_db create an empty one elsewhere.
- 'needs_review_sweep' is the only operator-gated status: confirm-swept and
  requeue refuse any other row; plain 'needs_review' stays machine-owned —
  the monitor still auto-resumes it.
- Every status change goes through bridge_db.update_exchange_settlement —
  the same write path the monitor uses, with expected_statuses CAS. Nothing
  here writes raw SQL.
- Nothing here signs or broadcasts: 'confirm-swept' verifies, 'requeue'
  returns the row to the monitor; the monitor signs.
- Serialization holds: requeue/confirm-swept/redrive refuse while ANY
  escrow sweep is in flight — the two-table union (exchange settlements
  AND sell locks, one shared escrow nonce space) checked inside the same
  BEGIN IMMEDIATE transaction as the status write (#3371).
- write-off is a proven-gone pre-release abandon only: it refuses every
  status past the release decision — released/settling/refunding/queued_*/
  needs_review* rows already spent ETH or still owe an AIT leg. Abandoning
  those strands money with no sweep owner; resolve the open leg instead.
  It also refuses kind=order_refund rows (the refund IS the owed leg) and
  any row whose inbound lock is not canonically proven gone — 'failed' on
  the exchange mirror releases the buyer's committed ETH, so the abandon
  is only honest when no AIT ever arrived to refund.
- 'redrive' is the dead-intent exit: it refuses while the recorded intent
  may still seal (nonce free + blob present → use 'requeue' for the
  same-nonce re-broadcast), while a matching sealed outflow exists
  (→ 'confirm-swept'), and when the lane cannot be determined without
  --lane. Only a consumed nonce, a missing blob on a free nonce, or no
  recorded intent at all lets it clear escrow_out_* and sign fresh.
- Every mutating verb is a dry-run by default; --confirm requires a
  non-empty --note. Resolutions stamp resolved_by/resolved_at/operator_note
  and carry 'operator:<verb>' in the row's error field.
- Output never prints the stored signed blob, key material, or an RPC URL
  with path/query — endpoint text is redacted to scheme://host.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sqlite3
import sys
from wallet_app.utc_time import utc_now_iso
from typing import Any

from .url_redact import redact_text
from .withdraw_admin import _DEFAULT_ENV_FILES, _load_env_files, _sync_wdm_env
import click

# The only status an operator action may move. Plain 'needs_review' (the
# ETH-release path) stays machine-owned.
_OPERATOR_GATED_STATUS = "needs_review_sweep"

# write-off is allowed only before the release decision — same boundary as
# the sell lane's _WRITE_OFF_STATUSES: nothing has left and no AIT leg is
# owed yet. Every later status either already spent ETH or still owes a
# settle/refund leg; terminally abandoning it strands the money outside
# every worklist.
_WRITE_OFF_STATUSES = ("locked", "queued_reserve")


# Lane vocabulary for the persisted sweep intent. payload.reason records
# the row's status when the blob was signed; the recipient fallback covers
# blobs written before the reason field was meaningful. The sets are the
# driver's own write vocabulary (#3372) — 'released'/'refund_pending'/
# 'locked' were listed here but never written, and 'settle_fee' (leg 2 →
# treasury) was missing, so leg-2 rows refused requeue with a misleading
# 'blob missing/unreadable' whenever config was unusable.
def _sweep_reasons() -> tuple[frozenset[str], frozenset[str]]:
    from . import exchange_settlement_driver as drv

    return drv._SWEEP_REASON_SETTLE, drv._SWEEP_REASON_REFUND


_LANE_TARGET = {"settle": "settling", "refund": "refunding"}

# #5013: redrive must NOT reuse _LANE_TARGET. confirm-swept/requeue write
# the in-flight statuses deliberately (the blob is alive or already
# sealed — the monitor only re-drives/re-broadcasts it), but redrive is
# precisely the case where the recorded intent is DEAD and cleared: a row
# written to settling/refunding with no blob matches the monitor's own
# _inflight_sweep() probe by nonce-blob identity forever, and the shared
# payout serialization then defers every sweep in BOTH lanes behind a row
# that can never clear. Redrive instead returns the row to the pre-sweep
# statuses — released/refund_pending — where the machine's own gates
# (release verification, refund ETH outcome) re-run before any value
# moves, and no in-flight vocabulary is ever occupied.
_REDRIVE_TARGET = {"settle": "released", "refund": "refund_pending"}


async def _refund_target_release_refusal(drv: Any, row: dict[str, Any]) -> str | None:
    """#5014: a refund target is only honest when the recorded ETH release
    is proven never sent. 'sent' means the buyer/shop already holds the
    ETH — refunding the AIT on top double-pays; 'unknown' means the
    verdict cannot be proven either way, which is not evidence the value
    never moved. Rows without a recorded release intent never paid ETH,
    so they pass trivially. Returns the refusal text, or None."""
    if not (row.get("eth_tx_hash") or row.get("release_nonce") is not None):
        return None
    outcome, reason = await drv._verify_settlement_release_outcome(row)
    if outcome == "not_sent":
        return None
    return (
        f"the recorded ETH release outcome is {outcome!r} ({reason}) — not proven never sent; "
        "a refund on top of a paid (or possibly-paid) release double-pays. "
        "Use the settle lane when the release sealed, or resolve the release verdict first"
    )


async def _redrive_refund_lane_refusal(drv: Any, row: dict[str, Any], lane: str) -> str | None:
    """The #5014 release gate scoped to redrive's refund lane — settle-lane
    redrives are the correct resolution when the ETH was paid and pass
    unconditionally."""
    if lane != "refund":
        return None
    return await _refund_target_release_refusal(drv, row)


def _intent_metadata(row: dict[str, Any]) -> dict[str, Any] | None:
    """Log-safe view of the persisted sweep intent — parsed fields only,
    never the signed blob or its signature."""
    raw = row.get("escrow_out_tx")
    if not raw:
        return None
    try:
        tx = json.loads(str(raw))
    except (RecursionError, ValueError):
        return {"unparseable": True}
    if not isinstance(tx, dict):
        return {"unparseable": True}
    return {
        "to": tx.get("to"),
        "amount": tx.get("amount"),
        "fee": tx.get("fee"),
        "nonce": tx.get("nonce"),
        "payload": tx.get("payload"),
        "signature": "<present>" if tx.get("signature") else None,
    }


def _sweep_lane(row: dict[str, Any], cfg: Any | None = None) -> str | None:
    """Which lane the row's persisted sweep intent was in — 'settle' or
    'refund', or None when the intent blob is missing/unreadable.

    By the time an operator touches it the status is 'needs_review_sweep'
    either way, so the lane cannot be read from status. The stored blob's
    payload.reason is authoritative; the intent recipient is the fallback —
    settle legs pay buyer (leg1) or treasury (leg2), refunds pay the seller.
    """
    meta = _intent_metadata(row)
    if not meta or meta.get("unparseable"):
        return None
    payload = meta.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {}
    reason = str(payload.get("reason") or "")
    settle_reasons, refund_reasons = _sweep_reasons()
    if reason in settle_reasons:
        return "settle"
    if reason in refund_reasons:
        return "refund"
    to = str(meta.get("to") or "").lower()
    buyer = str(row.get("buyer_address") or "").lower()
    seller = str(row.get("seller_address") or "").lower()
    if buyer and to == buyer:
        return "settle"
    if seller and to == seller:
        return "refund"
    if cfg is not None:
        treasury = str(getattr(cfg.escrow, "treasury_address", "") or "").lower()
        if treasury and to == treasury:
            return "settle"
    return None


def _expected_for_lane(cfg: Any, row: dict[str, Any], lane: str) -> tuple[str, int, str]:
    """(recipient, amount_units, exs_ref) the row's in-flight escrow outflow
    must match for the given lane — the driver's own leg math, evaluated
    against a synthetic status so needs_review_sweep rows probe both legs."""
    from . import exchange_settlement_driver as drv

    probe = dict(row)
    if lane == "settle":
        probe["status"] = "queued_fee_settle" if row.get("settle_ait_tx_hash") else "settling"
    else:
        probe["status"] = "refunding"
    # _expected_sweep only branches on status membership; hand it the probe.
    to_address, amount_units, exs_ref = drv._expected_sweep(cfg, probe)
    return str(to_address), int(amount_units), str(exs_ref)


def _print_row(row: dict[str, Any]) -> None:
    for key, val in row.items():
        if key == "escrow_out_tx":
            continue
        click.echo(f"  {key}: {val}")
    blob = row.get("escrow_out_tx")
    click.echo(f"  escrow_out_tx: {'<signed blob withheld>' if blob else None}")
    meta = _intent_metadata(row)
    if meta:
        click.echo("  sweep intent (parsed):")
        for key, val in meta.items():
            click.echo(f"    {key}: {val}")


def _host_gates() -> int:
    """Root on the hub host only — same rule as sell_admin: the command
    exists to operate on hub's live ledger."""
    if os.geteuid() != 0:
        click.echo("refusing: exchange_settlement_admin must run as root on the hub host")
        return 2
    if os.environ.get("BLOCKCHAIN_MODE") != "hub":
        click.echo("refusing: exchange_settlement_admin runs on the hub only (BLOCKCHAIN_MODE=hub in the loaded env set)")
        return 2
    return 0


def _audit_fields(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "resolved_by": args.operator or getpass.getuser(),
        "resolved_at": utc_now_iso(),
        "operator_note": args.note.strip(),
    }


def _require_note(args: argparse.Namespace) -> str | None:
    note = (args.note or "").strip()
    if not note:
        click.echo("refusing: --confirm requires --note (a written justification is mandatory)")
        return None
    return note


def _resolve_row(db: Any, ref: str) -> dict[str, Any] | None:
    """The row gate shared by the mutating verbs: exists (unambiguously),
    and for confirm-swept/requeue sits in the one operator-gated status.
    Prints the refusal and returns None."""
    rows: list[dict[str, Any]] = db.find_exchange_settlements(ref)
    if not rows:
        click.echo(f"no exchange settlement matching {ref}")
        return None
    if len(rows) > 1:
        click.echo(f"refusing: {ref} matches {len(rows)} settlements — pass the row id")
        for r in rows:
            click.echo(f"  {r['id']} kind={r['kind']} ref_id={r['ref_id']} status={r['status']}")
        return None
    row = rows[0]
    _print_row(row)
    return row


def _review_row_or_refuse(db: Any, ref: str) -> dict[str, Any] | None:
    row = _resolve_row(db, ref)
    if row is None:
        return None
    if row["status"] != _OPERATOR_GATED_STATUS:
        click.echo(f"refusing: status={row['status']} is not operator-gated (only {_OPERATOR_GATED_STATUS} resolves here)")
        return None
    return row


def _inflight_refusal(db: Any) -> bool:
    """The in-flight sweep blocking a manual action — the same two-table
    union the monitor serializes on (#3371): an exchange settling/
    refunding row OR a sell lock settling/refunding, since both draw
    nonces from the one escrow account."""
    other = db.exchange_escrow_inflight_blocker()
    if other:
        click.echo(
            f"refusing: sweep already in flight ({other['lane']}:{other['id']} status={other['status']}) "
            "— sweep serialization holds across manual actions"
        )
        return True
    return False


def _guarded_resolve(
    db: Any,
    row: dict[str, Any],
    target: str,
    args: argparse.Namespace,
    verb: str,
    note: str,
    *,
    sweep_rebroadcasts: int | None = None,
    clear_escrow_intent: bool = False,
) -> int:
    """The confirm write, atomic with the inflight union check (#3371) —
    BEGIN IMMEDIATE on bridge.db serializes against the monitor's status
    writes, so a sweep cannot start between the check and the CAS."""
    outcome, blocker = db.resolve_exchange_settlement_guarded(
        str(row["id"]),
        target,
        expected_statuses={row["status"]},
        sweep_rebroadcasts=sweep_rebroadcasts,
        clear_escrow_intent=clear_escrow_intent,
        error=f"operator:{verb} {note}",
        **_audit_fields(args),
    )
    if outcome == "inflight":
        click.echo(
            f"refusing: sweep already in flight ({blocker['lane']}:{blocker['id']} status={blocker['status']}) "
            "— sweep serialization holds across manual actions"
        )
        return 1
    if outcome == "cas_lost":
        click.echo("refusing: ledger write touched no row")
        return 1
    return 0


def _load_exchange_config(mon: Any) -> Any | None:
    """The exchange config for chain-touching verbs; refusal printed."""
    try:
        return mon._exchange_config()
    except ValueError as e:
        click.echo(f"refusing: exchange settlement config unusable: {e}")
        return None


async def _cmd_list(db: Any, args: argparse.Namespace) -> int:
    statuses = tuple(args.status) if args.status else tuple(db._EXCHANGE_SETTLEMENT_OPEN_STATUSES)
    rows: list[dict[str, Any]] = []
    truncated = False
    for st in statuses:
        # One extra row is the truncation probe: 501 fetched means the
        # status had more than the 500 shown — say so instead of silently
        # truncating (#3380).
        fetched = db.list_exchange_settlements(status=st, limit=501)
        if len(fetched) > 500:
            truncated = True
            fetched = fetched[:500]
        rows.extend(fetched)
    if not rows:
        click.echo("no exchange settlements match")
        return 0
    for r in rows:
        click.echo(
            f"{r['id']}  {r['kind']}:{r['ref_id']}  {r['status']}  "
            f"{r['amount_ait']} AIT  buyer={r['buyer_address']}  lock={r.get('lock_tx_hash')}"
        )
        if r.get("error"):
            click.echo(f"    error: {r['error']}")
    click.echo(
        f"{len(rows)} row(s)" + (" — TRUNCATED: a status hit the 500-row cap; narrow with --status" if truncated else "")
    )
    return 0


async def _cmd_inspect(db: Any, mon: Any, ref: str) -> int:
    rows = db.find_exchange_settlements(ref)
    if not rows:
        click.echo(f"no exchange settlement matching {ref}")
        return 1
    if len(rows) > 1:
        click.echo(f"refusing: {ref} matches {len(rows)} settlements — pass the row id")
        return 1
    row = rows[0]
    _print_row(row)
    cfg = _load_exchange_config(mon)
    if cfg is None:
        return 0
    lane = _sweep_lane(row, cfg)
    if lane:
        click.echo(f"  sweep lane: {lane}")
    try:
        nonce, balance = await mon.sellmon._account_view(cfg.escrow.escrow_address)
        click.echo(f"escrow chain view: address={cfg.escrow.escrow_address} nonce={nonce} balance={balance} AIT")
    # admin display probe — unavailable prints, never raises
    except Exception as e:  # noqa: BLE001
        click.echo(f"escrow chain view unavailable: {redact_text(str(e))}")
    return 0


async def _verify_sealed_outflow(
    mon: Any, drv: Any, sellmon: Any, row: dict[str, Any], args: argparse.Namespace
) -> tuple[str, dict[str, Any], str] | None:
    """Re-verify the row's sealed outflow against the driver's own match
    rule + canonical seal gate, then check --tx equals the found hash.
    Prints the refusal and returns None on any failure."""
    nonce = row.get("escrow_out_nonce")
    if nonce is None:
        click.echo("refusing: no recorded sweep nonce — the match rule cannot run; use requeue or escalate")
        return None
    cfg = _load_exchange_config(mon)
    if cfg is None:
        return None

    lane = _sweep_lane(row, cfg)
    probes = [lane] if lane else ["settle", "refund"]
    matched: tuple[str, dict[str, Any]] | None = None
    for probe in probes:
        to_address, amount_units, exs_ref = _expected_for_lane(cfg, row, probe)
        outflow = await drv._find_escrow_outflow(cfg, int(nonce), to_address, amount_units, exs_ref)
        if outflow is not None:
            matched = (probe, outflow)
            break
    if matched is None:
        click.echo(
            f"refusing: no sealed escrow outflow at nonce {nonce} matches this row's intent "
            "(recipient + amount + payload.exs_ref all required)"
        )
        return None
    lane, outflow = matched
    gate = await sellmon._outflow_terminal_gate(cfg.seal_depth, outflow)
    if gate == "wait":
        click.echo("refusing: outflow match is depth-0 — not canonically sealed yet; retry after confirmations")
        return None
    if gate != "sealed":
        click.echo(f"refusing: outflow gate returned {gate!r} — not provably sealed")
        return None
    sealed_hash = str(outflow.get("tx_hash") or outflow.get("hash") or "")

    if sealed_hash.lower() != str(args.tx).lower():
        click.echo(
            f"refusing: supplied hash {args.tx} does not equal the sealed outflow {sealed_hash} found by the match rule"
        )
        return None
    return lane, outflow, sealed_hash


async def _cmd_confirm_swept(db: Any, mon: Any, drv: Any, sellmon: Any, args: argparse.Namespace) -> int:
    ref = args.ref
    row = _review_row_or_refuse(db, ref)
    if row is None:
        return 1
    verified = await _verify_sealed_outflow(mon, drv, sellmon, row, args)
    if verified is None:
        return 1
    lane, _outflow, sealed_hash = verified
    nonce = row["escrow_out_nonce"]
    target = _LANE_TARGET[lane]
    click.echo(f"verification: sealed {lane} outflow {sealed_hash} at escrow nonce {nonce} — matches intent")
    click.echo(f"planned write: status={target} — the monitor's next poll runs _resolve_sweep and advances the legs")
    if _inflight_refusal(db):
        return 1
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to resolve.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    rc = _guarded_resolve(db, row, target, args, "confirm-swept", note)
    if rc != 0:
        return rc
    click.echo(f"row → {target}; the monitor advances the sealed leg on its next poll")
    return 0


async def _cmd_requeue(db: Any, mon: Any, drv: Any, args: argparse.Namespace) -> int:
    ref = args.ref
    row = _review_row_or_refuse(db, ref)
    if row is None:
        return 1

    cfg = _load_exchange_config(mon)
    lane = _sweep_lane(row, cfg)
    if lane is None:
        click.echo(
            "refusing: sweep intent blob missing/unreadable — cannot tell which lane the row was in "
            "(settle→settling, refund→refunding). Escalate manually."
        )
        return 1
    if _inflight_refusal(db):
        return 1

    target = _LANE_TARGET[lane]
    click.echo(f"planned write: status={target} ({lane} lane) — the monitor's next poll re-runs the sweep path")
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to requeue.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    # Fresh bounded re-broadcast budget for the stored blob — an exhausted
    # counter would bounce the row straight back to needs_review_sweep,
    # making requeue useless for the unlandable-blob case it exists for
    # (sell_admin parity, #3365). Re-broadcasts of the identical blob cannot
    # double-pay (same nonce). The reset rides inside the same atomic
    # inflight-guarded write as the status transition (#3371).
    rc = _guarded_resolve(db, row, target, args, "requeue", note, sweep_rebroadcasts=0)
    if rc != 0:
        return rc
    click.echo(f"row → {target}; the monitor re-drives the sweep path at its next poll")
    return 0


async def _redrive_lane(cfg: Any, row: dict[str, Any], override: str | None) -> str | None:
    """Which sweep lane a parked row's NEXT (fresh) intent belongs to.

    Blob-carrying rows resolve through the same reason/recipient rules as
    requeue. Blob-less parks (pre-intent reorg/anchor refusals, lost
    blobs) have no reason to read — order_refund rows are refund-only,
    a recorded settle leg hash means the settle lane was in progress,
    and anything else needs the operator's --lane assertion."""
    if override:
        if str(row.get("kind")) == "order_refund" and override != "refund":
            click.echo("refusing: --lane settle on an order_refund row — that kind only ever refunds")
            return None
        return override
    if str(row.get("kind")) == "order_refund":
        return "refund"
    lane = _sweep_lane(row, cfg)
    if lane is not None:
        return lane
    if row.get("settle_ait_tx_hash") or row.get("settle_fee_tx_hash"):
        return "settle"
    click.echo(
        "refusing: cannot determine the sweep lane (no readable intent blob, no settle leg hash) — "
        "pass --lane settle|refund to assert it"
    )
    return None


async def _redrive_dead_proof(cfg: Any, drv: Any, sellmon: Any, row: dict[str, Any], lane: str) -> bool:
    """#3365: prove the recorded sweep intent DEAD before it may be cleared.

    A fresh intent at a new nonce double-pays if the old blob can still
    seal — so redrive refuses while a matching sealed outflow exists
    (confirm-swept territory) or while the intent's nonce is still free
    with a blob present (requeue territory: same-nonce re-broadcast).
    Dead means the nonce slot is consumed (account nonce moved past — the
    blob can never land) or no blob exists to conflict (free slot or no
    recorded intent at all). Prints the verdict; False = refused."""
    nonce = row.get("escrow_out_nonce")
    if nonce is None:
        click.echo("proof: no recorded sweep intent — nothing to kill; the monitor signs fresh")
        return True
    to_address, amount_units, exs_ref = _expected_for_lane(cfg, row, lane)
    outflow = await drv._find_escrow_outflow(cfg, int(nonce), to_address, amount_units, exs_ref)
    if outflow is not None:
        click.echo(
            f"refusing: a sealed outflow matches the recorded intent at nonce {nonce} — "
            "use confirm-swept to resolve it, not redrive"
        )
        return False
    account_nonce, _balance = await sellmon._account_view(cfg.escrow.escrow_address)
    if account_nonce <= int(nonce) and row.get("escrow_out_tx"):
        click.echo(
            f"refusing: intent nonce {nonce} is still free and its blob may still seal — "
            "use requeue for the same-nonce re-broadcast, or wait for the nonce to be consumed"
        )
        return False
    click.echo(f"proof: intent nonce {nonce} is dead (account nonce {account_nonce}) — safe to sign fresh")
    return True


async def _cmd_redrive(db: Any, mon: Any, drv: Any, sellmon: Any, args: argparse.Namespace) -> int:
    row = _review_row_or_refuse(db, args.ref)
    if row is None:
        return 1
    cfg = _load_exchange_config(mon)
    if cfg is None:
        return 1
    lane = await _redrive_lane(cfg, row, getattr(args, "lane", None))
    if lane is None:
        return 1
    if _inflight_refusal(db):
        return 1

    # #5014: refund on top of a paid ETH release double-pays the shop —
    # the refund lane is admitted only on positive proof of no send.
    refund_refusal = await _redrive_refund_lane_refusal(drv, row, lane)
    if refund_refusal is not None:
        click.echo(f"refusing: {refund_refusal}")
        return 1

    if not await _redrive_dead_proof(cfg, drv, sellmon, row, lane):
        return 1

    target = _REDRIVE_TARGET[lane]
    click.echo(
        f"planned write: status={target} ({lane} lane), escrow_out_nonce/tx cleared, "
        "sweep_rebroadcasts=0 — the machine re-drives the row from the pre-sweep status, "
        "re-running its own gates before signing a FRESH intent at the current nonce"
    )
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to redrive.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    # Redrive writes a PRE-SWEEP status — deliberately not the in-flight
    # vocabulary of requeue/confirm-swept (#5013: an in-flight write with a
    # cleared intent self-blocks every payout in both lanes). The atomic
    # union guard still applies; the #3365 intent-clear and fresh
    # rebroadcast budget ride in that write.
    rc = _guarded_resolve(db, row, target, args, "redrive", note, sweep_rebroadcasts=0, clear_escrow_intent=True)
    if rc != 0:
        return rc
    click.echo(f"row → {target} with cleared intent; the machine re-drives and signs a fresh sweep")
    return 0


# #5016: write-off is a one-shot command in its own process — the monitor's
# repeated-poll absence rule cannot accumulate for it, so the command
# repeats the probe itself. A single 404 is a transient view (restarting
# or lagging node, RPC flakiness), never proof of a reorg; only
# _WRITE_OFF_PROOF_PROBES consecutive absences earn the verdict.
_WRITE_OFF_PROOF_PROBES = 3
# Interval between the command's probes — monkeypatched to 0 in tests.
_WRITE_OFF_PROOF_INTERVAL_S = 2.0


async def _write_off_lock_absence_proof(lock_tx_hash: str) -> str | None:
    """Probe the inbound lock repeatedly within the command (#5016) —
    refusal text unless every probe agrees the canonical chain does not
    seal it.

    Any reappearance resets the evidence on the spot: the 'reorg' was a
    transient view and the row is owed the refund lane, not an abandon.
    An RPC error or a mempool-pending answer is not proof either. The
    chain-head read gates the whole probe: a node that cannot report its
    head cannot witness absence (the auditor's 'refuse if the node is
    behind' — a node behind the lock's block answers 404 for a lock that
    exists, and the head probe is the only competence check available to
    a one-shot command)."""
    from . import sell_escrow_monitor as sellmon

    try:
        await sellmon._chain_height()
    # head probe containment — an unreadable head means an incompetent witness
    except Exception as e:  # noqa: BLE001
        return f"node head unreadable ({e}) — a node that cannot report its height cannot prove a lock gone"
    from . import exchange_settlement_driver as drv

    # The command repeats the raw probe itself — the monitor's repeated-poll
    # rule cannot accumulate for a one-shot process. "Proven gone" per probe
    # is either straight absence or a sealed-FAILED lock (deterministic
    # chain content: the AIT leg never applied). Anything else — a sealed
    # lock, a mempool answer, an RPC error — breaks the chain on the spot.
    for attempt in range(1, _WRITE_OFF_PROOF_PROBES + 1):
        probe, _tx = await drv._probe_lock_tx(str(lock_tx_hash))
        if probe == "ok":
            return (
                f"inbound lock {lock_tx_hash} is canonically sealed (probe {attempt}/{_WRITE_OFF_PROOF_PROBES}) — "
                "the escrowed AIT is owed a refund, not an abandon"
            )
        if probe == "wait":
            return (
                f"inbound lock {lock_tx_hash} probe {attempt}/{_WRITE_OFF_PROOF_PROBES} is inconclusive "
                "(RPC error or mempool) — absence is not proven; retry when the node answers cleanly"
            )
        if attempt < _WRITE_OFF_PROOF_PROBES:
            await asyncio.sleep(_WRITE_OFF_PROOF_INTERVAL_S)
    return None


async def _write_off_proof_refusal(row: dict[str, Any]) -> str | None:
    """#3366: the proof gates write-off must pass before 'failed' is honest.

    kind=order_refund rows ARE the owed leg — writing one off abandons a
    refund the sender is still owed. And the inbound lock must be
    canonically proven gone: a still-sealed lock means the seller's
    AIT+fee sits in escrow and is owed back — the refund lane's job,
    not an abandon. 'wait' (RPC error / mempool) is not proof either.
    Since #5016 the absence itself must be proven by repeated probes
    within the command — one 404 is a transient view, never a verdict.
    Returns the refusal text, or None when the write-off may proceed."""
    if str(row.get("kind")) != "trade":
        return f"kind={row['kind']} rows owe their refund leg — write-off is trade-only; let the refund lane run (or escalate)"
    lock_tx_hash = row.get("lock_tx_hash")
    if not lock_tx_hash:
        return "no lock_tx_hash anchor — the inbound lock cannot be proven gone"
    return await _write_off_lock_absence_proof(str(lock_tx_hash))


async def _cmd_write_off(db: Any, args: argparse.Namespace) -> int:
    ref = args.ref
    rows = db.find_exchange_settlements(ref)
    if not rows:
        click.echo(f"no exchange settlement matching {ref}")
        return 1
    if len(rows) > 1:
        click.echo(f"refusing: {ref} matches {len(rows)} settlements — pass the row id")
        return 1
    row = rows[0]
    _print_row(row)
    if row["status"] not in db._EXCHANGE_SETTLEMENT_OPEN_STATUSES and row["status"] != "failed":
        click.echo(f"refusing: status={row['status']} is already terminal")
        return 1
    if row["status"] == "failed":
        click.echo("refusing: status=failed is already terminal")
        return 1
    if row["status"] not in _WRITE_OFF_STATUSES:
        click.echo(
            f"refusing: status={row['status']} is past the release decision — "
            "write-off abandons pre-release rows only; resolve the open leg "
            "(confirm-swept / requeue) or let the monitor decide"
        )
        return 1
    refusal = await _write_off_proof_refusal(row)
    if refusal is not None:
        click.echo(f"refusing: {refusal}")
        return 1

    click.echo(f"planned write: status=failed reason={args.reason}")
    click.echo(
        "note: 'failed' is terminal for the machine; the exchange mirror replays locked->failed "
        "and releases the buyer's committed ETH — reconcile the exchange side if the trade still shows open"
    )
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to write off.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    ok = db.update_exchange_settlement(
        str(row["id"]),
        "failed",
        error=f"operator:write-off {args.reason}",
        expected_statuses={row["status"]},
        **_audit_fields(args),
    )
    if not ok:
        click.echo("refusing: ledger write touched no row")
        return 1
    click.echo("row → failed (terminal; the monitor will never touch it again)")
    return 0


def _prepay_deposit_or_refuse(db: Any, tx_hash: str) -> dict[str, Any] | None:
    """The exchange-prepay deposit row for a tx hash, or a printed refusal."""
    dep: dict[str, Any] | None = db.get_deposit_by_tx_hash(tx_hash)
    if dep is None:
        click.echo(f"no eth_deposits row matching {tx_hash}")
        return None
    if dep["status"] == "exchange_prepay_posting":
        click.echo(
            "refusing: deposit status=exchange_prepay_posting — the settlement scan holds the claim: "
            "a credit post is in flight or its transport outcome was ambiguous (the credit may exist). "
            "The row converges on a later poll; never refund it manually in this state"
        )
        return None
    if dep["status"] == "exchange_credited":
        click.echo("refusing: deposit status=exchange_credited — the exchange already holds this credit; no refund")
        return None
    if dep["status"] != "exchange_prepay":
        click.echo(f"refusing: deposit status={dep['status']} — only 'exchange_prepay' rows are prepay credits")
        return None
    return dep


def _prepaid_deposit_on_exchange(mon: Any, tx_hash: str) -> bool | None:
    """Whether exchange.db's prepaid_deposits already holds this tx —
    True credited, False absent, None when the read is unavailable (the
    caller refuses on None: an unreadable exchange ledger cannot prove the
    credit never landed)."""
    try:
        cfg = mon._exchange_config()
    except ValueError:
        return None
    try:
        conn = sqlite3.connect(f"file:{cfg.exchange_db_path}?mode=ro", uri=True, timeout=10)
        try:
            row = conn.execute("SELECT 1 FROM prepaid_deposits WHERE lower(eth_tx_hash) = lower(?)", (tx_hash,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return row is not None


async def _cmd_prepay_redrive(db: Any, args: argparse.Namespace) -> int:
    """Delete the terminal ``credit:<tx>`` mark so the monitor re-posts
    ``prepaid_credit`` on its next poll — the re-drive half of #3369."""
    dep = _prepay_deposit_or_refuse(db, args.tx_hash)
    if dep is None:
        return 1
    mark_key = f"credit:{dep['tx_hash']}"
    mark = db.monitor_mark(mark_key)
    if mark is None:
        click.echo(f"no {mark_key} mark — the scan still sees this deposit; nothing to redrive")
        return 0
    if mark["outcome"] == "credited":
        click.echo("refusing: mark outcome=credited — the exchange already holds this deposit")
        return 1
    click.echo(f"planned write: DELETE exchange_monitor_marks {mark_key} (outcome={mark['outcome']})")
    click.echo("effect: the settlement monitor re-posts prepaid_credit next poll")
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to redrive.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    if not db.delete_monitor_mark(mark_key):
        click.echo("refusing: mark vanished between read and delete")
        return 1
    click.echo(f"mark deleted ({note}) — the monitor re-posts next poll")
    return 0


async def _cmd_prepay_refund(db: Any, mon: Any, args: argparse.Namespace) -> int:
    """Resolve an uncreditable exchange-prepay deposit: CAS the
    ``eth_deposits`` row to 'rejected' so it leaves the prepay scan AND
    the #3369 reserve term. Refuses when exchange.db already holds the
    credit — refunding then would pay the depositor twice."""
    dep = _prepay_deposit_or_refuse(db, args.tx_hash)
    if dep is None:
        return 1
    mark = db.monitor_mark(f"credit:{dep['tx_hash']}")
    if mark is not None and mark["outcome"] == "credited":
        click.echo("refusing: monitor mark outcome=credited — the exchange already holds this deposit")
        return 1
    credited = _prepaid_deposit_on_exchange(mon, dep["tx_hash"])
    if credited is None:
        click.echo("refusing: exchange.db unreadable or unconfigured — cannot prove the credit never landed")
        return 1
    if credited:
        click.echo("refusing: exchange.db prepaid_deposits already holds this tx_hash — credit landed; no refund")
        return 1
    click.echo(
        f"planned write: eth_deposits {dep['id']} status exchange_prepay -> rejected "
        f"({dep['amount_eth']} ETH from {dep['from_address']}, tag {dep['recipient']})"
    )
    click.echo(
        "effect: the deposit leaves the prepay scan and the reserve term; "
        "return the ETH to from_address with a deliberate manual send from the bridge float"
    )
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to resolve.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    if not db.update_deposit_status(dep["id"], "rejected", expected_statuses={"exchange_prepay"}):
        click.echo("refusing: deposit status moved between read and write")
        return 1
    click.echo(f"deposit → rejected ({note}); send {dep['amount_eth']} ETH to {dep['from_address']} manually")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="exchange_settlement_admin",
        description="Operator commands for exchange settlements parked in needs_review_sweep (see module docstring).",
    )
    parser.add_argument(
        "--env-file",
        action="append",
        default=None,
        help="EnvironmentFile to load (repeatable; default: the aitbc-wallet unit's set)",
    )
    parser.add_argument("--db", default=None, help="bridge sqlite path (default: the service's DB_PATH)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="exchange settlement lane enablement + config (read-only)")

    p_list = sub.add_parser("list", help="list settlements (default: all open statuses)")
    p_list.add_argument("--status", action="append", default=None, help="status filter (repeatable)")

    p_inspect = sub.add_parser("inspect", help="full row + intent metadata + escrow chain view")
    p_inspect.add_argument("ref")

    p_confirm = sub.add_parser(
        "confirm-swept", help="resolve needs_review_sweep after re-verifying the sealed outflow (dry-run default)"
    )
    p_confirm.add_argument("ref")
    p_confirm.add_argument("--tx", required=True, help="the sealed escrow outflow tx hash — verified on-chain")
    p_confirm.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_confirm.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_confirm.add_argument("--confirm", action="store_true", help="perform the status write")

    p_requeue = sub.add_parser("requeue", help="return a needs_review_sweep row to its sweep lane (dry-run default)")
    p_requeue.add_argument("ref")
    p_requeue.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_requeue.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_requeue.add_argument("--confirm", action="store_true", help="perform the status write")

    p_redrive = sub.add_parser(
        "redrive",
        help="prove the parked sweep intent dead, clear it, and sign a FRESH intent next poll (dry-run default)",
    )
    p_redrive.add_argument("ref")
    p_redrive.add_argument(
        "--lane",
        choices=("settle", "refund"),
        default=None,
        help="assert the sweep lane when the row carries no readable intent blob or settle leg hash",
    )
    p_redrive.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_redrive.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_redrive.add_argument("--confirm", action="store_true", help="perform the status write")

    p_off = sub.add_parser("write-off", help="terminal abandon of a pre-release settlement (dry-run default)")
    p_off.add_argument("ref")
    p_off.add_argument("--reason", required=True, help="abandon reason — recorded in the row's error field")
    p_off.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_off.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_off.add_argument("--confirm", action="store_true", help="perform the status write")

    p_redrive = sub.add_parser(
        "prepay-redrive", help="clear a terminal credit mark so prepaid_credit re-posts (dry-run default)"
    )
    p_redrive.add_argument("tx_hash")
    p_redrive.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_redrive.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_redrive.add_argument("--confirm", action="store_true", help="perform the mark delete")

    p_refund = sub.add_parser("prepay-refund", help="resolve an uncreditable prepay deposit to 'rejected' (dry-run default)")
    p_refund.add_argument("tx_hash")
    p_refund.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_refund.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_refund.add_argument("--confirm", action="store_true", help="perform the status write")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    _load_env_files(args.env_file or _DEFAULT_ENV_FILES)
    if _host_gates():
        return 2

    from . import bridge_db as db
    from . import bridge_withdraw_monitor as wdm
    from . import exchange_settlement_driver as drv
    from . import exchange_settlement_monitor as mon
    from . import sell_escrow_monitor as sellmon

    _sync_wdm_env(wdm)
    if args.command == "status":
        # Env-only: readable even where no ledger exists yet.
        enabled, reason = mon.exchange_config_status()
        click.echo(json.dumps({"enabled": enabled, "reason": reason}, indent=2, default=str))
        return 0

    # #3337: DB_PATH was computed at import, before --env-file loaded —
    # re-resolve so the ledger check below hits the env-file path.
    db.DB_PATH = db.default_db_path()
    db_target = args.db or db.DB_PATH
    if not os.path.exists(db_target):
        click.echo(f"refusing: no bridge ledger at {db_target} — the command runs where the ledger exists")
        return 2
    if args.db:
        db.DB_PATH = args.db
    # #3380: init_db runs DDL/migrations — read-only verbs (list/inspect)
    # must not issue it as root against the live ledger. Only the mutating
    # verbs keep it (they are the ones that could need a missing table).
    if args.command in {"confirm-swept", "requeue", "redrive", "write-off", "prepay-redrive", "prepay-refund"}:
        db.init_db()

    handlers = {
        "list": lambda: _cmd_list(db, args),
        "inspect": lambda: _cmd_inspect(db, mon, args.ref),
        "confirm-swept": lambda: _cmd_confirm_swept(db, mon, drv, sellmon, args),
        "requeue": lambda: _cmd_requeue(db, mon, drv, args),
        "redrive": lambda: _cmd_redrive(db, mon, drv, sellmon, args),
        "write-off": lambda: _cmd_write_off(db, args),
        "prepay-redrive": lambda: _cmd_prepay_redrive(db, args),
        "prepay-refund": lambda: _cmd_prepay_refund(db, mon, args),
    }
    handler = handlers.get(args.command)
    if handler is None:
        return 2
    return asyncio.run(handler())


if __name__ == "__main__":
    sys.exit(main())
