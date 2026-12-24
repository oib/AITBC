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
    resume-release <ref>                scan-held exit for a false alarm: durable operator
                                          clearance + back to 'locked' — the scan never scans
                                          the row again
    record-release <ref> --tx H         scan-held exit for a paid trade: re-verifies H on
                                          chain, then closes the row as chain truth when the
                                          AIT legs already sealed, or writes 'released' so
                                          the machine settles them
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
from decimal import Decimal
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


# #5198: the scan-hold error prefix the release gate writes — the fallback
# evidence for rows held before the first_release_scan column existed.
_SCAN_HOLD_ERROR_PREFIX = "first-release restore scan"
_SCAN_EVIDENCE_VERDICTS = ("match", "cap_hit", "no_horizon")


def _scan_evidence_verdict(row: dict[str, Any]) -> str | None:
    """The scan-hold evidence a row carries, or None — column first, the
    error-text prefix as the legacy fallback. 'operator_cleared' is no
    evidence: the operator already attested it does not apply."""
    verdict = row.get("first_release_scan")
    if verdict in _SCAN_EVIDENCE_VERDICTS:
        return str(verdict)
    error = str(row.get("error") or "")
    if error.startswith(f"{_SCAN_HOLD_ERROR_PREFIX} verdict match"):
        return "match"
    if error.startswith(_SCAN_HOLD_ERROR_PREFIX):
        return "cap_hit"
    return None


async def _refund_target_release_refusal(drv: Any, row: dict[str, Any], scan_evidence_checked: bool = False) -> str | None:
    """#5014: a refund target is only honest when the recorded ETH release
    is proven never sent. 'sent' means the buyer/shop already holds the
    ETH — refunding the AIT on top double-pays; 'unknown' means the
    verdict cannot be proven either way, which is not evidence the value
    never moved. Rows without a recorded release intent never paid ETH,
    so they pass trivially — UNLESS the restore scan held them on evidence
    a payment may already exist (#5198): scan evidence is exactly the
    'unknown' shape. --scan-evidence-checked is the operator's attested
    escape for evidence they verified is not a real payment. Returns the
    refusal text, or None."""
    if not (row.get("eth_tx_hash") or row.get("release_nonce") is not None):
        verdict = _scan_evidence_verdict(row)
        if verdict is not None and not scan_evidence_checked:
            return (
                f"the first-release restore scan held this row on evidence a payment may already exist "
                f"(verdict {verdict!r}) — a refund on top of a paid trade double-pays. "
                "If the payment is real use record-release; if the evidence is not a payment, re-check it "
                "on chain and re-run with --scan-evidence-checked, or resume-release the trade back to normal"
            )
        return None
    outcome, reason = await drv._verify_settlement_release_outcome(row)
    if outcome == "not_sent":
        return None
    return (
        f"the recorded ETH release outcome is {outcome!r} ({reason}) — not proven never sent; "
        "a refund on top of a paid (or possibly-paid) release double-pays. "
        "Use the settle lane when the release sealed, or resolve the release verdict first"
    )


async def _redrive_refund_lane_refusal(
    drv: Any, row: dict[str, Any], lane: str, scan_evidence_checked: bool = False
) -> str | None:
    """The #5014 release gate scoped to redrive's refund lane — settle-lane
    redrives are the correct resolution when the ETH was paid and pass
    unconditionally."""
    if lane != "refund":
        return None
    return await _refund_target_release_refusal(drv, row, scan_evidence_checked)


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
    first_release_scan: str | None = None,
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
        first_release_scan=first_release_scan,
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


