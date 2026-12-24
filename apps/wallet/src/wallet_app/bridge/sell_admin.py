#!/usr/bin/env python3
"""Operator commands for escrowed AIT->ETH sell locks (ETH-13).

Run on hub inside the wallet environment — the same env files the
aitbc-wallet unit loads::

    cd /opt/aitbc
    PYTHONPATH=/opt/aitbc/apps/wallet/src:/opt/aitbc/packages/py/aitbc-sdk/src:/opt/aitbc/packages/py/aitbc-crypto/src \
        venv/bin/python -m wallet_app.bridge.sell_admin <command> [args]

Commands:
    status                                sell lane enablement + non-secret config
                                          (sell_config_status + flags + limits;
                                          env-only — runs before the ledger gate)
    list [--status S]...                  sell-lock rows (default: every open status)
    inspect <ait_tx_hash>                 full row + quote + persisted sweep intent
                                          (never the signed blob) + escrow account view
    confirm-swept <ait_tx_hash> --tx H    resolve a 'needs_review_sweep' row whose
                                          outflow DID seal: H is re-verified on-chain
                                          with the monitor's own match rule (nonce +
                                          recipient + amount + payload.sell_ref) AND the
                                          #2891 canonical seal-depth gate before
                                          the row goes 'settled'/'refunded'
    requeue <ait_tx_hash>                 return a 'needs_review_sweep' row to the in-flight
                                          status its intent was in ('settling' for a settle,
                                          'refunding' for a refund) — the monitor re-drives
                                          the STORED nonce+blob next poll, never a fresh
                                          sweep at a new nonce
    resweep <ait_tx_hash> [--lane L]      exit for a 'needs_review_sweep' row whose
                                          recorded intent is provably dead (missing
                                          nonce/blob, or nonce consumed by a foreign
                                          tx): proves no escrow outflow carries the
                                          lock's sell_ref and the recorded nonce is
                                          consumed, then returns the row to a fresh
                                          sweep at a NEW nonce — --lane declares the
                                          leg when the intent blob is unreadable
    resume-release <ait_tx_hash>          scan-held exit for a false alarm: records the
                                          operator's clearance durably and returns the row
                                          to 'locked' — the machine's own gates decide what
                                          happens next; the scan never scans it again
    record-release <ait_tx_hash> --tx H   scan-held exit for a paid sale: re-verifies H on
                                          chain (sealed, success, bridge-wallet sender, the
                                          row's recipient+amount), then closes the row as
                                          chain truth when the AIT leg already sealed, or
                                          writes 'released' so the machine settles it
    write-off <ait_tx_hash> --reason …    terminal abandon; the ETH leg stays recorded,
                                          the AIT leg is marked abandoned
    revive <ait_tx_hash> --to STATUS      re-drive a machine-terminal 'reorged' or
                                          'below_fee' row (STATUS: locked | released |
                                          refund_pending) — only after the inbound
                                          lock re-proves canonically sealed; a
                                          genuinely absent lock has nothing to
                                          re-drive and refuses
    sweep-now <ait_tx_hash>               queued_fee_settle/queued_fee_refund: run the
                                          monitor's own _escrow_sweep once now — an
                                          accelerator for "I just funded the escrow",
                                          not an override (a short float re-parks).
                                          'below_fee' rows may also sweep-now: the
                                          operator accepts the fee-float cost to
                                          recover AIT the auto-refund refused (#3356)

Safety rules (ETH-13):
- Root on the hub host only: the command refuses when euid != 0 and when
  BLOCKCHAIN_MODE != 'hub' in the loaded env set — the check is env-derived,
  no hostname is hardcoded. It also refuses when the ledger DB does not
  exist rather than let init_db create an empty one elsewhere.
- 'needs_review_sweep' is the only operator-gated status: confirm-swept,
  requeue and resweep refuse any other row, and plain 'needs_review' (the
  ETH-release path) is never matched — the monitor still auto-resumes it.
- Every status change goes through bridge_db.update_sell_lock_status — the
  same write path the monitor uses. Nothing here writes raw SQL.
- Nothing here signs or broadcasts except 'sweep-now', which runs the
  monitor's own _escrow_sweep — the one place nonce+blob are persisted
  before broadcast. 'requeue' only returns the row to the monitor's
  in-flight resolver, which re-broadcasts the stored blob; the monitor
  signs nothing new. 'resweep' is the dead-intent exit: it proves no
  outflow carries the lock's sell_ref and the recorded nonce is consumed
  before returning the row to a fresh sweep at a NEW nonce. 'confirm-swept'
  verifies, it never sends. 'revive'
  only flips a machine-terminal row back to a monitor status — the
  monitor's own gates (canonical recheck, ETH-outcome verify, fee bound)
  decide what actually happens next.
- Serialization holds: 'requeue', 'resweep', 'revive' and 'sweep-now' refuse while a
  'settling'/'refunding' row is in flight — the one-sweep rule applies to
  manual actions too.
- write-off is a pre-release abandon only: it refuses every status past
  the release decision — 'released'/'queued_fee_settle' already sent ETH
  and still owe the AIT settle, 'refund_pending'/'queued_fee_refund'/
  'orphaned'/'needs_review*' still owe an AIT leg, and 'releasing'/
  'settling'/'refunding' have a live send in flight. Abandoning those
  strands money with no sweep owner (#2923); resolve the open leg
  (confirm-swept / requeue / resweep / sweep-now) instead.
- Every mutating verb is a dry-run by default; --confirm requires a
  non-empty --note. Resolutions stamp resolved_by/resolved_at/operator_note
  and carry 'operator:<verb>' in the row's error field (confirm-swept,
  requeue, revive, write-off).
- SELL_ESCROW_ENABLED is not required: operator duties exist even while
  the feature flag is dark. What is required for chain-touching verbs is
  the sell config (AIT_SELL_ESCROW / SELL_TREASURY_ADDRESS / CHAIN_ID) and,
  for sweep-now, a loadable escrow key slot.
- Output never prints the stored signed blob, key material, or an RPC URL
  with path/query — endpoint text is redacted to scheme://host.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys
from wallet_app.utc_time import utc_now_iso
from decimal import Decimal
from typing import Any

from .url_redact import redact_text
from .withdraw_admin import _DEFAULT_ENV_FILES, _load_env_files, _sync_wdm_env
import click

# The only status an operator action may move. Plain 'needs_review' (the
# ETH-release path) stays machine-owned — it still auto-resumes.
_OPERATOR_GATED_STATUS = "needs_review_sweep"

# Fee-parked rows sweep-now may accelerate; 'below_fee' is the operator
# exit for locks the auto-refund refused as unpayable (#3356).
_FEE_QUEUED_STATUSES = ("queued_fee_settle", "queued_fee_refund")
_SWEEP_NOW_STATUSES = _FEE_QUEUED_STATUSES + ("below_fee",)

# write-off is allowed only before the release decision: nothing has left
# and no AIT leg is owed yet. Every later status either already spent ETH
# or still owes a settle/refund — terminally abandoning it would strand
# the money outside every worklist (#2923).
_WRITE_OFF_STATUSES = ("locked", "stale_price", "queued_reserve")

# revive (#3347) accepts only the two machine-terminal statuses no verb
# could move: 'reorged' (inbound lock absent/failed on the canonical
# view) and 'below_fee' (refund parked under the sweep-fee bound). Both
# keep their escrowed AIT — or an already-released ETH leg — with no
# worklist owner until an operator re-drives them.
_REVIVE_SOURCES = ("reorged", "below_fee")

# Literal requeue targets (decided 14 Oct, corrected #3344): the row returns
# to the IN-FLIGHT status its intent was in — 'settling'/'refunding' — so the
# monitor's _resolve_escrow_sweep re-drives the persisted nonce+blob. The
# stored blob is re-broadcast at the SAME nonce (chain-deduped — it can never
# pay twice), a late-sealing old blob resolves the row, and a nonce consumed
# by a foreign tx bounces back to needs_review_sweep. Returning to
# 'released'/'refund_pending' instead would run a fresh _escrow_sweep at a
# NEW nonce — the old blob could still seal later and pay the same AIT twice.
_LANE_REQUEUE_TARGET = {"settle": "settling", "refund": "refunding"}

# resweep targets: same pre-sweep statuses, but reached only after the
# absence proof — the monitor then signs a FRESH intent at a new nonce.
_RESWEEP_TARGET = {"settle": "released", "refund": "refund_pending"}
_LANE_FINAL_STATUS = {"settle": "settled", "refund": "refunded"}
_LANE_HASH_FIELD = {"settle": "settle_tx_hash", "refund": "refund_tx_hash"}


# #5198: the scan-hold error prefix the release gate writes. Machine-written,
# fixed vocabulary — the same constant marks the evidence for rows held
# before the first_release_scan column existed.
_SCAN_HOLD_ERROR_PREFIX = "first-release restore scan"
_SCAN_EVIDENCE_VERDICTS = ("match", "cap_hit", "no_horizon")


def _scan_evidence_verdict(row: dict[str, Any]) -> str | None:
    """The scan-hold evidence a row carries, or None. Column first; the
    error-text prefix is the fallback for rows held before the column
    existed (the auditor's repro shape — the found payment hash is in the
    prose). 'operator_cleared' is no evidence: the operator already
    attested the scan's finding does not apply to this row."""
    verdict = row.get("first_release_scan")
    if verdict in _SCAN_EVIDENCE_VERDICTS:
        return str(verdict)
    error = str(row.get("error") or "")
    if error.startswith(f"{_SCAN_HOLD_ERROR_PREFIX} verdict match"):
        return "match"
    if error.startswith(_SCAN_HOLD_ERROR_PREFIX):
        return "cap_hit"
    return None


