"""Coin-request grant flow for the agent WebSocket stream (#1860 Phase 6 split).

Pure-move split of the REQUEST_COINS section of ``agent_stream.py``: the
coin-request ledger helpers (``_agent_db_conn`` and friends), the
budget-gated claim path, the approval-strategy repeat path, and
``request_coins_handler`` itself now live here. ``agent_stream.py``
re-exports every name moved here, so ``agent_stream.<name>`` — including
the private helpers the coin-grant tests drive — is unchanged.

Patch-sensitive reads are routed through the ``agent_stream`` module
object (``_agent_stream.``) exactly like the state-transition mixins do,
so ``monkeypatch.setattr(agent_stream, ...)`` on ``TransactionService``,
``_submit_transaction``, ``_record_pending_coin_request``,
``_has_received_initial_coins`` and ``_get_approval_strategy`` keeps
working. ``logger`` and ``_OPS_ERRORS`` are imported from ``agent_stream``
so log records and the expected-failure tuple stay identical.

Import ``agent_app.websocket.agent_stream`` first (it wires these names
into its namespace); this module is not meant to be imported directly.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from fastapi import WebSocket

from aitbc.constants import BLOCKCHAIN_RPC_URL
from aitbc.crypto.transaction_service import FAUCET_SIGNER_LOCK
from aitbc.utils.units import ait_to_units, format_ait

from . import agent_stream as _agent_stream
from .agent_stream import _OPS_ERRORS, ConnectionManager, logger

# ── Coin transfer constants ──────────────────────────────────
INITIAL_COIN_AMOUNT = ait_to_units(3)  # AIT granted automatically on first request per node (3 AIT)


def _sqlite_ts(dt: datetime) -> str:
    """Timestamp encoding matching the ORM's sqlite DATETIME storage
    ('YYYY-MM-DD HH:MM:SS.ffffff'). The raw-SQL writer used to emit
    ``isoformat()`` ('T' separator), which sorted differently under TEXT
    comparison and made each budget gate ignore half the ledger (#3403).
    """
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")


_TIMESTAMP_MIGRATION_DONE = False


def _has_received_initial_coins(sender: str, wallet_address: str) -> bool | None:
    """Check whether this destination — or this agent — has already received initial coins.

    Keyed on the destination as well as the sender (V23-67). `sender` is a self-declared
    string on an inbound message and nothing ties it to an identity, so keying on it alone
    meant a caller could take a second automatic grant to the same wallet by renaming itself.
    This path matters more than the registration one: it signs and submits on the spot, so a
    bypass here is a payout rather than a row waiting for an operator.

    Returns ``None`` when the ledger cannot be read at all (#1082) — an
    unanswerable lookup must park the request, not wave it through.

    Approved rows count whether or not they carry a transaction hash — but
    only while unexpired or paid (#4224): the probe now runs the shared
    ``prior_grant_probe_sql`` so an approved row that expired unpaid stops
    counting here exactly as it does in ``/register``'s ``has_prior_grant``.
    """
    conn = _agent_db_conn()
    if conn is None:
        return None
    try:
        from ..services.coin_request_policy import address_spellings, prior_grant_probe_sql

        spellings = address_spellings(wallet_address)
        now_iso = datetime.now(UTC).replace(tzinfo=None).isoformat()
        cursor = conn.execute(
            prior_grant_probe_sql(len(spellings)),  # static SQL shape, param tuple
            (now_iso, sender, *spellings, sender, *spellings),
        )
        found = cursor.fetchone() is not None
        conn.close()
        return found
    except _OPS_ERRORS as e:
        logger.warning("Could not query coin_requests DB: %s", e)
        return None


def _submit_transaction(transaction: dict[str, Any]) -> dict[str, Any]:
    """Submit a signed transaction to the blockchain RPC.

    Always returns a dict carrying ``_outcome`` (#3402):

    - ``"ok"`` — the node admitted the tx (``success: true`` + hash).
    - ``"rejected"`` — a DEFINITE refusal: HTTP 4xx or an explicit
      ``success: false`` body. Nothing was admitted; marking the claim
      FAILED is safe.
    - ``"ambiguous"`` — timeout, connection error, 5xx or an unparseable
      response. The node may already have admitted the tx to its mempool
      (admission can take seconds behind the peer-fanout wait), so the
      caller must keep the claim for reconciliation instead of marking it
      FAILED — a FAILED row drops out of the prior-grant and budget probes
      and the next REQUEST_COINS pays again.
    """
    rpc_url = os.getenv("BLOCKCHAIN_RPC_URL", BLOCKCHAIN_RPC_URL)
    # lazy rebind keeps sys.modules stubs working in tests
    import httpx  # noqa: F811

    # Ensure chain_id is present in the transaction body
    if "chain_id" not in transaction or not transaction.get("chain_id"):
        transaction["chain_id"] = os.getenv("CHAIN_ID", "")

    try:
        resp = httpx.post(f"{rpc_url}/rpc/transaction", json=transaction, timeout=10)
    except _OPS_ERRORS as e:
        logger.error("Failed to submit transaction: %s", e)
        return {"success": False, "_outcome": "ambiguous", "error": str(e)}

    status_code = getattr(resp, "status_code", 0)
    if isinstance(status_code, int) and status_code >= 500:
        logger.error("Transaction submit returned HTTP %s — outcome unknown", status_code)
        return {"success": False, "_outcome": "ambiguous", "error": f"HTTP {status_code}"}
    try:
        resp.raise_for_status()
    except _OPS_ERRORS as e:
        logger.error("Transaction rejected by node: %s", e)
        return {"success": False, "_outcome": "rejected", "error": str(e)}
    try:
        result = resp.json()
    except _OPS_ERRORS as e:
        logger.error("Unparseable transaction submit response: %s", e)
        return {"success": False, "_outcome": "ambiguous", "error": str(e)}
    if not isinstance(result, dict):
        return {"success": False, "_outcome": "ambiguous", "error": "non-dict response"}
    logger.info("Transaction submitted: %s", result)
    result = dict(result)
    result["_outcome"] = "ok" if result.get("success") else "rejected"
    return cast(dict[str, Any], result)


# The agent DB and the SQLAlchemy ``CoinRequest`` table are the SAME sqlite file and the
# SAME ``coin_requests`` table (``aitbc.db.agent_db.get_db_path`` resolves the identical
# AGENT_DB_PATH/HERMES_DB_PATH env vars). This raw writer therefore has to produce rows the
# ORM can read and a table the ORM can write: the schema below carries every column
# ``aitbc.models.coin_request.CoinRequest`` declares, and ``_ensure_agent_db_columns``
# upgrades databases where this narrower schema was created first (#1604 — a raw-created
# table missing ``rejection_reason``/``signed_transaction`` made every ORM INSERT fail with
# "no such column"). Status strings match the ORM's stored enum names ('APPROVED',
# 'PENDING', 'FAILED'), which is what lets ``has_prior_grant`` and the rolling budgets in
# ``coin_request_policy`` see WS-granted rows without a second store (#1542).
_AGENT_DB_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS coin_requests (id TEXT, sender TEXT, recipient TEXT, amount INTEGER, "
    "wallet_address TEXT, status TEXT, approval_mode TEXT, approved_by TEXT, approved_at TEXT, "
    "created_at TEXT, expires_at TEXT, transaction_hash TEXT, audit_log TEXT, "
    "rejection_reason TEXT, signed_transaction TEXT, executed_at TEXT, sender_proven INTEGER)"
)

# Columns the ORM model declares that the historical raw schema lacked. Only nullable
# columns may be ALTER-added; anything else missing means the file is not a coin-request
# ledger at all and the caller's park-on-unreadable path takes over.
_AGENT_DB_COMPAT_COLUMNS = {
    "rejection_reason": "TEXT",
    "signed_transaction": "TEXT",
    "executed_at": "TEXT",
    "sender_proven": "INTEGER",
}

# #1658: bounded retries for the fresh-file first-open lock race — 10 attempts
# with 50–500 ms linear backoff covers the schema-create window without
# stalling a genuinely broken store for long.
_AGENT_DB_OPEN_ATTEMPTS = 10


def _ensure_agent_db_columns(conn: sqlite3.Connection) -> None:
    """Bring a pre-existing ``coin_requests`` table up to the ORM column set.

    Idempotent: PRAGMA table_info + ALTER TABLE ADD COLUMN only for columns still
    missing, so every process start and every grant is a no-op once converged.
    """
    try:
        existing = {row[1] for row in conn.execute("PRAGMA table_info(coin_requests)")}
    except sqlite3.Error as e:
        logger.warning("Could not inspect coin_requests schema: %s", e)
        return
    for name, decl in _AGENT_DB_COMPAT_COLUMNS.items():
        if name not in existing:
            # identifiers come from the static _AGENT_DB_COMPAT_COLUMNS map
            try:
                conn.execute(f"ALTER TABLE coin_requests ADD COLUMN {name} {decl}")
            except sqlite3.OperationalError as e:
                # Concurrent openers race the same ALTER: the loser sees
                # 'duplicate column name' even though the column now exists —
                # that is convergence, not failure (#v11 item 9). Any other
                # operational error still propagates to the open retry loop.
                if "duplicate column" not in str(e).lower():
                    raise
            else:
                logger.info("Added missing column %s to agent coin_requests ledger", name)


def _agent_db_conn() -> sqlite3.Connection | None:
    """Open the agent coin-request DB, creating the table on a fresh node.

    Returns ``None`` when the store exists but cannot be opened or written —
    the callers then park instead of paying blind (#1082). The connection is in
    autocommit mode (``isolation_level=None``) so the first-grant claim path can
    take an explicit ``BEGIN IMMEDIATE`` write lock around its check-and-insert.
    """
    db_path = os.getenv("AGENT_DB_PATH", os.getenv("HERMES_DB_PATH", "/var/lib/aitbc/data/agent_coin_requests.db"))
    last_error: Exception | None = None
    # #1658: N workers opening a FRESH file race the journal_mode/CREATE TABLE
    # first writes; busy_timeout does not cover that schema-lock window, so a
    # legitimate first grant used to fail closed with 'database is locked'.
    # Retry the whole open briefly before declaring the ledger unwritable.
    for attempt in range(_AGENT_DB_OPEN_ATTEMPTS):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
            # #1560: WAL + busy_timeout on the coin-request ledger.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute(_AGENT_DB_SCHEMA)
            _ensure_agent_db_columns(conn)
            global _TIMESTAMP_MIGRATION_DONE
            if not _TIMESTAMP_MIGRATION_DONE:
                # #3403: rewrite legacy 'T'-separator timestamp rows once per
                # process so stored encodings converge (idempotent UPDATE).
                try:
                    from aitbc.db.agent_db import NORMALIZE_COIN_REQUEST_TIMESTAMPS_SQL

                    conn.execute(NORMALIZE_COIN_REQUEST_TIMESTAMPS_SQL)
                except _OPS_ERRORS as mig_err:
                    logger.debug("coin-request timestamp normalization skipped: %s", mig_err)
                _TIMESTAMP_MIGRATION_DONE = True
            return conn
        except _OPS_ERRORS as e:
            last_error = e
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            locked = isinstance(e, sqlite3.OperationalError) and "locked" in str(e).lower()
            if not locked or attempt + 1 >= _AGENT_DB_OPEN_ATTEMPTS:
                break
            time.sleep(0.05 * (attempt + 1))
    logger.warning("Could not open coin-request ledger %s: %s", db_path, last_error)
    return None


def _claim_budget_gate(conn, amount: int, hour_since: str, day_since: str) -> str | None:
    """Rolling hourly/daily auto-grant budget check inside the claim's
    BEGIN IMMEDIATE transaction.

    Emits the ``coin_request_auto_granted_window`` gauges and
    ``coin_request_auto_budget_trips_total`` counters the alerting watches.
    Returns a human-readable deny reason, or ``None`` when the grant fits.
    """
    from ..monitoring.prometheus_metrics import metrics_registry
    from ..services import coin_request_policy as policy

    # #4223: count the SAME rows the HTTP policy budgets count — the shared
    # AUTO_GRANTED_SPEND_SQL, so this gate cannot drift from
    # coin_request_policy._auto_granted_since again. Params follow the SQL:
    # the bound fee multiplier first (#5170), then the time slots.
    now_iso = datetime.now(UTC).replace(tzinfo=None).isoformat()

    def _spent(since_iso: str) -> int:
        row = conn.execute(
            policy.AUTO_GRANTED_SPEND_SQL,  # static SQL, param tuple
            (int(policy.DEFAULT_TX_FEE_UNITS), since_iso, now_iso),
        ).fetchone()
        return int(row[0] or 0)

    hour_spent = _spent(hour_since)
    day_spent = _spent(day_since)
    gauge = metrics_registry.gauge(
        "coin_request_auto_granted_window", "Automatic coin grants in the rolling window", ["window"]
    )
    gauge.set(float(hour_spent), window="hourly")
    gauge.set(float(day_spent), window="daily")

    for window, spent, budget, label in (
        ("hourly", hour_spent, policy.auto_budget_per_hour(), "hourly"),
        ("daily", day_spent, policy.auto_budget_per_day(), "daily"),
    ):
        if spent + amount > budget:
            metrics_registry.counter(
                "coin_request_auto_budget_trips_total",
                "Requests parked by an exhausted automatic budget",
                ["window"],
            ).inc(window=window)
            logger.warning(
                "WS coin-request %s budget exceeded: %s + %s > %s — parked for review",
                label,
                spent,
                amount,
                budget,
            )
            return f"the automatic {label} budget is exhausted"
    return None


def _budgeted_claim_coin_request(
    sender: str, amount: int, wallet_address: str, *, first_grant: bool = False
) -> tuple[str | None, str, str | None]:
    """Atomically check the rolling auto-grant budgets AND insert the claim row.

    The pre-#1658 design ran the budget check and the claim insert as two
    separate transactions on separate connections: two concurrent grants
    could both read the same ``spent`` total, both pass the budget check,
    and both pay — the hourly/daily budget overshot by the loser (#1658
    sibling residual). ``BEGIN IMMEDIATE`` here covers the SUM reads and
    the INSERT in one write-locked step, so SQLite serializes the
    check-and-claim across every connection and worker, exactly like the
    first-grant prior-grant probe already did.

    Returns ``(request_id, outcome, reason)``:

    - ``("auto-...", "claimed", None)`` — claim committed; caller may pay.
    - ``(None, "budget", "<reason>")`` — a rolling budget would be exceeded;
      nothing was written.
    - ``(None, "prior_grant", None)`` — ``first_grant`` only: an APPROVED row
      for this sender/wallet already exists.
    - ``(None, "unavailable", None)`` — the ledger could not be opened or
      written; the caller must NOT pay.
    """
    conn = _agent_db_conn()
    if conn is None:
        return None, "unavailable", None
    try:
        from datetime import UTC, datetime, timedelta

        from ..services import coin_request_policy as policy

        now = datetime.now(UTC).replace(tzinfo=None)
        hour_since = (now - timedelta(hours=1)).isoformat()
        day_since = (now - timedelta(hours=24)).isoformat()
        request_id = f"auto-{sender}-{uuid4().hex[:12]}"
        insert_sql = (
            "INSERT INTO coin_requests (id, sender, recipient, amount, wallet_address, status, "
            "approval_mode, approved_by, approved_at, created_at, expires_at, transaction_hash, audit_log, executed_at, sender_proven) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        insert_params = (
            request_id,
            sender,
            os.getenv("AGENT_ID", os.getenv("HERMES_AGENT_ID", "hub-coordinator")),
            amount,
            wallet_address,
            "APPROVED",
            "automatic",
            "request_coins_handler",
            _sqlite_ts(now),
            _sqlite_ts(now),
            _sqlite_ts(now + timedelta(hours=24)),
            f"claiming:{now.isoformat()}",
            json.dumps({"action": "initial_coin_grant", "auto_approved": True}),
            # #5170: the claim lands in the INSERT — money is committed from
            # this moment, and the budget windows count payments by it.
            _sqlite_ts(now),
            # #5253: the claim path is reached only after the wallet-proof
            # gate in ``_first_coin_request`` — a claim row is therefore
            # always written for a caller that proved the receiving wallet,
            # so the prior-grant probe reads it with strong attribution.
            1,
        )

        # BEGIN IMMEDIATE takes the sqlite write lock up front, so the budget
        # SUMs, the optional prior-grant probe and the INSERT are one atomic
        # step against every other connection — including other uvicorn
        # workers on the same host sharing this file.
        conn.execute("BEGIN IMMEDIATE")
        try:
            budget_reason = _claim_budget_gate(conn, amount, hour_since, day_since)
            if budget_reason is not None:
                conn.execute("ROLLBACK")
                conn.close()
                return None, "budget", budget_reason

            if first_grant:
                # The prior-grant EXISTS probe — inside the same write lock
                # as the budget reads, so a loser of the race cannot slip a
                # grant between check and insert.
                spellings = policy.address_spellings(wallet_address)
                # #4224: the same shared prior-grant probe /register uses —
                # approved AND (unexpired OR paid); expired-unpaid rows no
                # longer read as "already granted".
                now_iso = datetime.now(UTC).replace(tzinfo=None).isoformat()
                exists = conn.execute(
                    policy.prior_grant_probe_sql(len(spellings)),  # nosec
                    (now_iso, sender, *spellings, sender, *spellings),
                ).fetchone()
                if exists is not None:
                    conn.execute("ROLLBACK")
                    conn.close()
                    return None, "prior_grant", None

            conn.execute(insert_sql, insert_params)
            conn.execute("COMMIT")
            conn.close()
            return request_id, "claimed", None
        # rollback must be attempted for any failure inside the write tx
        except Exception:  # noqa: BLE001
            try:
                conn.execute("ROLLBACK")
            except _OPS_ERRORS as rb_err:
                logger.debug("coin-request rollback failed: %s", rb_err)
            raise
    except _OPS_ERRORS as e:
        try:
            conn.close()
        except _OPS_ERRORS as close_err:
            logger.debug("coin-request conn close failed: %s", close_err)
        logger.warning("Could not write budgeted coin-request claim in DB: %s", e)
        return None, "unavailable", None


def _annotate_claim_nonce(request_id: str, nonce: Any) -> bool:
    """Fold the attempt nonce into the ``claiming:`` marker so an ambiguous
    submit can be found by a nonce lookup later — the same convention
    ``/execute`` uses (#851/#3402). CAS on the in-flight claim; a lost race
    is a no-op. Returns True only when the note verifiably landed on the
    row — #5174: no nonce note, no send. A payment submitted without its
    note is invisible to every reconciliation probe, and if the answer is
    then lost the claim expires and the retry pays twice."""
    conn = _agent_db_conn()
    if conn is None:
        logger.warning("Could not annotate coin-request claim %s with nonce: no database connection", request_id)
        return False
    try:
        cur = conn.execute(
            "UPDATE coin_requests SET transaction_hash = transaction_hash || ':nonce=' || ? "  # nosec
            "WHERE id = ? AND status = 'APPROVED' AND transaction_hash LIKE 'claiming:%' "
            "AND transaction_hash NOT LIKE '%:nonce=%'",
            (str(nonce), request_id),
        )
        conn.commit()
        conn.close()
        if cur.rowcount:
            return True
        # The CAS updated nothing: the row moved under us — a concurrent
        # recovery or a double execution owns it now. Reporting the miss is
        # what lets the caller refuse the send (#5174).
        logger.warning("Coin-request claim %s nonce annotation matched no row — the claim moved", request_id)
        return False
    except _OPS_ERRORS as e:
        logger.warning("Could not annotate coin-request claim %s with nonce: %s", request_id, e)
        return False


def _find_retriable_claim(sender: str, wallet_address: str) -> tuple[str, int, str] | None:
    """The approved, unexpired row for this exact sender/wallet pair whose
    claim provably never reached submit — or None when no such row exists.

    #5261: post-#5174 a payment is submitted ONLY after its nonce note
    lands on the claim, so a bare ``claiming:`` marker — no ``:nonce=`` —
    is proof-positive nothing was ever signed-and-sent for that row.
    Re-driving it completes an approved commitment; it cannot double-pay.
    A ``:nonce=``-annotated marker is the opposite shape — genuinely
    ambiguous, possibly submitted — and must never be re-driven here.
    """
    conn = _agent_db_conn()
    if conn is None:
        return None
    try:
        now_iso = datetime.now(UTC).replace(tzinfo=None).isoformat()
        row = conn.execute(
            "SELECT id, amount, wallet_address FROM coin_requests WHERE status = 'APPROVED' "
            "AND transaction_hash LIKE 'claiming:%' AND transaction_hash NOT LIKE '%:nonce=%' "
            "AND sender = ? AND lower(wallet_address) = ? "
            "AND (expires_at IS NULL OR julianday(expires_at) > julianday(?)) "
            "ORDER BY created_at LIMIT 1",
            (sender, wallet_address.lower(), now_iso),
        ).fetchone()
        conn.close()
    except _OPS_ERRORS as e:
        logger.warning("Could not scan for a retriable coin claim: %s", e)
        try:
            conn.close()
        except _OPS_ERRORS:
            pass
        return None
    if row is None:
        return None
    return str(row[0]), int(row[1]), str(row[2])


def _finish_claimed_coin_request(request_id: str, tx_hash: str, *, failed: bool = False) -> None:
    """Replace the claim marker with the real tx hash, or mark the claim FAILED.

    Both paths compare-and-swap on the in-flight claim (#1812 / #1424): only an
    APPROVED row still carrying a ``claiming:`` marker may be finished — a stale
    failure marker cannot clobber a completed payout.
    """
    _claim_cas = "status = 'APPROVED' AND transaction_hash LIKE 'claiming:%'"
    conn = _agent_db_conn()
    if conn is None:
        return
    try:
        if failed:
            conn.execute(
                f"UPDATE coin_requests SET status = 'FAILED' WHERE id = ? AND {_claim_cas}",  # nosec
                (request_id,),
            )
        else:
            conn.execute(
                f"UPDATE coin_requests SET transaction_hash = ? WHERE id = ? AND {_claim_cas}",  # nosec
                (tx_hash, request_id),
            )
        conn.commit()
        conn.close()
    except _OPS_ERRORS as e:
        logger.warning("Could not finish claiming coin request %s: %s", request_id, e)


def _record_pending_coin_request(sender: str, amount: int, wallet_address: str, proven: bool = False) -> str | None:
    """Record a pending coin request in the agent SQLite database for manual approval.

    Returns the request_id so the handler can include it in the response, or
    ``None`` when the ledger could not be written (#3417) — the caller must
    then answer ``coin_request_failed`` rather than park the agent on a
    request id that does not exist.
    """
    conn = _agent_db_conn()
    if conn is None:
        return None
    try:
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC).replace(tzinfo=None)
        request_id = f"req-{sender}-{uuid4().hex[:12]}"
        conn.execute(
            "INSERT INTO coin_requests (id, sender, recipient, amount, wallet_address, status, "
            "approval_mode, created_at, expires_at, audit_log, sender_proven) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                request_id,
                sender,
                os.getenv("AGENT_ID", os.getenv("HERMES_AGENT_ID", "hub-coordinator")),
                amount,
                wallet_address,
                "PENDING",
                "manual",
                _sqlite_ts(now),
                _sqlite_ts(now + timedelta(hours=24)),
                json.dumps({"action": "subsequent_coin_request", "auto_approved": False}),
                # #5253: the honest proof state — "written server-side" is
                # not proof; proof is the connection's authenticated wallet
                # matching the payout address. Unauthenticated connections
                # (advisory/disabled mode) stamp 0, and their rows count in
                # the prior-grant probe only for their exact pair.
                1 if proven else 0,
            ),
        )
        conn.commit()
        conn.close()
        logger.info("Recorded pending coin request %s for %s", request_id, sender)
        return request_id
    except _OPS_ERRORS as e:
        logger.warning("Could not record pending coin request in DB: %s", e)
        return None


def _wallet_match(authenticated: str | None, requested: str) -> bool:
    """True iff the requested payout address equals the authenticated wallet.

    Comparison goes through ``canonical_address`` so EIP-55 case differences
    cannot fail a legitimate match; a missing authenticated wallet or a
    malformed requested address never matches.
    """
    if not authenticated or not requested:
        return False
    from aitbc.crypto.signature_recovery import canonical_address

    return canonical_address(authenticated) == canonical_address(requested)


def _parse_coin_request(content: str, sender: str) -> tuple[Any, str]:
    """Extract ``(amount, wallet_address)`` from a REQUEST_COINS payload."""
    if "{" in content:
        json_part = content[content.index("{") :]
        data = json.loads(json_part)
        return data.get("amount", 0), data.get("wallet_address", "")
    return INITIAL_COIN_AMOUNT, sender


async def _pending_coin_response(
    sender: str, amount: int, wallet_address: str, reason: str | None, extra_message: str = "", proven: bool = False
) -> dict[str, Any]:
    """Parked-for-review response; also writes the PENDING ledger row.

    When the ledger write fails the honest answer is ``coin_request_failed``
    (#3417): a ``pending_approval`` reply carrying ``req-<sender>-unknown``
    sends the operator after a request that was never recorded.
    """
    # #3413: the ledger write is synchronous sqlite (30s busy timeout) —
    # keep it off the event loop.
    request_id = await asyncio.to_thread(_agent_stream._record_pending_coin_request, sender, amount, wallet_address, proven)
    if request_id is None:
        return {
            "action": "coin_request_failed",
            "error": "coin-request ledger unavailable — the request was not recorded; retry later",
        }
    return {
        "action": "coin_request_received",
        "request_id": request_id,
        "amount": amount,
        "wallet_address": wallet_address,
        "status": "pending_approval",
        "reason": reason,
        "message": f"Coin request requires approval. Reason: {reason}.{extra_message}",
    }


def _wallet_mismatch_response(
    sender: str, wallet_address: str, connection_manager: ConnectionManager, websocket: WebSocket | None = None
) -> dict[str, Any] | None:
    """Phase C payout-address gate. ``None`` means the request may proceed.

    In enforce mode the requested payout address must equal the connection's
    authenticated wallet — the registry-bound identity the ``?token=``
    principal proved it controls. An unauthenticated connection (or an
    operator principal, which carries no wallet) cannot name an address;
    advisory logs ``coin_wallet_mismatch`` and allows; disabled keeps the
    pre-auth behaviour. The wallet is resolved on the socket the frame
    arrived on — per-(agent, stream) since #3426.
    """
    from ..config import settings

    mode = settings.agent_msg_signature_mode
    if mode == "disabled":
        return None
    auth_wallet = connection_manager.wallet_for(sender, websocket)
    if _wallet_match(auth_wallet, wallet_address):
        return None
    logger.warning(
        "coin_wallet_mismatch sender=%s auth_wallet=%s requested=%s mode=%s",
        sender,
        auth_wallet,
        wallet_address,
        mode,
    )
    if mode == "enforce":
        return {
            "action": "coin_request_failed",
            "error": "wallet_mismatch",
            "message": "wallet_address must equal the connection's authenticated wallet",
        }
    return None


def _sign_submit_claim(wallet_address: str, amount: int, claim_id: str) -> tuple[str, dict[str, Any] | None]:
    """Sign and submit a claimed grant. ``(tx_hash, None)`` or ``("", error)``.

    Pre-submit failures and definite node rejections mark the claim FAILED;
    an ambiguous submit keeps the claim (with nonce) for reconciliation
    (#3402) — the ledger must never show FAILED for a payout that may have
    landed.
    """
    # FAUCET_SIGNER_LOCK serialises nonce read→sign→submit against the
    # /execute path — both draw on the same faucet account (#3407).
    with FAUCET_SIGNER_LOCK:
        transaction = _agent_stream.TransactionService().generate_signed_transaction(wallet_address, amount)
        if not transaction:
            _finish_claimed_coin_request(claim_id, "", failed=True)
            return "", {"action": "coin_request_failed", "error": "Failed to generate signed transaction"}

        # #3402: record the attempt nonce on the claim BEFORE submit — if the
        # outcome comes back ambiguous the row keeps enough to reconcile by
        # nonce, the same convention /execute uses (#851).
        # #5174: no nonce note, no send. A submit whose note never landed is
        # invisible to the nonce-reconciliation probes — if its answer is
        # then lost the claim expires unpaid-looking and the retry pays
        # twice. The HTTP path has refused this since #3400; aborting here
        # is pre-send, so nothing is in flight and the claim stays live for
        # a retry once the database answers again.
        if transaction.get("nonce") is not None:
            if not _annotate_claim_nonce(claim_id, transaction["nonce"]):
                logger.error(
                    "Coin grant for %s aborted BEFORE submit: the nonce note did not land on claim %s",
                    wallet_address,
                    claim_id,
                )
                return "", {
                    "action": "coin_request_failed",
                    "error": "grant temporarily unavailable — nothing was sent, retry shortly",
                }

        result = _agent_stream._submit_transaction(transaction)
    outcome = result.get("_outcome") if isinstance(result, dict) else None
    if outcome is None:
        # Test doubles return the bare node payload — infer the old contract.
        outcome = "ok" if result and result.get("success") else "ambiguous"
    tx_hash = result.get("transaction_hash", "") if isinstance(result, dict) else ""
    if outcome == "ok" and tx_hash:
        _finish_claimed_coin_request(claim_id, tx_hash)
        return tx_hash, None
    if outcome == "rejected":
        _finish_claimed_coin_request(claim_id, "", failed=True)
        # No "detail": result — it can carry str(e) text (RPC URLs, internal
        # errors) straight to the agent (#3417). The node rejection is logged.
        logger.warning("Coin grant rejected by node for %s: %s", wallet_address, result)
        return "", {"action": "coin_request_failed", "error": "Blockchain rejected transaction"}
    # Ambiguous (or ok-without-hash): the node may already have admitted the
    # tx. FAILED would drop the row out of the prior-grant and budget probes
    # and the next REQUEST_COINS would pay again — keep the APPROVED claim
    # (with its nonce marker) so nothing re-grants until a human reconciles.
    logger.warning(
        "Coin grant submit ambiguous for %s — claim %s kept for reconciliation",
        wallet_address,
        claim_id,
    )
    return "", {
        "action": "coin_request_received",
        "request_id": claim_id,
        "status": "pending_approval",
        "reason": "transaction submit outcome unknown — the payout may have been admitted; "
        "the claim is held for reconciliation",
    }


async def _grant_confirmation(
    connection_manager: ConnectionManager,
    sender: str,
    wallet_address: str,
    amount: int,
    tx_hash: str,
    content: str,
) -> None:
    confirmation = {
        "type": "COINS_TRANSFERRED",
        "sender": os.getenv("AGENT_ID", os.getenv("HERMES_AGENT_ID", "hub-coordinator")),
        "recipient": sender,
        "content": content,
        "amount": amount,
        "wallet_address": wallet_address,
        "transaction_hash": tx_hash,
        "timestamp": datetime.now(UTC).isoformat(),
    }
    await connection_manager.send_personal_message(confirmation, sender)


async def _repeat_coin_request(
    sender: str, amount: int, wallet_address: str, connection_manager: ConnectionManager, proven: bool = False
) -> dict[str, Any]:
    """Approval-strategy path for a sender that already holds a grant."""
    strategy, _approval_mode = _agent_stream._get_approval_strategy()
    approval_request = {
        "id": f"req-{sender}-{int(datetime.now(UTC).timestamp())}",
        "sender": sender,
        "recipient": os.getenv("AGENT_ID", os.getenv("HERMES_AGENT_ID", "hub-coordinator")),
        "amount": amount,
        "wallet_address": wallet_address,
        "created_at": datetime.now(UTC),
    }
    # #3412: approve() is sync and the AI strategy makes a blocking 30s
    # Ollama call plus a DB read — never run it on the event loop.
    approval_decision = await asyncio.to_thread(strategy.approve, approval_request)
    if not approval_decision["approved"]:
        # Strategy rejected or pending — record in DB for manual review
        return await _pending_coin_response(
            sender,
            amount,
            wallet_address,
            approval_decision["reason"],
            " Use 'aitbc coin-requests approve <request_id>' to approve.",
            proven=proven,
        )

    # Budget check and claim insert are ONE BEGIN IMMEDIATE transaction
    # (#1658 sibling): the old two-transaction check-then-claim pair let two
    # concurrent grants both pass the same 'spent' read and both pay. Repeat
    # grants are legitimate here (the strategy ruled on them), so no
    # first-grant dedupe gate.
    # #3413: budget read + claim insert is synchronous sqlite — off the loop.
    claim_id, outcome, why = await asyncio.to_thread(_budgeted_claim_coin_request, sender, amount, wallet_address)
    if outcome == "budget":
        return await _pending_coin_response(sender, amount, wallet_address, why, proven=proven)
    if claim_id is None:
        return {
            "action": "coin_request_failed",
            "error": "coin-request ledger unavailable — not paying without a record",
        }
    # Signing + the 10s RPC submit are synchronous too — same offload.
    tx_hash, err = await asyncio.to_thread(_sign_submit_claim, wallet_address, amount, claim_id)
    if err is not None:
        return err
    await _grant_confirmation(
        connection_manager,
        sender,
        wallet_address,
        amount,
        tx_hash,
        f"Coin request approved: {format_ait(amount)} to {wallet_address}. Transaction: {tx_hash}",
    )
    return {
        "action": "coins_transferred",
        "amount": amount,
        "wallet_address": wallet_address,
        "transaction_hash": tx_hash,
        "status": "completed",
        "reason": approval_decision["reason"],
    }


async def _first_coin_request(sender: str, wallet_address: str, connection_manager: ConnectionManager) -> dict[str, Any]:
    """First-time request: auto-transfer initial coins through the rolling
    hourly/daily budget, atomically with the claim insert (#837/#1658)."""
    from ..services.coin_request_policy import auto_approve_ceiling

    # #3409: the ceiling gates the amount actually PAID, not just the
    # requested one — a first grant always pays INITIAL_COIN_AMOUNT, so a
    # ceiling below it must shrink (or refuse) the grant, never overspend.
    grant_amount = min(INITIAL_COIN_AMOUNT, auto_approve_ceiling())
    if grant_amount <= 0:
        return {
            "action": "coin_request_failed",
            "error": "automatic approval ceiling does not allow the initial grant",
        }
    # #3413: budget read + claim insert is synchronous sqlite — off the loop.
    claim_id, outcome, why = await asyncio.to_thread(
        _budgeted_claim_coin_request, sender, grant_amount, wallet_address, first_grant=True
    )
    if outcome == "budget":
        return await _pending_coin_response(sender, grant_amount, wallet_address, why, proven=True)

    # The row exists BEFORE the payout (#1082): a claim marker stands in for
    # the tx hash so a mid-send crash leaves a findable claim instead of an
    # unrecorded payout. The fused claim runs the prior-grant probe inside the
    # same IMMEDIATE transaction as the budget reads, so a second worker
    # racing the same wallet loses atomically instead of double-paying
    # (#1542/#1604) and cannot overspend the budget.
    if outcome == "prior_grant":
        # Lost the race: another claim for this sender/wallet committed
        # between the earlier probe and this insert. Park for review exactly
        # like a detected prior grant — never pay twice.
        return await _pending_coin_response(
            sender,
            grant_amount,
            wallet_address,
            "a coin grant for this wallet is already recorded",
            proven=True,
        )
    if claim_id is None:
        return {
            "action": "coin_request_failed",
            "error": "coin-request ledger unavailable — not paying without a record",
        }

    logger.info(
        "First-time coin request from %s — auto-transferring %s to %s",
        sender,
        format_ait(grant_amount),
        wallet_address,
    )
    # Signing + the 10s RPC submit are synchronous too — same offload.
    tx_hash, err = await asyncio.to_thread(_sign_submit_claim, wallet_address, grant_amount, claim_id)
    if err is not None:
        return err
    await _grant_confirmation(
        connection_manager,
        sender,
        wallet_address,
        grant_amount,
        tx_hash,
        f"Transferred {format_ait(grant_amount)} to {wallet_address}",
    )
    return {
        "action": "coins_transferred",
        "amount": grant_amount,
        "wallet_address": wallet_address,
        "transaction_hash": tx_hash,
        "status": "completed",
    }


def _validate_coin_request_shape(amount: Any, wallet_address: str) -> dict[str, Any] | None:
    """The admission validation prelude — a failure response, or None when
    the request shape is valid. #837: the amount is caller-supplied JSON —
    it must be a positive int inside the automatic ceiling before anything
    signs with it."""
    from ..services.coin_request_policy import auto_approve_ceiling

    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        return {"action": "coin_request_failed", "error": "amount must be a positive integer of compute-units"}
    ceiling = auto_approve_ceiling()
    if amount > ceiling:
        return {
            "action": "coin_request_failed",
            "error": f"amount is above the automatic ceiling ({format_ait(ceiling)})",
        }
    if not wallet_address or wallet_address == "unknown":
        return {"action": "coin_request_failed", "error": "No wallet address provided"}
    return None


async def _coin_proof_or_park(sender, amount, wallet_address, connection_manager, websocket) -> dict[str, Any] | None:
    """#5253 (operator decision, 24 Dec): automatic payment requires proof
    the caller holds the receiving wallet — on the stream, the connection's
    authenticated wallet matching the payout address. Without it the request
    is recorded and waits for a human, on the first-grant path AND on the
    repeat path (whose approval strategy can pay automatically too). The
    gate is coin policy and deliberately does not depend on
    AGENT_MSG_SIGNATURE_MODE: in advisory/disabled mode an unauthenticated
    connection used to be PAID, which is exactly the stranger-squat shape
    the rule exists to close.

    Returns None when proven, else the parking response to return.
    """
    auth_wallet = connection_manager.wallet_for(sender, websocket)
    if _wallet_match(auth_wallet, wallet_address):
        return None
    return await _pending_coin_response(
        sender,
        amount,
        wallet_address,
        "the caller did not prove it holds the receiving wallet",
        proven=False,
    )


async def request_coins_handler(
    message: dict[str, Any], connection_manager: ConnectionManager, websocket: WebSocket
) -> dict[str, Any]:
    """Handle REQUEST_COINS messages.

    First request from a node: auto-transfer 3 AIT without approval.
    Subsequent requests: return pending_approval for manual review.
    """
    sender = message.get("sender_id", "unknown")
    content = message.get("content", "")
    logger.info("REQUEST_COINS received from %s: %s", sender, content)
    try:
        amount, wallet_address = _parse_coin_request(content, sender)

        invalid = _validate_coin_request_shape(amount, wallet_address)
        if invalid is not None:
            return invalid

        gate = _wallet_mismatch_response(sender, wallet_address, connection_manager, websocket)
        if gate is not None:
            return gate

        # Check if this sender has already received initial coins. An
        # unreadable ledger is not "no prior grant" — park for review (#1082).
        # #3413: the probe is synchronous sqlite — off the event loop.
        prior = await asyncio.to_thread(_agent_stream._has_received_initial_coins, sender, wallet_address)
        if prior is None:
            return await _pending_coin_response(sender, amount, wallet_address, "the coin-request ledger is unreadable")
        park = await _coin_proof_or_park(sender, amount, wallet_address, connection_manager, websocket)
        if park is not None:
            return park
        if prior:
            # #5261: a bare ``claiming:`` marker is proof the attempt never
            # reached submit (post-#5174 nothing sends without its nonce
            # note), so the retry the error answer promised can be honoured:
            # re-drive the provably-unsent claim instead of parking the
            # retry at manual approval while the marker squats the
            # prior-grant probe forever. The annotate CAS inside the signer
            # lock serialises the re-drive against any concurrent flight —
            # the CAS loser refuses to send, so exactly one payment fires.
            retriable = await asyncio.to_thread(_find_retriable_claim, sender, wallet_address)
            if retriable is not None:
                claim_id, claim_amount, claim_wallet = retriable
                logger.info(
                    "Coin request from %s: re-driving provably-unsent claim %s (%s to %s)",
                    sender,
                    claim_id,
                    format_ait(claim_amount),
                    claim_wallet,
                )
                tx_hash, err = await asyncio.to_thread(_sign_submit_claim, claim_wallet, claim_amount, claim_id)
                if err is not None:
                    return err
                await _grant_confirmation(
                    connection_manager,
                    sender,
                    claim_wallet,
                    claim_amount,
                    tx_hash,
                    f"Coin request approved: {format_ait(claim_amount)} to {claim_wallet}. Transaction: {tx_hash}",
                )
                return {
                    "action": "coins_transferred",
                    "amount": claim_amount,
                    "wallet_address": claim_wallet,
                    "transaction_hash": tx_hash,
                    "status": "completed",
                }
            logger.info("Coin request from %s: already received initial coins — running approval strategy", sender)
            # past the gate the caller is proven by construction
            return await _repeat_coin_request(sender, amount, wallet_address, connection_manager, proven=True)
        return await _first_coin_request(sender, wallet_address, connection_manager)
    except _OPS_ERRORS as e:
        # Log the real exception server-side; the agent gets a generic
        # error — str(e) can carry sqlite paths and internal detail (#3417).
        logger.error("Failed to process coin request: %s", e)
        return {"action": "coin_request_failed", "error": "internal error processing coin request"}