def _settle_lane_eth_refusal(row: dict[str, Any], lane: str) -> str | None:
    """#5198: a settle redrive pays the trade out — honest only when the
    ETH leg is recorded. Scan-held rows carry none: accepted here they
    land at 'released' and stall forever (the auditor: "settle stays on
    released"). record-release is the correct command for a paid trade.
    order_refund rows have no ETH leg at all — the check is trade-only."""
    if lane != "settle" or row.get("kind") != "trade":
        return None
    if row.get("eth_tx_hash") or row.get("release_nonce") is not None:
        return None
    return (
        "settle lane on a row with no recorded ETH leg — a settle pays for a trade "
        "never proven paid. If the ETH was paid use record-release; if it was not, the refund "
        "lane or resume-release are the honest exits"
    )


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

    settle_refusal = _settle_lane_eth_refusal(row, lane)
    if settle_refusal is not None:
        click.echo(f"refusing: {settle_refusal}")
        return 1

    # #5014: refund on top of a paid ETH release double-pays the shop —
    # the refund lane is admitted only on positive proof of no send.
    refund_refusal = await _redrive_refund_lane_refusal(drv, row, lane, getattr(args, "scan_evidence_checked", False))
    if refund_refusal is not None:
        click.echo(f"refusing: {refund_refusal}")
        return 1

    if not await _redrive_dead_proof(cfg, drv, sellmon, row, lane):
        return 1

    return _write_redrive(db, row, args, lane)


def _write_redrive(db: Any, row: dict[str, Any], args: argparse.Namespace, lane: str) -> int:
    """Confirm gate + ledger write for redrive — extracted so the command
    body stays inside the complexity budget."""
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
    # #5228: admitted on the operator's scan-evidence attestation, the refund
    # lane carries it durably — otherwise the refund-time scan re-holds the row
    # on the same evidence next pass and the approval accomplishes nothing.
    attestation = "operator_cleared" if lane == "refund" and getattr(args, "scan_evidence_checked", False) else None
    rc = _guarded_resolve(
        db, row, target, args, "redrive", note, sweep_rebroadcasts=0, clear_escrow_intent=True, first_release_scan=attestation
    )
    if rc != 0:
        return rc
    click.echo(f"row → {target} with cleared intent; the machine re-drives and signs a fresh sweep")
    return 0


def _scan_held_shape_refusal(row: dict[str, Any]) -> str | None:
    """resume-release/record-release fit exactly one shape: the scan-held,
    pre-release park — needs_review_sweep with no recorded ETH leg and no
    sweep intent. Every other shape has its own verb."""
    if row.get("kind") != "trade":
        return "only trade rows carry an ETH release — order_refund rows are never scan-held"
    if row.get("eth_tx_hash") or row.get("release_nonce") is not None:
        return (
            "the row already carries a recorded ETH leg — not a scan-held pre-release row; "
            "the release-outcome gates and the sweep verbs (confirm-swept/requeue/redrive) own it"
        )
    if row.get("escrow_out_nonce") is not None or row.get("escrow_out_tx"):
        return "the row carries a recorded sweep intent — use confirm-swept, requeue or redrive"
    return None


async def _cmd_resume_release(db: Any, mon: Any, args: argparse.Namespace) -> int:
    """#5198 wanted exit 1, exchange lane: a scan-held trade back to normal
    payment. Same contract as the sell lane: the operator's attestation is
    durable (first_release_scan='operator_cleared'), the row returns to
    'locked', the scan never scans it again, and the machine's own gates
    decide what happens next."""
    row = _review_row_or_refuse(db, args.ref)
    if row is None:
        return 1
    refusal = _scan_held_shape_refusal(row)
    if refusal is not None:
        click.echo(f"refusing: {refusal}")
        return 1
    evidence = _scan_evidence_verdict(row)
    click.echo(
        f"scan evidence on the row: {evidence or 'none recorded'} — the error text carries the detail:\n"
        f"  {row.get('error') or '<no error text>'}"
    )
    click.echo(
        "planned write: status=locked, first_release_scan=operator_cleared — the trade returns to the "
        "normal payment path and the restore scan never scans it again; the machine's own gates "
        "(deadline, float, feed) still decide"
    )
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to resume the release path.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    # a pre-sweep write — no in-flight vocabulary is touched, so sweep
    # serialization is not implicated; the machine serializes the sweep
    # it may later sign itself.
    ok = db.update_exchange_settlement(
        str(row["id"]),
        "locked",
        first_release_scan="operator_cleared",
        error="operator:resume-release",
        expected_statuses={row["status"]},
        **_audit_fields(args),
    )
    if not ok:
        click.echo("refusing: ledger write touched no row")
        return 1
    click.echo("row → locked with operator clearance; the machine resumes the normal trade flow next poll")
    return 0