async def _refund_target_release_refusal(row: dict[str, Any], scan_evidence_checked: bool = False) -> str | None:
    """#5014: a refund target is only honest when the recorded ETH release
    is proven never sent. 'sent' means the shop already holds the ETH —
    refunding its AIT on top double-pays; 'unknown' means the verdict
    cannot be proven either way, which is not evidence the value never
    moved. Rows without a recorded release intent never paid ETH, so they
    pass trivially — UNLESS the restore scan held them on evidence a
    payment may already exist (#5198): scan evidence is exactly the
    'unknown' shape, and refunding on top of it is the auditor's
    AIT-on-top-of-ETH defect. The operator's explicit
    --scan-evidence-checked attestation is the escape for evidence they
    verified is not a real payment. Returns the refusal text, or None."""
    if not (row.get("eth_tx_hash") or row.get("release_nonce") is not None):
        verdict = _scan_evidence_verdict(row)
        if verdict is not None and not scan_evidence_checked:
            return (
                f"the first-release restore scan held this row on evidence a payment may already exist "
                f"(verdict {verdict!r}) — a refund on top of a paid sale double-pays the shop. "
                "If the payment is real use record-release; if the evidence is not a payment, re-check it "
                "on chain and re-run with --scan-evidence-checked, or resume-release the sale back to normal"
            )
        return None
    # Deferred import + module-attribute resolution, same pattern as the
    # settlement module's own delegates: the outcome verify must bind the
    # implementation module's current attribute, not the monitor's
    # import-time re-export copy.
    from . import sell_escrow_settlement as _ses

    outcome, reason = await _ses._verify_sell_release_outcome(row)
    if outcome == "not_sent":
        return None
    return (
        f"the recorded ETH release outcome is {outcome!r} ({reason}) — not proven never sent; "
        "a refund on top of a paid (or possibly-paid) release double-pays the shop. "
        "Use the settle lane when the release sealed, or resolve the release verdict first"
    )


async def _revive_target_refusal(row: dict[str, Any], target: str, scan_evidence_checked: bool = False) -> str | None:
    """revive's target admission gates — the refusal text, or None.

    '--to locked' re-runs the ETH release path, which is only honest while
    the ETH leg never left. '--to refund_pending' is the #5014 case: the
    refund double-pays the shop on top of a paid release, so it is admitted
    only on positive proof of no send."""
    if target == "locked" and (row.get("eth_tx_hash") or row.get("released_at")):
        return (
            "--to locked re-runs the ETH release path but this row's ETH leg already "
            "left — use --to released when the release sealed (settle owed), or --to refund_pending "
            "only when the release is proven never sent (the target itself verifies this and refuses otherwise)"
        )
    if target == "refund_pending":
        return await _refund_target_release_refusal(row, scan_evidence_checked)
    return None


async def _refund_lane_refusal(row: dict[str, Any], lane: str, scan_evidence_checked: bool = False) -> str | None:
    """The #5014 release gate scoped to a refund sweep lane — settle lanes
    are the correct resolution when the ETH was paid and pass
    unconditionally."""
    if lane != "refund":
        return None
    return await _refund_target_release_refusal(row, scan_evidence_checked)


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


def _sweep_lane(row: dict[str, Any], treasury_address: str | None) -> str | None:
    """Which lane the row's persisted sweep intent was in — 'settle' or
    'refund', or None when the intent blob is missing/unreadable.

    The lane cannot be read from the row's status: by the time an operator
    touches it the status is 'needs_review_sweep' either way. The stored
    blob's payload.reason is authoritative ('sell_settle' vs the refund
    reason); the recipient address is the fallback check.
    """
    meta = _intent_metadata(row)
    if not meta or meta.get("unparseable"):
        return None
    payload = meta.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {}
    reason = payload.get("reason")
    if reason == "sell_settle":
        return "settle"
    if reason:
        return "refund"
    to = str(meta.get("to") or "").lower()
    if treasury_address and to == treasury_address.lower():
        return "settle"
    if to and to == str(row.get("shop_ait_address") or "").lower():
        return "refund"
    return None


