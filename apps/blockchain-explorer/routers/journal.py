"""Service-journal endpoints for the alerts page.

``GET /api/journal/recent`` serves warning-or-worse journal entries — the
context behind an ``AITBCJournalErrors`` alert — from this host's journald.
``GET /api/journal/counts`` serves the fleet-wide counterpart: per-node totals
from the ``aitbc_journal_*`` textfile metrics every node remote-writes into
hub Prometheus, so remote noise shows on the page before the alert fires.

Two journald signals are merged per request, because aitbc services log
through stdout: journald tags every such line PRIORITY=6 (info), so the true
level only exists in the message text as a leading ``[WARNING]``/``[ERROR]``
token. Systemd's own records (watchdog kills, failed units) carry a real
PRIORITY. Pass 1 fetches ``-p <priority>``, pass 2 fetches a ``-g`` regex for
the equivalent text levels, and the results merge on the journal cursor.

Exposure is deliberately bounded: only entries whose unit/syslog-identifier
starts with ``aitbc`` are ever returned, the optional ``unit`` filter must
name an ``aitbc-*`` unit, and message text is truncated. The explorer service
runs as aitbc with ``SupplementaryGroups=systemd-journal``; where that has not
been deployed the endpoint returns an empty list with ``journal_access``
false.
"""

import asyncio
import json
import re
import socket
import subprocess
import time
from collections import OrderedDict
from datetime import UTC, datetime
from threading import Lock
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from aitbc.utils.env import subprocess_env

from routers.alerts import _prometheus_get
from validation import MAX_PAGE_LIMIT

router = APIRouter()

_UNIT_RE = re.compile(r"^aitbc[a-z0-9._@-]*\.(service|timer|scope|socket|mount|target)$")
_TEXT_LEVEL_RE = re.compile(r"^\[(WARNING|WARN|ERROR|CRITICAL|FATAL)\]")
_PRIORITY_NAMES = {
    0: "emerg",
    1: "alert",
    2: "crit",
    3: "err",
    4: "warning",
    5: "notice",
    6: "info",
    7: "debug",
}
# Requested severity -> (journalctl -p arg, text levels to union in). Text
# levels are what aitbc stdout logging emits; real priorities catch systemd's
# own records (watchdog kills, unit failures).
_PASSES = {
    "warning": ("warning", "WARNING|WARN|ERROR|CRITICAL|FATAL"),
    "err": ("err", "ERROR|CRITICAL|FATAL"),
    "crit": ("crit", "CRITICAL|FATAL"),
    "alert": ("alert", "FATAL"),
    "emerg": ("emerg", None),
}
_MESSAGE_LIMIT = 500
_SCAN_LIMIT = 2000
# Mirrors AITBC_JOURNAL_WINDOW's default ("15 minutes ago") in the collector and
# AITBCJournalScanStale's 10-minute threshold in aitbc_rules.yml.
_COUNT_WINDOW_MINUTES = 15
_STALE_SECONDS = 600.0
# #3122: /api/journal/recent spawned up to two journalctl subprocesses (plus a
# reachability probe) per anonymous request. A short TTL cache collapses
# bursts — the alerts page polls on load — while staying fresh enough for
# incident triage. Only successful payloads are cached; errors still 503.
_RECENT_TTL_SECONDS = 30.0
_RECENT_CACHE_MAX = 64
_RECENT_SINCE_BUCKETS = (5, 15, 60, 360, 1440, 4320, 10080)
_recent_cache: OrderedDict[tuple[str | None, str, int], tuple[float, int, dict[str, Any]]] = OrderedDict()
_recent_cache_lock = Lock()


def _is_aitbc_unit(name: str) -> bool:
    return name.startswith("aitbc")


def _entry_unit(record: dict[str, Any]) -> str:
    for field in ("_SYSTEMD_UNIT", "SYSLOG_IDENTIFIER", "_COMM"):
        value = record.get(field)
        if value:
            return str(value)
    return "unknown"