async def _verify_release_payment_on_chain(
    wdm: Any, tx_hash: str, recipient: str, eth_amount: Any
) -> tuple[dict[str, Any] | None, str | None]:
    """(facts, refusal) — same verification contract as the sell lane: the
    payment must be sealed with a success receipt, sent by the bridge
    wallet, to the row's seller ETH address, for exactly the recorded
    amount when the row carries one."""
    try:
        tx = await wdm._eth_rpc("eth_getTransactionByHash", [tx_hash])
        receipt = await wdm._eth_rpc("eth_getTransactionReceipt", [tx_hash])
    # verification containment — an unreadable chain proves nothing
    except Exception as exc:  # noqa: BLE001
        return None, f"the ETH chain view is unreachable ({exc}) — no verification, no write"
    if not tx:
        return None, f"no transaction {tx_hash} on the ETH chain"
    if not tx.get("blockNumber"):
        return None, f"transaction {tx_hash} is not sealed yet — re-check after it seals"
    if not receipt or str(receipt.get("status") or "") != "0x1":
        return None, f"transaction {tx_hash} has no success receipt — a reverted payment moved no value"
    wallet = str(wdm.ETH_WALLET_ADDRESS or "")
    if str(tx.get("from") or "").lower() != wallet.lower():
        return None, (
            f"transaction sender {tx.get('from')} is not the bridge wallet {wallet} — "
            "the scan's evidence class is bridge-wallet payments"
        )
    if str(tx.get("to") or "").lower() != str(recipient or "").lower():
        return None, f"transaction recipient {tx.get('to')} is not the row's seller ETH address {recipient}"
    if eth_amount is not None:
        try:
            expected_wei = int(Decimal(str(eth_amount)) * Decimal(10**18))
            actual_wei = int(str(tx.get("value") or "0x0"), 16)
        # parse containment — unreadable numbers cannot verify
        except Exception as exc:  # noqa: BLE001
            return None, f"payment amount unreadable ({exc}) — no verification, no write"
        if actual_wei != expected_wei:
            return None, (
                f"transaction value {actual_wei} wei != the row's recorded {expected_wei} wei "
                f"({eth_amount} ETH) — not this trade's payment"
            )
    return tx, None