def _print_lock(row: dict[str, Any]) -> None:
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
    """Root on the hub host only (decided 14 Oct): the command exists to
    operate on hub's live ledger — env files and /var/lib/aitbc are
    root-owned there, and only hub carries the bridge monitor. The hub
    check reads BLOCKCHAIN_MODE from the loaded env set, so no hostname is
    baked in."""
    if os.geteuid() != 0:
        click.echo("refusing: sell_admin must run as root — the ledger and env files are root-owned")
        return 2
    if os.environ.get("BLOCKCHAIN_MODE") != "hub":
        click.echo("refusing: sell_admin runs on the hub only (BLOCKCHAIN_MODE=hub in the loaded env set)")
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


def _inflight_refusal(db: Any) -> dict[str, Any] | None:
    """The in-flight sweep blocking a manual action, or None — the
    TWO-TABLE union (#5017): both lanes draw escrow nonces from the same
    account, so an exchange settling/refunding row blocks exactly like a
    sell one. This read is the early operator-facing refusal; the atomic
    guard inside the write is the mechanism that closes the race."""
    blocker: dict[str, Any] | None = db.exchange_escrow_inflight_blocker()
    if blocker:
        click.echo(
            f"refusing: {blocker['lane']} sweep already in flight ({blocker['id']} status={blocker['status']}) "
            "— sweep serialization holds across manual actions and across both lanes"
        )
    return blocker


def _load_sell_config(sellmon: Any) -> Any | None:
    """The sell config for chain-touching verbs; refusal printed on failure."""
    try:
        return sellmon._sell_config()
    except ValueError as e:
        click.echo(f"refusing: sell escrow config unusable: {e}")
        return None


def _review_row_or_refuse(db: Any, ait_tx_hash: str) -> dict[str, Any] | None:
    """The row gate shared by confirm-swept and requeue: exists, and is in
    the one operator-gated status. Prints the refusal and returns None."""
    row: dict[str, Any] | None = db.get_sell_lock_by_ait_tx_hash(ait_tx_hash)
    if not row:
        click.echo(f"no sell lock {ait_tx_hash}")
        return None
    _print_lock(row)
    if row["status"] != _OPERATOR_GATED_STATUS:
        click.echo(f"refusing: status={row['status']} is not operator-gated (only {_OPERATOR_GATED_STATUS} resolves here)")
        return None
    return row


async def _match_sealed_outflow(sellmon: Any, cfg: Any, row: dict[str, Any], nonce: int) -> tuple[str, dict[str, Any]] | None:
    """(lane, outflow) for the row's recorded nonce — the monitor's own
    match rule (nonce + recipient + amount + payload.sell_ref). When the
    intent blob is unreadable the sealed outflow's recipient decides the
    lane; both probes still enforce the full rule."""
    lane = _sweep_lane(row, cfg.treasury_address)
    for probe in [lane] if lane else ["settle", "refund"]:
        to_address, amount_units, sell_ref = sellmon._expected_sweep(cfg, row, probe)
        outflow = await sellmon._find_escrow_outflow(cfg, int(nonce), to_address, amount_units, sell_ref)
        if outflow is not None:
            return probe, outflow
    return None


async def _cmd_list(db: Any, args: argparse.Namespace) -> int:
    statuses = tuple(args.status) if args.status else tuple(db._SELL_OPEN_STATUSES)
    rows = db.get_sell_locks_by_status(statuses)
    if not rows:
        click.echo("no sell locks match")
        return 0
    for r in rows:
        click.echo(f"{r['id']}  {r['status']}  {r['amount_ait']} AIT  shop={r['shop_ait_address']}  lock={r['ait_tx_hash']}")
        if r.get("error"):
            click.echo(f"    error: {r['error']}")
    click.echo(f"{len(rows)} row(s)")
    return 0


async def _cmd_inspect(db: Any, sellmon: Any, ait_tx_hash: str) -> int:
    row = db.get_sell_lock_by_ait_tx_hash(ait_tx_hash)
    if not row:
        click.echo(f"no sell lock {ait_tx_hash}")
        return 1
    _print_lock(row)
    if row.get("quote_id"):
        quote = db.get_sell_quote(str(row["quote_id"]))
        if quote:
            click.echo("quote:")
            for key, val in quote.items():
                click.echo(f"  {key}: {val}")
    cfg = _load_sell_config(sellmon)
    if cfg is None:
        return 0
    lane = _sweep_lane(row, cfg.treasury_address)
    if lane:
        click.echo(f"  sweep lane: {lane}")
    try:
        nonce, balance = await sellmon._account_view(cfg.escrow_address)
        click.echo(f"escrow chain view: address={cfg.escrow_address} nonce={nonce} balance={balance} AIT")
    # admin display probe — unavailable prints, never raises
    except Exception as e:  # noqa: BLE001
        click.echo(f"escrow chain view unavailable: {redact_text(str(e))}")
    return 0


async def _verify_confirm_swept(
    sellmon: Any, cfg: Any, row: dict[str, Any], nonce: int, supplied_tx: str
) -> tuple[str, str] | None:
    """Re-verify the row's sealed outflow against the monitor's own match
    rule + the #2891 canonical seal-depth gate, then check --tx equals the
    found hash. Prints the refusal and returns (lane, sealed_hash) or None."""
    matched = await _match_sealed_outflow(sellmon, cfg, row, nonce)
    if matched is None:
        click.echo(
            f"refusing: no sealed escrow outflow at nonce {nonce} matches this row's intent "
            "(recipient + amount + payload.sell_ref all required)"
        )
        return None
    lane, outflow = matched
    # #3345/#2891: the match ran on the depth-0 transfers view — a 'sealed'
    # hit there can still reorg out. The terminal write requires the same
    # canonical seal + seal_depth gate the monitor's resolver applies;
    # anything short of "sealed" refuses (wait → retry later, gone → the
    # match was phantom, requeue is the exit).
    gate = await sellmon._outflow_terminal_gate(cfg.sell_seal_depth, outflow)
    if gate == "wait":
        click.echo("refusing: outflow match is depth-0 — not canonically sealed yet; retry after confirmations")
        return None
    if gate != "sealed":
        click.echo(f"refusing: outflow gate returned {gate!r} — not provably sealed")
        return None
    sealed_hash = str(outflow.get("tx_hash") or outflow.get("hash") or "")
    if sealed_hash.lower() != str(supplied_tx).lower():
        click.echo(
            f"refusing: supplied hash {supplied_tx} does not equal the sealed outflow {sealed_hash} found by the match rule"
        )
        return None
    return lane, sealed_hash