def _journalctl(extra: list[str], since_minutes: int, limit: int, *, grep_pass: bool = False) -> list[dict[str, Any]]:
    try:
        out = subprocess.run(
            [
                "journalctl",
                "--since",
                f"-{since_minutes}min",
                "-n",
                str(limit),
                "-o",
                "json",
                "--no-pager",
                "-q",
                *extra,
            ],
            capture_output=True,
            text=True,
            timeout=20,
            env=subprocess_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=503, detail="journal unavailable on this host") from exc
    if out.returncode != 0:
        # journalctl --grep exits 1 when nothing matches — an empty result,
        # not an outage (#3707). Only the grep pass gets this treatment; the
        # -p pass keeps 503 on any non-zero exit.
        if not (grep_pass and out.returncode == 1 and not out.stdout.strip()):
            raise HTTPException(status_code=503, detail="journal unavailable on this host")
    records: list[dict[str, Any]] = []
    for line in out.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _run_journalctl(priority: str, since_minutes: int, limit: int, unit: str | None) -> list[dict[str, Any]]:
    """Union of the real-priority pass and the text-level pass, deduped."""
    prio_arg, text_levels = _PASSES[priority]
    unit_args = ["-u", unit] if unit else []
    records = _journalctl(["-p", prio_arg, *unit_args], since_minutes, limit)
    if text_levels:
        records += _journalctl(["-g", rf"\[({text_levels})\]", *unit_args], since_minutes, limit, grep_pass=True)
    seen: set[str] = set()
    merged: list[dict[str, Any]] = []
    for record in records:
        cursor = record.get("__CURSOR")
        if cursor is not None:
            if cursor in seen:
                continue
            seen.add(cursor)
        merged.append(record)
    return merged


def _priority_of(record: dict[str, Any]) -> tuple[int, str]:
    """(severity number, display name) — real PRIORITY overridden by a text level."""
    try:
        priority = int(record.get("PRIORITY", 6))
    except (TypeError, ValueError):
        priority = 6
    level = _TEXT_LEVEL_RE.match(str(record.get("MESSAGE") or ""))
    if level:
        name = level.group(1)
        mapped = {"ERROR": 3, "CRITICAL": 2, "FATAL": 0, "WARNING": 4, "WARN": 4}.get(name)
        if mapped is not None and mapped < priority:
            priority = mapped
    return priority, _PRIORITY_NAMES.get(priority, str(priority))


def _present(record: dict[str, Any]) -> dict[str, Any]:
    try:
        unix_us = int(record.get("__REALTIME_TIMESTAMP", 0))
    except (TypeError, ValueError):
        unix_us = 0
    priority, priority_name = _priority_of(record)
    message = str(record.get("MESSAGE") or "")
    if len(message) > _MESSAGE_LIMIT:
        message = message[:_MESSAGE_LIMIT] + "…"
    return {
        "timestamp": datetime.fromtimestamp(unix_us / 1_000_000, UTC).isoformat() if unix_us else None,
        "timestamp_unix": unix_us // 1_000_000 if unix_us else None,
        "unit": _entry_unit(record),
        "priority": priority,
        "priority_name": priority_name,
        "message": message,
    }