async def _classify_sealed_outflows(
    sellmon: Any, escrow_address: str, row: dict[str, Any], treasury: str
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """(legs, refusal) — sealed escrow outflows carrying this row's exs_ref,
    classified by recipient: 'ait' the buyer leg, 'fee' the treasury leg,
    'refund' the seller leg. The exchange settle runs two legs — BOTH must
    be present for a finished close; a partial chain state refuses rather
    than improvise a second payment of the sealed leg."""
    exs_ref = str(row["id"])
    try:
        # the scan machinery lives in the sell lane's monitor — both lanes
        # share the one escrow account, so its chain view is the same chain.
        # The proof needs COMPLETE history: the cursor-bounded scan window
        # never reaches deep rows, so the one-shot full walk it is.
        from .sell_admin import _full_escrow_outflows  # deferred — the sell lane owns the escrow-scan machinery

        txs = await _full_escrow_outflows(sellmon, escrow_address)
    # scan containment — an unreadable or truncated scan proves nothing either way
    except Exception as exc:  # noqa: BLE001
        return {}, f"the escrow outflow scan is unreachable or incomplete ({exc}) — cannot prove the AIT leg's state"
    legs: dict[str, dict[str, Any]] = {}
    foreign = []
    for tx in txs:
        sender = (tx.get("sender") or tx.get("from") or "").lower()
        if sender != escrow_address.lower():
            continue
        payload = tx.get("payload") or {}
        if str(payload.get("exs_ref")) != exs_ref:
            continue
        if str(tx.get("status") or "") == "failed":
            continue  # a failed outflow moved no value
        recipient = str(tx.get("recipient") or tx.get("to") or "").lower()
        if recipient == str(row.get("buyer_address") or "").lower():
            legs.setdefault("ait", tx)
        elif recipient == str(treasury).lower():
            legs.setdefault("fee", tx)
        elif recipient == str(row.get("seller_address") or "").lower():
            legs.setdefault("refund", tx)
        else:
            foreign.append(tx)
    if foreign:
        hashes = ", ".join(str(t.get("tx_hash") or t.get("hash")) for t in foreign)
        return (
            {},
            f"sealed outflow(s) carry this row's exs_ref toward neither buyer/treasury/seller ({hashes}) — inconsistent chain state; escalate",
        )
    return legs, None


def _record_release_target(
    legs: dict[str, dict[str, Any]], args: argparse.Namespace, nonce: int
) -> tuple[str, dict[str, Any]] | None:
    """The close decision from the sealed-leg classification: (target,
    write fields), or None with the refusal already printed. Both settle
    legs close 'settled'; the refund leg alone closes 'refunded'; a
    partial state refuses — completing now would double-pay the sealed
    leg; nothing sealed means the machine settles from 'released'."""
    fields: dict[str, Any] = {
        "eth_tx_hash": str(args.tx),
        "release_nonce": nonce,
        "error": "operator:record-release",
    }
    if "ait" in legs and "fee" in legs:
        fields["settle_ait_tx_hash"] = str(legs["ait"].get("tx_hash") or legs["ait"].get("hash") or "")
        fields["settle_fee_tx_hash"] = str(legs["fee"].get("tx_hash") or legs["fee"].get("hash") or "")
        click.echo(
            f"planned write: status=settled — both settle legs are sealed on chain "
            f"(ait {fields['settle_ait_tx_hash']}, fee {fields['settle_fee_tx_hash']}); the trade closes as chain truth"
        )
        return "settled", fields
    if "refund" in legs and "ait" not in legs and "fee" not in legs:
        fields["refund_tx_hash"] = str(legs["refund"].get("tx_hash") or legs["refund"].get("hash") or "")
        click.echo(f"planned write: status=refunded — the refund leg {fields['refund_tx_hash']} is sealed on chain")
        return "refunded", fields
    if legs:
        present = ", ".join(sorted(legs))
        click.echo(
            f"refusing: partial chain state — only the {present} leg(s) are sealed; completing the trade now "
            "would double-pay the sealed leg. Escalate: resolve the legs individually (confirm-swept shape)"
        )
        return None
    click.echo(
        f"planned write: status=released with eth_tx_hash={args.tx} release_nonce={nonce} — no AIT-leg "
        "outflow is sealed, so the machine's outcome verify answers 'sent' and the settle sweep runs next poll"
    )
    return "released", fields


async def _cmd_record_release(db: Any, mon: Any, args: argparse.Namespace) -> int:
    """#5198 wanted exit 2, exchange lane: record the chain-verified ETH
    payment — then the AIT settles or the row closes as chain truth.

    * both settle legs already sealed → close 'settled' with every real hash
    * the refund leg sealed → close 'refunded' as chain truth
    * exactly one settle leg sealed → refuse: a partial completion the
      command must not improvise on
    * nothing sealed → write 'released' with the ETH facts: the machine's
      outcome verify answers 'sent' and drives the settle sweep
    """
    from . import bridge_withdraw_monitor as wdm  # deferred — circular with the monitor

    row = _review_row_or_refuse(db, args.ref)
    if row is None:
        return 1
    refusal = _scan_held_shape_refusal(row)
    if refusal is not None:
        click.echo(f"refusing: {refusal}")
        return 1
    cfg = _load_exchange_config(mon)
    if cfg is None:
        return 1

    tx, refusal = await _verify_release_payment_on_chain(
        wdm, str(args.tx), str(row.get("seller_eth_address") or ""), row.get("eth_amount")
    )
    if refusal is not None:
        click.echo(f"refusing: {refusal}")
        return 1
    if tx is None:  # the verifier's contract: no refusal means facts in hand — unreached, typed narrow
        raise RuntimeError("release payment verification returned neither facts nor refusal")
    nonce = int(str(tx.get("nonce") or "0x0"), 16)
    click.echo(
        f"verification: payment {args.tx} sealed with a success receipt — "
        f"{tx.get('value')} wei from the bridge wallet to {tx.get('to')} at nonce {nonce}"
    )

    from . import sell_escrow_monitor as sellmon

    legs, refusal = await _classify_sealed_outflows(sellmon, cfg.escrow.escrow_address, row, cfg.escrow.treasury_address)
    if refusal is not None:
        click.echo(f"refusing: {refusal}")
        return 1

    decided = _record_release_target(legs, args, nonce)
    if decided is None:
        return 1
    target, fields = decided
    return _write_recorded_release(db, row, args, target, fields)


def _write_recorded_release(
    db: Any, row: dict[str, Any], args: argparse.Namespace, target: str, fields: dict[str, Any]
) -> int:
    """Confirm gate + ledger write for record-release — extracted so the
    command body stays inside the complexity budget."""
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to record the release.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    # a pre-sweep/terminal write — no in-flight vocabulary is touched; the
    # machine serializes the sweep it may later sign itself.
    ok = db.update_exchange_settlement(
        str(row["id"]),
        target,
        expected_statuses={row["status"]},
        **fields,
        **_audit_fields(args),
    )
    if not ok:
        click.echo("refusing: ledger write touched no row")
        return 1
    if target == "released":
        click.echo("row → released with the payment recorded; the machine settles the AIT legs on its next poll")
    else:
        click.echo(f"row → {target} — the trade is closed as chain truth")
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

    # #5151: the head probe alone proves nothing — a node behind the lock's
    # block answers 404 consistently for a lock that exists (the probes run
    # seconds apart, one block takes ~70s). The witness's competence is the
    # age of its newest sealed block: anything beyond the budget means the
    # node is still catching up and its absence answers are worthless.
    tip_age = await sellmon._node_tip_block_age_s()
    if tip_age is None:
        return "node tip unreadable — a node that cannot report its newest sealed block cannot prove a lock gone"
    if tip_age > sellmon._NODE_TIP_MAX_BLOCK_AGE_S:
        return (
            f"node tip is {tip_age:.0f}s old (budget {sellmon._NODE_TIP_MAX_BLOCK_AGE_S:.0f}s) — the node is "
            "still catching up and answers 404 for locks sealed above its height; "
            "write-off refuses until the tip is current"
        )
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
    p_redrive.add_argument(
        "--scan-evidence-checked",
        action="store_true",
        help="attest the restore-scan evidence on this row was re-checked on chain and is not a real payment "
        "(the refund lane refuses without it while scan evidence marks the row)",
    )

    p_resume = sub.add_parser(
        "resume-release",
        help="scan-held trade rows only: return the trade to the normal payment path after the operator "
        "checked the scan evidence (dry-run default)",
    )
    p_resume.add_argument("ref")
    p_resume.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_resume.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_resume.add_argument("--confirm", action="store_true", help="perform the status write")

    p_record = sub.add_parser(
        "record-release",
        help="scan-held trade rows only: record the chain-verified ETH payment — the AIT settles or the row "
        "closes as chain truth (dry-run default)",
    )
    p_record.add_argument("ref")
    p_record.add_argument("--tx", required=True, help="the ETH payment tx hash — re-verified on chain")
    p_record.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_record.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_record.add_argument("--confirm", action="store_true", help="perform the status write")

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
    if args.command in {
        "confirm-swept",
        "requeue",
        "redrive",
        "write-off",
        "prepay-redrive",
        "prepay-refund",
        "resume-release",
        "record-release",
    }:
        db.init_db()

    handlers = {
        "list": lambda: _cmd_list(db, args),
        "inspect": lambda: _cmd_inspect(db, mon, args.ref),
        "confirm-swept": lambda: _cmd_confirm_swept(db, mon, drv, sellmon, args),
        "requeue": lambda: _cmd_requeue(db, mon, drv, args),
        "redrive": lambda: _cmd_redrive(db, mon, drv, sellmon, args),
        "resume-release": lambda: _cmd_resume_release(db, mon, args),
        "record-release": lambda: _cmd_record_release(db, mon, args),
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