async def _cmd_confirm_swept(db: Any, sellmon: Any, args: argparse.Namespace) -> int:
    ait_tx_hash = args.ait_tx_hash
    row = _review_row_or_refuse(db, ait_tx_hash)
    if row is None:
        return 1
    nonce = row.get("escrow_out_nonce")
    if nonce is None:
        click.echo("refusing: no recorded sweep nonce — the match rule cannot run; use resweep if the intent is dead")
        return 1
    cfg = _load_sell_config(sellmon)
    if cfg is None:
        return 1

    verified = await _verify_confirm_swept(sellmon, cfg, row, nonce, args.tx)
    if verified is None:
        return 1
    lane, sealed_hash = verified

    final_status = _LANE_FINAL_STATUS[lane]
    hash_field = _LANE_HASH_FIELD[lane]
    click.echo(f"verification: sealed {lane} outflow {sealed_hash} at escrow nonce {nonce} — matches intent")
    click.echo(f"planned write: status={final_status} {hash_field}={sealed_hash}")
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to resolve.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    ok = db.update_sell_lock_status(
        ait_tx_hash,
        final_status,
        **{hash_field: sealed_hash},
        error=f"operator:confirm-swept {note}",
        expected_statuses={row["status"]},
        **_audit_fields(args),
    )
    if not ok:
        click.echo("refusing: ledger write touched no row")
        return 1
    click.echo(f"row → {final_status} ({hash_field}={sealed_hash})")
    return 0


async def _cmd_requeue(db: Any, sellmon: Any, args: argparse.Namespace) -> int:
    ait_tx_hash = args.ait_tx_hash
    row = _review_row_or_refuse(db, ait_tx_hash)
    if row is None:
        return 1

    treasury = None
    cfg = _load_sell_config(sellmon)
    if cfg is not None:
        treasury = cfg.treasury_address
    lane = _sweep_lane(row, treasury)
    if lane is None:
        click.echo(
            "refusing: sweep intent blob missing/unreadable — cannot tell which lane the row was in "
            "(settle→settling, refund→refunding). Use resweep --lane … if the intent is dead, "
            "or restore the intent and retry."
        )
        return 1
    if _inflight_refusal(db) is not None:
        return 1

    target = _LANE_REQUEUE_TARGET[lane]
    click.echo(
        f"planned write: status={target} ({lane} lane) — the monitor's resolver re-drives "
        "the stored nonce+blob next poll (re-broadcast at the same nonce; never a fresh sweep)"
    )
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to requeue.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    verdict, blocker = db.update_sell_lock_status_inflight_guarded(
        ait_tx_hash,
        target,
        # Fresh bounded re-broadcast budget for the stored blob — an
        # exhausted counter would bounce the row straight back to
        # needs_review_sweep, making requeue useless for the unlandable-
        # blob case it exists for. Re-broadcasts of the identical blob
        # cannot double-pay (same nonce, chain dedups).
        sweep_rebroadcasts=0,
        # Fresh height baseline too (#3355) — the stored mark belongs to
        # the previous intent's observation window.
        sweep_last_height=0,
        error=f"operator:requeue {note}",
        expected_statuses={row["status"]},
        **_audit_fields(args),
    )
    if verdict == "inflight":
        # #5017: a sweep on either lane entered flight after the read-side
        # check — the guard inside the write is the mechanism that closes
        # the cross-process race; this refusal is its verdict.
        click.echo(
            f"refusing: {blocker['lane']} sweep entered flight ({blocker['id']} status={blocker['status']}) "
            "between check and write — nothing requeued"
        )
        return 1
    if verdict != "ok":
        click.echo("refusing: ledger write touched no row")
        return 1
    click.echo(f"row → {target}; the monitor re-drives the stored sweep intent at its next poll")
    return 0


async def _resweep_absence_proof(sellmon: Any, cfg: Any, row: dict[str, Any]) -> str | None:
    """Refusal text unless the row's recorded sweep intent is provably dead.

    Two live-chain checks (#3346):
    1. sell_ref scan — any non-failed escrow outflow carrying this lock's
       ``payload.sell_ref`` means a sweep paid (or a broadcast could still
       land); the row is not resweep-able.
    2. nonce liveness — a recorded nonce (column, or carried inside a
       parseable blob) the account has not yet consumed means the stored
       blob can still seal; requeue is the exit, not a fresh sweep.
    """
    ait_tx_hash = str(row["ait_tx_hash"])
    # complete history, not the cursor-bounded scan window — a dead-timeline
    # outflow below the window is exactly what this proof must not miss
    txs = await _full_escrow_outflows(sellmon, cfg.escrow_address)
    for tx in txs:
        sender = (tx.get("sender") or tx.get("from") or "").lower()
        if sender != cfg.escrow_address.lower():
            continue
        payload = tx.get("payload") or {}
        if payload.get("sell_ref") != ait_tx_hash:
            continue
        if str(tx.get("status") or "") == "failed":
            continue  # a failed sweep moved no value — does not block
        return (
            f"escrow outflow {tx.get('tx_hash') or tx.get('hash')} carries this lock's sell_ref "
            "— the recorded intent may have landed; resolve with confirm-swept or investigate"
        )
    nonce = row.get("escrow_out_nonce")
    if nonce is None:
        meta = _intent_metadata(row)
        if meta and not meta.get("unparseable"):
            nonce = meta.get("nonce")
    if nonce is not None:
        account_nonce, _balance = await sellmon._account_view(cfg.escrow_address)
        if account_nonce <= int(nonce):
            return (
                f"recorded escrow nonce {nonce} is still unconsumed — the stored sweep blob can still "
                "seal; use requeue so the monitor re-drives the same intent"
            )
    return None


def _resweep_lane(row: dict[str, Any], cfg: Any, requested: str | None) -> str | None:
    """The sweep lane for a resweep — the intent blob's lane, or the
    operator's --lane declaration when the blob is unreadable. Prints the
    refusal and returns None on conflict/indeterminate."""
    lane = _sweep_lane(row, cfg.treasury_address)
    if requested:
        if lane is not None and lane != requested:
            click.echo(f"refusing: --lane {requested} conflicts with the intent blob's lane ({lane})")
            return None
        return requested
    if lane is None:
        click.echo(
            "refusing: sweep lane indeterminate (intent blob missing/unreadable) — "
            "pass --lane settle|refund to declare which leg the fresh sweep should run"
        )
    return lane


def _settle_lane_eth_refusal(row: dict[str, Any], lane: str) -> str | None:
    """#5198: a settle sweep pays treasury for the sale — honest only when
    the ETH leg is recorded. Scan-held rows carry none: accepted here,
    they land at 'released' and stall forever (the auditor's matrix:
    "accepted, then nothing happens"). record-release is the correct
    command for a paid sale, resume-release for a false alarm."""
    if lane != "settle" or row.get("eth_tx_hash") or row.get("release_nonce") is not None:
        return None
    return (
        "settle lane on a row with no recorded ETH leg — a settle pays treasury "
        "for a sale never proven paid. If the ETH was paid use record-release; if it was not, "
        "the refund lane or resume-release are the honest exits"
    )


