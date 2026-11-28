"""Public network-status projection (#3130 HUB2-ALERTS-1).

The public status page must show island availability, block production,
validator participation, and incidents *without* internal infrastructure
detail: no alertnames, hostnames, instance labels, journal entries, or
service internals. This endpoint is the only alert-derived data the public
page may consume — operator diagnostics stay on the operator view behind
/explorer-api/api/alerts and /api/journal/*.

Incidents are reduced to ``{severity, category, since}`` where category is
derived from the alertname by pattern (the live rule set lives in aitbc-ops
and grows independently of this repo, so a name whitelist would go stale).
Unmatched names still surface as a generic "network service" incident —
the alertname itself is never emitted.
"""

import asyncio
import re
import time
from typing import Any

import httpx
from fastapi import APIRouter

from aitbc.utils.chain_id import ChainIdNotConfigured
from chain_client import default_chain_id, get_chain_head, rpc_url_for
from routers.alerts import api_alerts

# Broad-but-typed failure surface for the public projection: transport,
# decode and shape errors all degrade to "unavailable", never a 500.
_PUBLIC_INPUT_ERRORS = (httpx.HTTPError, OSError, TimeoutError, ValueError, KeyError, TypeError)

router = APIRouter()

# alertname pattern -> public-safe category. First match wins.
_CATEGORY_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"block|propos|commit|import|sync|seal|fork", re.IGNORECASE), "block production"),
    (re.compile(r"consensus|validator|quorum|attest|pbft|slashing|equivocation", re.IGNORECASE), "validator network"),
    (re.compile(r"bridge", re.IGNORECASE), "bridge"),
    (re.compile(r"market|exchange|order|trade|listing", re.IGNORECASE), "marketplace"),
    (re.compile(r"wallet|payment|escrow|settle|payout|deposit", re.IGNORECASE), "payments"),
    (re.compile(r"miner|gpu|ollama|whisper|ffmpeg|shop|inference", re.IGNORECASE), "compute services"),
    (re.compile(r"disk|memory|mem|cpu|resource|space|inode", re.IGNORECASE), "node resources"),
    (re.compile(r"rpc|api|http|endpoint|gateway|proxy|nginx", re.IGNORECASE), "API availability"),
    (re.compile(r"prometheus|watch|alert|monitor|journal|metric|scrape", re.IGNORECASE), "monitoring"),
]
_DEFAULT_CATEGORY = "network service"

_SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}
_MAX_INCIDENTS = 10

_CONSENSUS_TIMEOUT_SECONDS = 5.0


def _public_category(alertname: str | None) -> str:
    name = str(alertname or "")
    for pattern, category in _CATEGORY_RULES:
        if pattern.search(name):
            return category
    return _DEFAULT_CATEGORY


def _severity(alert: dict[str, Any]) -> str:
    sev = str(alert.get("severity") or "").lower()
    return sev if sev in _SEVERITY_RANK else "unknown"


def _public_incidents(firing: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project firing alerts to {severity, category, since}.

    Duplicates collapse to one row per (severity, category) keeping the
    earliest ``active_at`` — a public reader needs "block production is
    degraded", not five per-node variants of the same signal.
    """
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for alert in firing or []:
        severity = _severity(alert)
        category = _public_category(alert.get("alertname"))
        key = (severity, category)
        since = str(alert.get("active_at") or "")
        prev = best.get(key)
        if prev is None or (since and prev["since"] and since < prev["since"]):
            best[key] = {"severity": severity, "category": category, "since": since}
    rows = sorted(
        best.values(),
        key=lambda r: (_SEVERITY_RANK.get(r["severity"], 3), r["category"]),
    )
    return rows[:_MAX_INCIDENTS]


async def _consensus_status(chain_id: str | None) -> dict[str, Any]:
    """Validator participation from the node's consensus status endpoint.

    Only count/mode fields are forwarded — the raw endpoint is already
    public via the /rpc/ proxy; nothing new is exposed here.
    """
    try:
        rpc_url = rpc_url_for(chain_id or default_chain_id())
        async with httpx.AsyncClient(timeout=_CONSENSUS_TIMEOUT_SECONDS) as client:
            resp = await client.get(f"{rpc_url}/rpc/consensus/status", params={"chain_id": chain_id})
        if resp.status_code != 200:
            return {"available": False}
        data = resp.json()
    except _PUBLIC_INPUT_ERRORS:
        return {"available": False}
    out: dict[str, Any] = {
        "available": True,
        "mode": data.get("mode"),
        "halted": bool(data.get("halted")),
        "below_quorum": bool(data.get("below_quorum")),
    }
    for key in ("active_validators", "total_validators", "required_messages"):
        value = data.get(key)
        if isinstance(value, int):
            out[key] = value
    return out


async def _alerts_payload_safe() -> dict[str, Any] | None:
    try:
        return await api_alerts()
    except _PUBLIC_INPUT_ERRORS:
        return None


async def _gather_public_inputs(chain_id: str | None) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
    head, alerts_payload, consensus = await asyncio.gather(
        get_chain_head(chain_id),
        _alerts_payload_safe(),
        _consensus_status(chain_id),
        return_exceptions=True,
    )
    return (
        head if isinstance(head, dict) else {},
        alerts_payload if isinstance(alerts_payload, dict) else None,
        consensus if isinstance(consensus, dict) else {"available": False},
    )


@router.get("/api/status/public")
async def api_public_status() -> dict[str, Any]:
    """Sanitized network status for the public page.

    ``incidents_state`` mirrors the proven-live semantics of /api/alerts:
    ``live`` only on a real Prometheus answer, ``last_known`` on the watcher
    event-log replay, ``unavailable`` when neither answered.
    """
    try:
        chain_id: str | None = default_chain_id()
    except ChainIdNotConfigured:
        chain_id = None

    head, alerts_payload, consensus = await _gather_public_inputs(chain_id)

    head_out: dict[str, Any] = {"available": bool(head)}
    if head:
        head_out.update({"height": head.get("height"), "timestamp": head.get("timestamp")})

    incidents: list[dict[str, Any]] = []
    incidents_state = "unavailable"
    if alerts_payload:
        if alerts_payload.get("prometheus_ok") is True:
            incidents_state = "live"
        elif alerts_payload.get("prometheus_ok") is False:
            incidents_state = "last_known"
        incidents = _public_incidents(alerts_payload.get("firing") or [])

    return {
        "checked_at": int(time.time()),
        "network": {"name": "AIT Hub Network", "head": head_out},
        "consensus": consensus,
        "incidents": incidents,
        "incidents_state": incidents_state,
    }