def _journald_reachable() -> bool:
    """False when journalctl cannot read the system journal (missing group)."""
    try:
        out = subprocess.run(
            ["journalctl", "--system", "-n", "1", "-o", "json", "--no-pager", "-q"],
            capture_output=True,
            text=True,
            timeout=10,
            env=subprocess_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    # Without the systemd-journal group this still exits 0 but serves only the
    # caller's own (empty) journal — so presence of rows is the real check.
    return out.returncode == 0 and bool(out.stdout.strip())


def _recent_snapshot(unit: str | None, priority: str, since_bucket: int) -> tuple[int, dict[str, Any]]:
    key = (unit, priority, since_bucket)
    with _recent_cache_lock:
        hit = _recent_cache.get(key)
        if hit is not None and time.monotonic() - hit[0] < _RECENT_TTL_SECONDS:
            _recent_cache.move_to_end(key)
            return hit[1], hit[2]

    scanned_at = int(time.time())
    records = _run_journalctl(priority, since_bucket, _SCAN_LIMIT, unit)
    entries = [_present(r) for r in records if _is_aitbc_unit(_entry_unit(r))]
    entries.sort(key=lambda e: e.get("timestamp_unix") or 0, reverse=True)
    snapshot = {
        "entries": entries[:MAX_PAGE_LIMIT],
        "unit": unit,
        "priority": priority,
        "journal_access": _journald_reachable(),
    }
    with _recent_cache_lock:
        _recent_cache[key] = (time.monotonic(), scanned_at, snapshot)
        _recent_cache.move_to_end(key)
        if len(_recent_cache) > _RECENT_CACHE_MAX:
            _recent_cache.popitem(last=False)
    return scanned_at, snapshot


@router.get("/api/journal/recent")
def api_journal_recent(
    unit: str | None = None,
    priority: str = "warning",
    limit: int = Query(default=50, le=MAX_PAGE_LIMIT, ge=1),
    since_minutes: int = Query(default=1440, le=_RECENT_SINCE_BUCKETS[-1], ge=1),
) -> dict[str, Any]:
    """Recent warning-or-worse journal entries from aitbc-* units, newest first.

    ``unit`` narrows to one unit (``aitbc-blockchain-node.service`` or bare
    ``aitbc-blockchain-node``); any non-aitbc name is rejected. Non-aitbc
    entries are filtered out in code even if journalctl returns them, so the
    public page can never read e.g. sshd or kernel logs through this endpoint.
    """
    if priority not in _PASSES:
        raise HTTPException(status_code=400, detail=f"priority must be one of {sorted(_PASSES)}")
    unit_arg: str | None = None
    if unit:
        normalized = unit if "." in unit else f"{unit}.service"
        if not _UNIT_RE.match(normalized):
            raise HTTPException(status_code=400, detail="unit must name an aitbc-* unit")
        unit_arg = normalized

    since_bucket = next(bucket for bucket in _RECENT_SINCE_BUCKETS if bucket >= since_minutes)
    scanned_at, snapshot = _recent_snapshot(unit_arg, priority, since_bucket)
    entries = snapshot["entries"]
    if since_minutes < since_bucket:
        cutoff = scanned_at - since_minutes * 60
        entries = [entry for entry in entries if (entry["timestamp_unix"] or 0) >= cutoff]
    entries = entries[:limit]
    return {**snapshot, "entries": entries, "count": len(entries)}


def _vector(data: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Rows of a Prometheus instant-vector query result."""
    if not data:
        return []
    return (data.get("data") or {}).get("result") or []


def _metric_value(item: dict[str, Any]) -> float:
    try:
        return float(item["value"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return 0.0


@router.get("/api/journal/counts")
async def api_journal_counts() -> dict[str, Any]:
    """Per-node journal error/warning totals from the fleet-wide collector.

    ``/api/journal/recent`` reads only this host's journal; these counts come
    from every node's ``aitbc_journal_*`` textfile series remote-written into
    hub Prometheus — so remote-node noise (and which node's journal to log
    into) is visible before ``AITBCJournalErrors`` fires. A node is ``stale``
    when its collector's scan timestamp is absent or older than the
    ``AITBCJournalScanStale`` threshold.
    """
    errors, warnings, ages = await asyncio.gather(
        _prometheus_get("/api/v1/query", {"query": "aitbc_journal_error_messages"}),
        _prometheus_get("/api/v1/query", {"query": "aitbc_journal_warning_messages"}),
        _prometheus_get("/api/v1/query", {"query": "time() - aitbc_journal_scan_timestamp_seconds"}),
    )
    if errors is None or warnings is None or ages is None:
        return {"prometheus_ok": False, "window_minutes": _COUNT_WINDOW_MINUTES, "nodes": []}

    # Remote-written series carry a ``node`` label; this host's own scrape only
    # has the scrape address as ``instance``, so fall back to the hostname.
    local_node = socket.gethostname().split(".")[0]

    def node_name(metric: dict[str, Any]) -> str:
        return str(metric.get("node") or local_node)

    nodes: dict[str, dict[str, Any]] = {}

    def node_for(name: str) -> dict[str, Any]:
        return nodes.setdefault(
            name,
            {"node": name, "errors": 0, "warnings": 0, "scan_age_seconds": None, "stale": True},
        )

    def accumulate(rows: list[dict[str, Any]], field: str) -> None:
        for item in rows:
            metric = item.get("metric") or {}
            count = int(_metric_value(item))
            if count <= 0:
                continue
            node = node_for(node_name(metric))
            node[field] += count

    accumulate(_vector(errors), "errors")
    accumulate(_vector(warnings), "warnings")
    for item in _vector(ages):
        node = node_for(node_name(item.get("metric") or {}))
        age = _metric_value(item)
        node["scan_age_seconds"] = round(age, 1)
        node["stale"] = age > _STALE_SECONDS

    ordered = sorted(nodes.values(), key=lambda n: (-n["errors"], -n["warnings"], n["node"]))
    return {
        "prometheus_ok": True,
        "window_minutes": _COUNT_WINDOW_MINUTES,
        "stale_after_seconds": int(_STALE_SECONDS),
        "nodes": ordered,
    }