async def _cmd_resweep(db: Any, sellmon: Any, args: argparse.Namespace) -> int:
    """Exit for needs_review_sweep rows whose recorded intent is dead.

    confirm-swept needs a recorded nonce + a sealed matching outflow;
    requeue needs a parseable intent blob AND a nonce the account already
    consumed (otherwise the stored blob could still seal and a fresh sweep
    would double-pay). Rows missing either — or parked because a foreign
    tx took the nonce — had no exit (#3346). resweep proves absence first:
    no escrow outflow carries the lock's sell_ref, and every recorded
    nonce is consumed. Only then does the row return to a fresh sweep.
    """
    ait_tx_hash = args.ait_tx_hash
    row = _review_row_or_refuse(db, ait_tx_hash)
    if row is None:
        return 1
    cfg = _load_sell_config(sellmon)
    if cfg is None:
        return 1

    lane = _resweep_lane(row, cfg, getattr(args, "lane", None))
    if lane is None:
        return 1
    if _inflight_refusal(db) is not None:
        return 1

    settle_refusal = _settle_lane_eth_refusal(row, lane)
    if settle_refusal is not None:
        click.echo(f"refusing: {settle_refusal}")
        return 1

    # #5014: resweep-to-refund on a row whose ETH already paid double-pays
    # the shop — the target is only honest on positive proof of no send.
    refund_refusal = await _refund_lane_refusal(row, lane, getattr(args, "scan_evidence_checked", False))
    if refund_refusal is not None:
        click.echo(f"refusing: {refund_refusal}")
        return 1

    refusal = await _resweep_absence_proof(sellmon, cfg, row)
    if refusal is not None:
        click.echo(f"refusing: {refusal}")
        return 1

    return _write_resweep(db, row, args, lane)


def _write_resweep(db: Any, row: dict[str, Any], args: argparse.Namespace, lane: str) -> int:
    """Confirm gate + ledger write for resweep — extracted so the command
    body stays inside the complexity budget."""
    target = _RESWEEP_TARGET[lane]
    click.echo(
        f"planned write: status={target} ({lane} lane) — the monitor runs a FRESH sweep at a new "
        "escrow nonce next poll (recorded intent proven absent: no sell_ref outflow, nonce dead)"
    )
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to resweep.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    # #5228: admitted on the operator's scan-evidence attestation, the refund
    # lane carries it durably — otherwise the refund-time scan re-holds the row
    # on the same evidence next pass and the approval accomplishes nothing.
    attestation = "operator_cleared" if lane == "refund" and getattr(args, "scan_evidence_checked", False) else None
    ok = db.update_sell_lock_status(
        str(row["ait_tx_hash"]),
        target,
        sweep_rebroadcasts=0,
        # Fixed marker, not the free-text note: for the refund lane this
        # error becomes the on-chain payload reason — operator prose must
        # not leak into chain data.
        error="operator:resweep",
        first_release_scan=attestation,
        # #5242: the dead envelope leaves the row, exactly as redrive clears
        # it in the exchange lane — the intent was just proven absent (no
        # sell_ref outflow, nonce consumed), and keeping it made the
        # refund-time gate read a contradiction off dead paper forever.
        clear_escrow_intent=True,
        expected_statuses={row["status"]},
        **_audit_fields(args),
    )
    if not ok:
        click.echo("refusing: ledger write touched no row")
        return 1
    click.echo(f"row → {target}; the monitor sweeps fresh at a new nonce on its next poll")
    return 0


def _scan_held_shape_refusal(row: dict[str, Any]) -> str | None:
    """resume-release/record-release fit exactly one shape: the scan-held,
    pre-release park — needs_review_sweep with no recorded ETH leg and no
    sweep intent. Every other shape has its own verb."""
    if row.get("eth_tx_hash") or row.get("release_nonce") is not None:
        return (
            "the row already carries a recorded ETH leg — not a scan-held pre-release row; "
            "the release-outcome gates and the sweep verbs (confirm-swept/requeue/resweep) own it"
        )
    if row.get("escrow_out_nonce") is not None or row.get("escrow_out_tx"):
        return "the row carries a recorded sweep intent — use confirm-swept, requeue or resweep"
    return None


async def _cmd_resume_release(db: Any, sellmon: Any, args: argparse.Namespace) -> int:
    """#5198 wanted exit 1: put a scan-held sale back to normal payment.

    The scan gate parks rows before anything is signed; a false alarm
    otherwise ends as a cancelled sale — no command could resume the
    payment path. The operator checks the scan evidence out of band; this
    command records the attestation durably (first_release_scan =
    'operator_cleared') and returns the row to 'locked', where the
    machine's own gates — deadline, feed freshness, float — decide what
    happens next. The scan gate never scans the row again: the operator's
    attestation replaces the scan for this row.
    """
    ait_tx_hash = args.ait_tx_hash
    row = _review_row_or_refuse(db, ait_tx_hash)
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
        "planned write: status=locked, first_release_scan=operator_cleared — the sale returns to the "
        "normal payment path and the restore scan never scans it again. The machine's own gates "
        "(release deadline, feed freshness, float) still decide: a deadline-passed lock refunds instead."
    )
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to resume the release path.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    ok = db.update_sell_lock_status(
        ait_tx_hash,
        "locked",
        first_release_scan="operator_cleared",
        error="operator:resume-release",
        expected_statuses={row["status"]},
        **_audit_fields(args),
    )
    if not ok:
        click.echo("refusing: ledger write touched no row")
        return 1
    click.echo("row → locked with operator clearance; the machine resumes the normal sale flow next poll")
    return 0


async def _verify_release_payment_on_chain(
    wdm: Any, tx_hash: str, recipient: str, eth_amount: Any
) -> tuple[dict[str, Any] | None, str | None]:
    """(facts, refusal) for the operator-claimed ETH payment — the command
    verifies, never trusts: the tx must be sealed with a success receipt,
    sent by the bridge wallet, to the row's shop ETH address, for exactly
    the recorded amount when the row carries one."""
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
            "the scan's evidence class is bridge-wallet payments; a payment from anywhere else "
            "is not this sale's release"
        )
    if str(tx.get("to") or "").lower() != str(recipient or "").lower():
        return None, f"transaction recipient {tx.get('to')} is not the row's shop ETH address {recipient}"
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
                f"({eth_amount} ETH) — not this sale's payment"
            )
    return tx, None


_FULL_OUTFLOW_SCAN_MAX_PAGES = 200  # 500 rows/page — 100k escrow transfers; generous for a one-shot operator proof


async def _full_escrow_outflows(sellmon: Any, escrow_address: str) -> list[dict[str, Any]]:
    """The escrow's complete sealed transfer history, newest-first paging to
    the empty bottom page.

    The monitor's ``_fetch_transfers_scan`` is cursor-bounded by design — it
    returns only this poll's window, never deep history — so a proof of
    absence built on it is unsound for exactly the old dead-timeline rows
    these operator commands exist for. This walk is complete or nothing: a
    cap-hit raises rather than silently truncating the evidence base.
    """
    rows: list[dict[str, Any]] = []
    before_id: int | None = None
    for _ in range(_FULL_OUTFLOW_SCAN_MAX_PAGES):
        page = await sellmon._fetch_transfers_page(escrow_address, limit=sellmon._ESCROW_TX_PAGE_SIZE, before_id=before_id)
        if not page:
            return rows
        rows.extend(page)
        before_id = sellmon._escrow_page_min_id(page)  # raises fail-closed on id-less pages
    raise RuntimeError(
        f"escrow transfer history exceeds {_FULL_OUTFLOW_SCAN_MAX_PAGES} pages — the scan is truncated "
        "and proves nothing; investigate the history size before proceeding"
    )


async def _classify_sealed_outflows(
    sellmon: Any, escrow_address: str, row: dict[str, Any], treasury: str
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """(lane, outflow, refusal) — every sealed escrow outflow carrying this
    lock's sell_ref, classified. Exactly one match closes in its lane;
    none means the AIT leg never ran; anything else is an inconsistent
    chain state the command must not improvise on."""
    ait_tx_hash = str(row["ait_tx_hash"])
    try:
        txs = await _full_escrow_outflows(sellmon, escrow_address)
    # scan containment — an unreadable or truncated scan proves nothing either way
    except Exception as exc:  # noqa: BLE001
        return None, None, f"the escrow outflow scan is unreachable or incomplete ({exc}) — cannot prove the AIT leg's state"
    matches = []
    for tx in txs:
        sender = (tx.get("sender") or tx.get("from") or "").lower()
        if sender != escrow_address.lower():
            continue
        payload = tx.get("payload") or {}
        if payload.get("sell_ref") != ait_tx_hash:
            continue
        if str(tx.get("status") or "") == "failed":
            continue  # a failed outflow moved no value
        matches.append(tx)
    if not matches:
        return None, None, None
    if len(matches) > 1:
        hashes = ", ".join(str(m.get("tx_hash") or m.get("hash")) for m in matches)
        return (
            None,
            None,
            f"multiple sealed outflows carry this lock's sell_ref ({hashes}) — inconsistent chain state; escalate",
        )
    outflow = matches[0]
    recipient = str(outflow.get("recipient") or outflow.get("to") or "").lower()
    if recipient == str(treasury).lower():
        return "settle", outflow, None
    if recipient == str(row.get("shop_ait_address") or "").lower():
        return "refund", outflow, None
    return (
        None,
        None,
        (
            f"the sealed outflow carrying this lock's sell_ref pays {outflow.get('recipient')} — "
            "neither treasury nor the shop: inconsistent chain state; escalate"
        ),
    )


async def _cmd_record_release(db: Any, sellmon: Any, args: argparse.Namespace) -> int:
    """#5198 wanted exit 2: record the chain-checked ETH payment, after
    which the AIT settles or the row closes.

    The scan-held row carries no proof the dead timeline's payment
    happened. The operator finds the payment (the scan evidence names a
    candidate hash); this command re-verifies it on chain — sealed,
    success receipt, bridge-wallet sender, the row's recipient and amount
    — then reads the escrow chain for the AIT leg:

    * settle outflow already sealed → the sale is fully finished: close
      'settled' with both real hashes (the auditor's defect 4 case).
    * refund outflow sealed → the dead timeline already returned the AIT:
      close 'refunded' as chain truth.
    * nothing sealed → write 'released' with the ETH facts: the machine's
      own outcome verify now answers 'sent' and drives the settle sweep
      (the auditor's defect 3 case — what resweep --lane settle could
      never do).
    """
    from . import bridge_withdraw_monitor as wdm  # deferred — circular with the monitor

    ait_tx_hash = args.ait_tx_hash
    row = _review_row_or_refuse(db, ait_tx_hash)
    if row is None:
        return 1
    refusal = _scan_held_shape_refusal(row)
    if refusal is not None:
        click.echo(f"refusing: {refusal}")
        return 1
    cfg = _load_sell_config(sellmon)
    if cfg is None:
        return 1

    tx, refusal = await _verify_release_payment_on_chain(
        wdm, str(args.tx), str(row.get("shop_eth_address") or ""), row.get("eth_amount")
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

    lane, outflow, refusal = await _classify_sealed_outflows(sellmon, cfg.escrow_address, row, cfg.treasury_address)
    if refusal is not None:
        click.echo(f"refusing: {refusal}")
        return 1
    if lane is not None and outflow is not None:
        sealed_hash = str(outflow.get("tx_hash") or outflow.get("hash") or "")
        target = "settled" if lane == "settle" else "refunded"
        hash_field = "settle_tx_hash" if lane == "settle" else "refund_tx_hash"
        click.echo(
            f"planned write: status={target} — the {lane} outflow {sealed_hash} is already sealed on chain; "
            f"the row closes with eth_tx_hash={args.tx} {hash_field}={sealed_hash}"
        )
    else:
        target = "released"
        hash_field = ""
        click.echo(
            f"planned write: status=released with eth_tx_hash={args.tx} release_nonce={nonce} — no AIT-leg "
            "outflow is sealed, so the machine's own outcome verify now answers 'sent' and the settle "
            "sweep pays the treasury next poll"
        )
    return _write_recorded_release(db, row, args, target, hash_field, outflow, nonce)


def _write_recorded_release(
    db: Any,
    row: dict[str, Any],
    args: argparse.Namespace,
    target: str,
    hash_field: str,
    outflow: dict[str, Any] | None,
    nonce: int,
) -> int:
    """Confirm gate + ledger write for record-release — extracted so the
    command body stays inside the complexity budget."""
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to record the release.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    fields: dict[str, Any] = {
        "eth_tx_hash": str(args.tx),
        "release_nonce": nonce,
        "error": "operator:record-release",
    }
    if hash_field and outflow is not None:
        fields[hash_field] = str(outflow.get("tx_hash") or outflow.get("hash") or "")
    ok = db.update_sell_lock_status(
        str(row["ait_tx_hash"]),
        target,
        expected_statuses={row["status"]},
        **fields,
        **_audit_fields(args),
    )
    if not ok:
        click.echo("refusing: ledger write touched no row")
        return 1
    if target == "released":
        click.echo("row → released with the payment recorded; the machine settles the AIT leg on its next poll")
    else:
        click.echo(f"row → {target} — both legs recorded as chain truth; the sale is closed")
    return 0


async def _cmd_write_off(db: Any, args: argparse.Namespace) -> int:
    ait_tx_hash = args.ait_tx_hash
    row = db.get_sell_lock_by_ait_tx_hash(ait_tx_hash)
    if not row:
        click.echo(f"no sell lock {ait_tx_hash}")
        return 1
    _print_lock(row)
    if row["status"] not in db._SELL_OPEN_STATUSES:
        click.echo(f"refusing: status={row['status']} is already terminal")
        return 1
    if row["status"] not in _WRITE_OFF_STATUSES:
        click.echo(
            f"refusing: status={row['status']} is past the release decision — "
            "write-off abandons pre-release rows only; resolve the open leg "
            "(confirm-swept / requeue / resweep / sweep-now) or let the monitor decide"
        )
        return 1

    click.echo(f"planned write: status=written_off reason={args.reason}")
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to write off.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    ok = db.update_sell_lock_status(
        ait_tx_hash,
        "written_off",
        error=f"operator:write-off {args.reason}",
        expected_statuses={row["status"]},
        **_audit_fields(args),
    )
    if not ok:
        click.echo("refusing: ledger write touched no row")
        return 1
    click.echo("row → written_off (terminal; the monitor will never touch it again)")
    return 0


async def _cmd_revive(db: Any, sellmon: Any, args: argparse.Namespace) -> int:
    """Re-drive a 'reorged'/'below_fee' row — the only exit for the two
    machine-terminal statuses (#3347).

    'reorged' is written when the inbound lock leaves the canonical view
    (now only after repeated absence, #3347) or seals failed; 'below_fee'
    parks a refund whose amount cannot cover the sweep fee. Neither is on
    any worklist, so escrowed AIT — or an already-released ETH leg — has
    no owner. revive returns the row to a monitor status, but ONLY after
    the inbound lock re-proves canonically sealed 'confirmed': a
    genuinely absent lock has nothing to re-drive and refuses.
    """
    ait_tx_hash = args.ait_tx_hash
    row = db.get_sell_lock_by_ait_tx_hash(ait_tx_hash)
    if not row:
        click.echo(f"no sell lock {ait_tx_hash}")
        return 1
    _print_lock(row)
    if row["status"] not in _REVIVE_SOURCES:
        click.echo(f"refusing: status={row['status']} — revive only accepts {list(_REVIVE_SOURCES)}")
        return 1
    target = args.to
    target_refusal = await _revive_target_refusal(row, target, getattr(args, "scan_evidence_checked", False))
    if target_refusal is not None:
        click.echo(f"refusing: {target_refusal}")
        return 1
    cfg = _load_sell_config(sellmon)
    if cfg is None:
        return 1
    state, _canonical = await sellmon._check_inbound_lock(row)
    if state != "ok":
        click.echo(f"refusing: inbound lock is not canonically sealed ({state}) — nothing to re-drive")
        return 1
    if _inflight_refusal(db) is not None:
        return 1

    click.echo(f"planned write: status={target} — the monitor re-drives the {target} lane next poll")
    if not args.confirm:
        click.echo("dry-run: no write. Re-run with --confirm --note '…' to revive.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2
    # #5228: same durable-attestation rule as resweep — a refund-direction
    # revive admitted on --scan-evidence-checked carries it on the row.
    attestation = "operator_cleared" if target == "refund_pending" and getattr(args, "scan_evidence_checked", False) else None
    ok = db.update_sell_lock_status(
        ait_tx_hash,
        target,
        sweep_rebroadcasts=0,
        # Fixed marker, not the free-text note: a refund_pending target
        # makes this error the on-chain payload reason.
        error="operator:revive",
        first_release_scan=attestation,
        expected_statuses={row["status"]},
        **_audit_fields(args),
    )
    if not ok:
        click.echo("refusing: ledger write touched no row")
        return 1
    click.echo(f"row → {target}; the monitor re-drives it on its next poll")
    return 0


def _sweep_plan(sellmon: Any, cfg: Any, row: dict[str, Any]) -> tuple[str, str, str, str, Decimal]:
    """(to_address, reason, intent_status, fee_park_status, required) for a
    queued_fee_* row — the same values the monitor's own wrappers pass."""
    lane = "settle" if row["status"] == "queued_fee_settle" else "refund"
    to_address, _units, _ref = sellmon._expected_sweep(cfg, row, lane)
    if row["status"] == "below_fee":
        reason = "below_fee_refund"
    else:
        reason = "sell_settle" if lane == "settle" else sellmon._parked_refund_reason(row)
    intent_status = "settling" if lane == "settle" else "refunding"
    required = Decimal(str(row["amount_ait"])) + sellmon._sweep_fee_ait()
    return to_address, reason, intent_status, str(row["status"]), required


async def _cmd_sweep_now(db: Any, sellmon: Any, args: argparse.Namespace) -> int:
    ait_tx_hash = args.ait_tx_hash
    row = db.get_sell_lock_by_ait_tx_hash(ait_tx_hash)
    if not row:
        click.echo(f"no sell lock {ait_tx_hash}")
        return 1
    _print_lock(row)
    if row["status"] not in _SWEEP_NOW_STATUSES:
        click.echo(f"refusing: status={row['status']} — sweep-now only accelerates {list(_SWEEP_NOW_STATUSES)}")
        return 1
    if _inflight_refusal(db) is not None:
        return 1
    cfg = _load_sell_config(sellmon)
    if cfg is None:
        return 1
    key_error = sellmon._validate_escrow_key(cfg)
    if key_error:
        click.echo(f"refusing: {key_error} — a manual sweep can only sign where the escrow key is configured")
        return 1

    to_address, reason, intent_status, fee_park_status, required = _sweep_plan(sellmon, cfg, row)
    click.echo(f"planned sweep: {row['amount_ait']} AIT -> {to_address} (reason={reason}), float needed {required} AIT")
    try:
        _nonce, balance = await sellmon._account_view(cfg.escrow_address)
        click.echo(f"escrow balance: {balance} AIT ({'sufficient' if balance >= required else 'SHORT — would re-park'})")
    # admin display probe — unreadable balance prints, never raises
    except Exception as e:  # noqa: BLE001
        click.echo(f"escrow balance unreadable: {redact_text(str(e))}")
    if not args.confirm:
        click.echo("dry-run: no write, no send. Re-run with --confirm --note '…' to sweep now.")
        return 0
    note = _require_note(args)
    if note is None:
        return 2

    # Audit the operator action first; the sweep's own status write then
    # carries the lane change (its error write re-parks or persists intent).
    # CAS on the status just read (#1918): if the monitor moved the row
    # since, the audit stamp must not land on a state it never saw.
    db.update_sell_lock_status(ait_tx_hash, row["status"], expected_statuses={row["status"]}, **_audit_fields(args))

    outcome = await sellmon._escrow_sweep(cfg, row, to_address, reason, intent_status, fee_park_status)
    return _sweep_outcome_rc(outcome, intent_status, fee_park_status)


def _sweep_outcome_rc(outcome: str, intent_status: str, fee_park_status: str) -> int:
    if outcome == "sent":
        click.echo(f"sweep broadcast — row is '{intent_status}' until the outflow seals")
        return 0
    if outcome == "fee_parked":
        click.echo(f"sweep re-parked — escrow float still short (see {fee_park_status} row error)")
        return 1
    if outcome == "deferred":
        click.echo("sweep deferred — another sweep entered flight between checks; nothing sent")
        return 1
    click.echo(f"unexpected sweep outcome {outcome!r}")
    return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sell_admin",
        description="Operator commands for escrowed AIT->ETH sell locks (see module docstring).",
    )
    parser.add_argument(
        "--env-file",
        action="append",
        default=None,
        help="EnvironmentFile to load (repeatable; default: the aitbc-wallet unit's set)",
    )
    parser.add_argument("--db", default=None, help="bridge sqlite path (default: the service's DB_PATH)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="sell lane enablement + non-secret config (read-only)")

    p_list = sub.add_parser("list", help="list sell locks (default: all open statuses)")
    p_list.add_argument("--status", action="append", default=None, help="status filter (repeatable)")

    p_inspect = sub.add_parser("inspect", help="full row + quote + intent metadata + escrow chain view")
    p_inspect.add_argument("ait_tx_hash")

    p_confirm = sub.add_parser(
        "confirm-swept", help="resolve needs_review_sweep after re-verifying the sealed outflow (dry-run default)"
    )
    p_confirm.add_argument("ait_tx_hash")
    p_confirm.add_argument("--tx", required=True, help="the sealed escrow outflow tx hash — verified on-chain")
    p_confirm.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_confirm.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_confirm.add_argument("--confirm", action="store_true", help="perform the status write")

    p_requeue = sub.add_parser("requeue", help="return a needs_review_sweep row to its sweep lane (dry-run default)")
    p_requeue.add_argument("ait_tx_hash")
    p_requeue.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_requeue.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_requeue.add_argument("--confirm", action="store_true", help="perform the status write")

    p_resweep = sub.add_parser(
        "resweep",
        help="needs_review_sweep exit for dead intents: prove absence, then fresh sweep at a new nonce (dry-run default)",
    )
    p_resweep.add_argument("ait_tx_hash")
    p_resweep.add_argument(
        "--lane",
        choices=["settle", "refund"],
        default=None,
        help="declare the sweep lane when the intent blob is missing/unreadable",
    )
    p_resweep.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_resweep.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_resweep.add_argument("--confirm", action="store_true", help="perform the status write")
    p_resweep.add_argument(
        "--scan-evidence-checked",
        action="store_true",
        help="attest the restore-scan evidence on this row was re-checked on chain and is not a real payment "
        "(the refund lane refuses without it while scan evidence marks the row)",
    )

    p_off = sub.add_parser("write-off", help="terminal abandon of a sell lock (dry-run default)")
    p_off.add_argument("ait_tx_hash")
    p_off.add_argument("--reason", required=True, help="abandon reason — recorded in the row's error field")
    p_off.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_off.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_off.add_argument("--confirm", action="store_true", help="perform the status write")

    p_revive = sub.add_parser(
        "revive",
        help="reorged/below_fee only: re-drive a machine-terminal row once the inbound lock re-proves sealed (dry-run default)",
    )
    p_revive.add_argument("ait_tx_hash")
    p_revive.add_argument(
        "--to",
        required=True,
        choices=["locked", "released", "refund_pending"],
        help="monitor status to re-drive into",
    )
    p_revive.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_revive.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_revive.add_argument("--confirm", action="store_true", help="perform the status write")
    p_revive.add_argument(
        "--scan-evidence-checked",
        action="store_true",
        help="attest the restore-scan evidence on this row was re-checked on chain and is not a real payment",
    )

    p_resume = sub.add_parser(
        "resume-release",
        help="scan-held rows only: return the sale to the normal payment path after the operator checked "
        "the scan evidence (dry-run default)",
    )
    p_resume.add_argument("ait_tx_hash")
    p_resume.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_resume.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_resume.add_argument("--confirm", action="store_true", help="perform the status write")

    p_record = sub.add_parser(
        "record-release",
        help="scan-held rows only: record the chain-verified ETH payment — the AIT settles or the row "
        "closes as chain truth (dry-run default)",
    )
    p_record.add_argument("ait_tx_hash")
    p_record.add_argument("--tx", required=True, help="the ETH payment tx hash — re-verified on chain")
    p_record.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_record.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_record.add_argument("--confirm", action="store_true", help="perform the status write")

    p_sweep = sub.add_parser("sweep-now", help="queued_fee_* only: run the monitor's own _escrow_sweep once (dry-run default)")
    p_sweep.add_argument("ait_tx_hash")
    p_sweep.add_argument("--note", default=None, help="written justification — mandatory with --confirm")
    p_sweep.add_argument("--operator", default=None, help="recorded operator name (default: current user)")
    p_sweep.add_argument("--confirm", action="store_true", help="actually run the sweep attempt")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    _load_env_files(args.env_file or _DEFAULT_ENV_FILES)
    if _host_gates():
        return 2

    from . import bridge_db as db
    from . import bridge_withdraw_monitor as wdm
    from . import sell_escrow_monitor as sellmon

    _sync_wdm_env(wdm)
    if args.command == "status":
        # Env-only: the sell lane's config is readable even where no ledger
        # exists yet — exactly the state this verb exists to show.
        click.echo(json.dumps(sellmon.sell_status_document(), indent=2, default=str))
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
    db.init_db()

    handlers = {
        "list": lambda: _cmd_list(db, args),
        "inspect": lambda: _cmd_inspect(db, sellmon, args.ait_tx_hash),
        "confirm-swept": lambda: _cmd_confirm_swept(db, sellmon, args),
        "requeue": lambda: _cmd_requeue(db, sellmon, args),
        "resweep": lambda: _cmd_resweep(db, sellmon, args),
        "resume-release": lambda: _cmd_resume_release(db, sellmon, args),
        "record-release": lambda: _cmd_record_release(db, sellmon, args),
        "write-off": lambda: _cmd_write_off(db, args),
        "revive": lambda: _cmd_revive(db, sellmon, args),
        "sweep-now": lambda: _cmd_sweep_now(db, sellmon, args),
    }
    handler = handlers.get(args.command)
    if handler is None:
        return 2
    return asyncio.run(handler())


if __name__ == "__main__":
    sys.exit(main())
