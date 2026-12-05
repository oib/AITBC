"""Monitoring and dashboard commands for AITBC CLI"""

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import click
from rich.console import Console

from aitbc.exceptions import AITBCError
# AuthManager stays re-exported; tests patch it here

from ..auth import AuthManager, ExpiredAdminToken, ExpiredClientToken  # noqa: F401
from ..utils import output, success, warning
from ..utils.error_handling import CLIError, LOGIN_HINT, LOGIN_REJECTED_HINT, abort, is_unauthorized
from ..utils.http_client import (
    AITBCHTTPClient,
    auth_client_kwargs,
    get_logger,
    service_root_url,
)

logger = get_logger(__name__)
console = Console()

# Expected failure surface for the monitoring fallbacks below (#1860):
# aitbc/CLI error hierarchies, expired-token probes, and data-shape builtins.
_MONITOR_ERRORS = (
    AITBCError,
    CLIError,
    ExpiredAdminToken,
    ExpiredClientToken,
    OSError,
    ArithmeticError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
)


def _login_hint(ctx) -> str:
    """Pick the 401 hint: rejected-credential vs never-logged-in.

    Same split as ``tee._login_hint`` (#2095): when the request actually
    carried a credential (``--api-key``, stored ``client`` login, or
    ``config.api_key`` — the same sources ``_monitoring_client`` resolves),
    a 401 means the server refused it, so point at ``auth login`` as a
    refresh (#2138).
    """
    obj = getattr(ctx, "obj", None) or {}
    try:
        config_key = obj["config"].api_key
    # hint fallback must not mask the 401
    except Exception:  # noqa: BLE001,S110
        config_key = None
    if auth_client_kwargs(explicit_key=obj.get("api_key"), config_key=config_key):
        return LOGIN_REJECTED_HINT
    return LOGIN_HINT


def _monitoring_client(ctx: click.Context, timeout: int = 10) -> AITBCHTTPClient:
    """Build an HTTP client for the coordinator monitoring endpoints."""
    config = ctx.obj["config"]
    base_url = service_root_url(ctx.obj.get("url") or config.coordinator_api_url, "http://localhost:8203")
    if not ctx.obj.get("api_key"):
        # Fail fast on an expired stored client JWT instead of sending a
        # credential the server will reject with a bare 401 (#2138). An
        # explicit --api-key wins over the store, so it is not pre-checked.
        AuthManager().get_client_token()
    return AITBCHTTPClient(
        base_url=base_url,
        timeout=timeout,
        **auth_client_kwargs(ctx.obj.get("api_key"), config.api_key, warn_within_seconds=24 * 3600),
    )


@click.group(
    epilog="""Examples:

  aitbc monitor dashboard

  aitbc monitor metrics --period 24h"""
)
def monitor():
    """Monitor coordinator services, view metrics, manage alerts, and inspect campaign statistics."""
    pass


@monitor.command(
    epilog="""Examples:

  aitbc monitor dashboard

  aitbc monitor dashboard --refresh 5 --duration 60"""
)
@click.option("--refresh", type=int, default=5, help="Refresh interval in seconds")
@click.option("--duration", type=int, default=0, help="Duration in seconds (0 = indefinite)")
@click.pass_context
def dashboard(ctx, refresh: int, duration: int):
    """Show a real-time system dashboard with service status."""
    start_time = time.time()

    try:
        while True:
            elapsed = time.time() - start_time
            if duration > 0 and elapsed >= duration:
                break

            console.clear()
            console.rule("[bold blue]AITBC Dashboard[/bold blue]")
            console.print(f"[dim]Refreshing every {refresh}s | Elapsed: {int(elapsed)}s[/dim]\n")
            try:
                # /v1/monitoring/dashboard* is ADMIN since #3021 — it exposes
                # internal service topology, so it needs the admin credential
                # (_monitoring_client's client JWT would 403 every refresh).
                client = _admin_client(ctx, timeout=30)
                data = client.get("/v1/monitoring/dashboard")
                console.print("[bold green]Dashboard Status:[/bold green] Online")
                overall = data.get("overall_status", "unknown")
                console.print(f"  Overall Status: {overall}")
                services = data.get("services", {})
                console.print(f"  Services: {len(services)}")
                for service_name, service_data in services.items():
                    status = service_data.get("status", "unknown")
                    console.print(f"    {service_name}: {status}")
                metrics = data.get("metrics", {})
                if metrics:
                    console.print(f"  Health: {metrics.get('health_percentage', 0):.1f}%")
            except _MONITOR_ERRORS as e:
                if is_unauthorized(e):
                    console.print(f"[red]{_login_hint(ctx)}[/red]")
                else:
                    console.print(f"[red]Error fetching data: {e}[/red]")
            console.print("\n[dim]Press Ctrl+C to exit[/dim]")
            time.sleep(refresh)
    except KeyboardInterrupt:
        console.print("\n[bold]Dashboard stopped[/bold]")


@monitor.command(
    epilog="""Examples:

  aitbc monitor metrics --period 24h

  aitbc monitor metrics --period 7d --export /tmp/metrics.json"""
)
@click.option("--period", default="24h", help="Time period (1h, 24h, 7d, 30d)")
@click.option("--export", "export_path", type=click.Path(), help="Export metrics to file")
@click.pass_context
def metrics(ctx, period: str, export_path: str | None):
    """Collect and display system metrics for a time period."""
    multipliers = {"h": 3600, "d": 86400}
    unit = period[-1]
    value = int(period[:-1])
    seconds = value * multipliers.get(unit, 3600)
    since = datetime.now() - timedelta(seconds=seconds)

    metrics_data: dict[str, Any] = {
        "period": period,
        "since": since.isoformat(),
        "collected_at": datetime.now().isoformat(),
        "coordinator": {"status": "offline"},
        "jobs": {"total": 0, "completed": 0, "pending": 0, "failed": 0},
        "miners": {"total": 0, "online": 0, "offline": 0},
    }

    try:
        client = _monitoring_client(ctx, timeout=10)
        data = client.get("/v1/monitoring/metrics")
        metrics_data["coordinator"] = data.get("coordinator", {"status": "online"})
        metrics_data["jobs"] = data.get("jobs", metrics_data["jobs"])
        metrics_data["miners"] = data.get("miners", metrics_data["miners"])
    except _MONITOR_ERRORS as e:
        if isinstance(e, ExpiredClientToken):
            warning(str(e))
        elif is_unauthorized(e):
            warning(_login_hint(ctx))
        else:
            logger.error("Failed to collect metrics: %s", e)
        warning("Coordinator metrics unavailable — showing offline defaults")

    if export_path:
        with open(export_path, "w") as f:
            json.dump(metrics_data, f, indent=2)
        success(f"Metrics exported to {export_path}")

    output(metrics_data, ctx.obj["output_format"])


def _json_store_file(directory: str, filename: str) -> Path:
    store_dir = Path.home() / ".aitbc" / directory
    store_dir.mkdir(parents=True, exist_ok=True)
    return store_dir / filename


def _load_json_list(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with open(path) as f:
        data: list[dict[str, Any]] = json.load(f)
        return data


def _save_json_list(path: Path, items: list[dict[str, Any]]) -> None:
    with open(path, "w") as f:
        json.dump(items, f, indent=2)


def _send_test_webhook(ctx, webhook_url: str, payload: dict[str, Any]) -> None:
    try:
        http_client = AITBCHTTPClient(base_url=webhook_url, timeout=10)
        resp = http_client.post("", json=payload)
        output({"status": "sent", "response": resp}, ctx.obj["output_format"])
    except _MONITOR_ERRORS as e:
        abort(ctx, f"Webhook test failed: {e}", from_exception=e)


def _alerts_add(
    ctx,
    existing: list[dict[str, Any]],
    name: str | None,
    alert_type: str | None,
    threshold: float | None,
    webhook: str | None,
    alerts_file: Path,
) -> None:
    if not name or not alert_type:
        abort(ctx, "Alert name and type required (--name, --type)")
        return
    # Names are the alert identity: upsert so re-adding replaces every
    # same-name row instead of accumulating duplicates (#2221). This also
    # garbage-collects legacy duplicate rows on the next add.
    replaced = any(a.get("name") == name for a in existing)
    existing = [a for a in existing if a.get("name") != name]
    alert = {
        "name": name,
        "type": alert_type,
        "threshold": threshold,
        "webhook": webhook,
        "created_at": datetime.now(UTC).isoformat(),
        "enabled": True,
    }
    existing.append(alert)
    _save_json_list(alerts_file, existing)
    success(f"Alert '{name}' {'updated' if replaced else 'added'}")
    output(alert, ctx.obj["output_format"])


def _alerts_list(ctx, existing: list[dict[str, Any]]) -> None:
    if not existing:
        output({"message": "No alerts configured"}, ctx.obj["output_format"])
    else:
        output(existing, ctx.obj["output_format"])


def _alerts_remove(ctx, existing: list[dict[str, Any]], name: str | None, alerts_file: Path) -> None:
    if not name:
        abort(ctx, "Alert name required (--name)")
        return
    remaining = [a for a in existing if a["name"] != name]
    _save_json_list(alerts_file, remaining)
    success(f"Alert '{name}' removed")


def _alerts_test(ctx, existing: list[dict[str, Any]], name: str | None) -> None:
    if not name:
        abort(ctx, "Alert name required (--name)")
        return
    alert = next((a for a in existing if a["name"] == name), None)
    if not alert:
        abort(ctx, f"Alert '{name}' not found")
        return
    webhook_url = alert.get("webhook")
    if webhook_url and isinstance(webhook_url, str):
        _send_test_webhook(
            ctx,
            webhook_url,
            {
                "alert": name,
                "type": alert["type"],
                "message": "Test alert from AITBC CLI",
                "timestamp": datetime.now().isoformat(),
            },
        )
    else:
        output({"status": "no_webhook", "alert": alert}, ctx.obj["output_format"])


@monitor.command(
    epilog="""Examples:

  aitbc monitor alerts --action list

  aitbc monitor alerts --action create --name high-load --type cpu --threshold 90"""
)
@click.argument("action", type=click.Choice(["add", "list", "remove", "test"]))
@click.option("--name", help="Alert name")
@click.option(
    "--type",
    "alert_type",
    type=click.Choice(["coordinator_down", "miner_offline", "job_failed", "low_balance"]),
    help="Alert type",
)
@click.option("--threshold", type=float, help="Alert threshold value")
@click.option("--webhook", help="Webhook URL for notifications")
@click.pass_context
def alerts(ctx, action: str, name: str | None, alert_type: str | None, threshold: float | None, webhook: str | None):
    """Configure or query monitoring alerts by name, type, and threshold."""
    alerts_file = _json_store_file("alerts", "alerts.json")
    existing = _load_json_list(alerts_file)
    # #2409: legacy alerts.json files accumulated same-name rows (three
    # `probe` entries on node0) making `remove --name` ambiguous. Collapse
    # to the last (newest) row per name on every action — names are the
    # identity since the #2221 upsert.
    deduped = list({a.get("name") if a.get("name") is not None else f"__row_{i}": a for i, a in enumerate(existing)}.values())
    if len(deduped) != len(existing):
        _save_json_list(alerts_file, deduped)
        existing = deduped

    if action == "add":
        _alerts_add(ctx, existing, name, alert_type, threshold, webhook, alerts_file)
    elif action == "list":
        _alerts_list(ctx, existing)
    elif action == "remove":
        _alerts_remove(ctx, existing, name, alerts_file)
    elif action == "test":
        _alerts_test(ctx, existing, name)


@monitor.command(
    epilog="""Examples:

  aitbc monitor history --period 24h

  aitbc monitor history --period 7d"""
)
@click.option("--period", default="7d", help="Analysis period (1d, 7d, 30d)")
@click.pass_context
def history(ctx, period: str):
    """Show historical monitoring data for a period."""
    multipliers = {"h": 3600, "d": 86400}
    unit = period[-1]
    value = int(period[:-1])
    seconds = value * multipliers.get(unit, 3600)
    # UTC, not local time — explorer/chain timestamps are UTC and a naive
    # local since/collected_at silently skews the window (#2409).
    now = datetime.now(UTC)
    since = now - timedelta(seconds=seconds)

    analysis = {
        "period": period,
        "since": since.isoformat(),
        "analyzed_at": now.isoformat(),
        "summary": {},
    }

    try:
        client = _monitoring_client(ctx, timeout=10)
        data = client.get("/v1/monitoring/metrics")
        jobs = data.get("jobs", {})
        total = jobs.get("total", 0)
        completed = jobs.get("completed", 0)
        failed = jobs.get("failed", 0)
        canceled = jobs.get("canceled", 0)
        expired = jobs.get("expired", 0)
        other = jobs.get("other", 0)
        pending = jobs.get("pending", 0)
        # success_rate is over jobs that reached a verdict (completed+failed);
        # canceled/expired/other/pending are reported separately, not counted
        # as failures (#2409).
        resolved = completed + failed
        success_rate = f"{completed / max(1, resolved) * 100:.1f}%"
        analysis["summary"] = {
            "total_jobs": total,
            "completed": completed,
            "failed": failed,
            "canceled": canceled,
            "expired": expired,
            "other": other,
            "pending": pending,
            "success_rate": success_rate,
            "success_rate_basis": "completed / (completed + failed)",
        }
    except _MONITOR_ERRORS as e:
        if isinstance(e, ExpiredClientToken):
            analysis["summary"] = {"error": str(e)}
        elif is_unauthorized(e):
            analysis["summary"] = {"error": _login_hint(ctx)}
        else:
            analysis["summary"] = {"error": "Could not fetch job data"}

    output(analysis, ctx.obj["output_format"])


def _webhooks_add(ctx, existing, name: str | None, url: str | None, events: str | None, webhooks_file: Path) -> None:
    if not name or not url:
        abort(ctx, "Webhook name and URL required (--name, --url)")
        return
    # Same name-keyed upsert as alerts (#2221) — names are the identity.
    replaced = any(w.get("name") == name for w in existing)
    existing = [w for w in existing if w.get("name") != name]
    webhook = {
        "name": name,
        "url": url,
        "events": events.split(",") if events else ["all"],
        "created_at": datetime.now().isoformat(),
        "enabled": True,
    }
    existing.append(webhook)
    _save_json_list(webhooks_file, existing)
    success(f"Webhook '{name}' {'updated' if replaced else 'added'}")
    output(webhook, ctx.obj["output_format"])


def _webhooks_list(ctx, existing) -> None:
    if not existing:
        output({"message": "No webhooks configured"}, ctx.obj["output_format"])
    else:
        output(existing, ctx.obj["output_format"])


def _webhooks_remove(ctx, existing, name: str | None, webhooks_file: Path) -> None:
    if not name:
        abort(ctx, "Webhook name required (--name)")
        return
    remaining = [w for w in existing if w["name"] != name]
    _save_json_list(webhooks_file, remaining)
    success(f"Webhook '{name}' removed")


def _webhooks_test(ctx, existing, name: str | None) -> None:
    if not name:
        abort(ctx, "Webhook name required (--name)")
        return
    wh = next((w for w in existing if w["name"] == name), None)
    if not wh:
        abort(ctx, f"Webhook '{name}' not found")
        return
    webhook_url = wh.get("url")
    if webhook_url and isinstance(webhook_url, str):
        _send_test_webhook(
            ctx,
            webhook_url,
            {
                "event": "test",
                "source": "aitbc-cli",
                "message": "Test webhook notification",
                "timestamp": datetime.now().isoformat(),
            },
        )
    else:
        abort(ctx, f"Webhook '{name}' has no valid URL")


@monitor.command(
    epilog="""Examples:

  aitbc monitor webhooks --action list

  aitbc monitor webhooks --action create --name alert-hook --url https://example.com/hook --events alert"""
)
@click.argument("action", type=click.Choice(["add", "list", "remove", "test"]))
@click.option("--name", help="Webhook name")
@click.option("--url", help="Webhook URL")
@click.option("--events", help="Comma-separated event types (job_completed,miner_offline,alert)")
@click.pass_context
def webhooks(ctx, action: str, name: str | None, url: str | None, events: str | None):
    """Register, list, or remove monitoring webhooks."""
    webhooks_file = _json_store_file("webhooks", "webhooks.json")
    existing = _load_json_list(webhooks_file)

    if action == "add":
        _webhooks_add(ctx, existing, name, url, events, webhooks_file)
    elif action == "list":
        _webhooks_list(ctx, existing)
    elif action == "remove":
        _webhooks_remove(ctx, existing, name, webhooks_file)
    elif action == "test":
        _webhooks_test(ctx, existing, name)


CAMPAIGNS_DIR = Path.home() / ".aitbc" / "campaigns"


def _default_campaigns() -> dict[str, Any]:
    return {
        "campaigns": [
            {
                "id": "staking_launch",
                "name": "Staking Launch Campaign",
                "type": "staking",
                "apy_boost": 2.0,
                "start_date": "2026-02-01T00:00:00",
                "end_date": "2026-04-01T00:00:00",
                "status": "active",
                "total_staked": 0,
                "participants": 0,
                "rewards_distributed": 0,
            },
            {
                "id": "liquidity_mining_q1",
                "name": "Q1 Liquidity Mining",
                "type": "liquidity",
                "apy_boost": 3.0,
                "start_date": "2026-01-15T00:00:00",
                "end_date": "2026-03-15T00:00:00",
                "status": "active",
                "total_staked": 0,
                "participants": 0,
                "rewards_distributed": 0,
            },
        ]
    }


def _read_campaigns_data() -> dict[str, Any]:
    """Read campaigns.json if it exists; otherwise the default in memory.

    Read commands must not create or rewrite the campaigns file — expired
    statuses are computed on the loaded dict only.
    """
    campaigns_file = CAMPAIGNS_DIR / "campaigns.json"
    if not campaigns_file.exists():
        return _default_campaigns()
    with open(campaigns_file) as f:
        data: dict[str, Any] = json.load(f)
    return data


@monitor.command(
    epilog="""Examples:

  aitbc monitor campaigns

  aitbc monitor campaigns --status active"""
)
@click.option("--status", type=click.Choice(["active", "ended", "all"]), default="all", help="Filter by status")
@click.pass_context
def campaigns(ctx, status: str):
    """List active or completed monitoring campaigns."""
    data = _read_campaigns_data()

    campaign_list = data.get("campaigns", [])

    now = datetime.now()
    for c in campaign_list:
        end = datetime.fromisoformat(c["end_date"])
        if now > end and c["status"] == "active":
            c["status"] = "ended"

    if status != "all":
        campaign_list = [c for c in campaign_list if c["status"] == status]

    if not campaign_list:
        output({"message": "No campaigns found"}, ctx.obj["output_format"])
        return

    output(campaign_list, ctx.obj["output_format"])


@monitor.command(
    name="campaign-stats",
    epilog="""Examples:

  aitbc monitor campaign-stats

  aitbc monitor campaign-stats --campaign-id campaign-1""",
)
@click.argument("campaign_id", required=False)
@click.pass_context
def campaign_stats(ctx, campaign_id: str | None):
    """Show statistics for a monitoring campaign."""
    data = _read_campaigns_data()

    campaign_list = data.get("campaigns", [])

    if campaign_id:
        campaign = next((c for c in campaign_list if c["id"] == campaign_id), None)
        if not campaign:
            abort(ctx, f"Campaign '{campaign_id}' not found")
            ctx.exit(1)
            return
        targets = [campaign]
    else:
        targets = campaign_list

    stats = []
    for c in targets:
        start = datetime.fromisoformat(c["start_date"])
        end = datetime.fromisoformat(c["end_date"])
        now = datetime.now()
        duration_days = (end - start).days
        elapsed_days = min((now - start).days, duration_days)
        progress_pct = round(elapsed_days / max(duration_days, 1) * 100, 1)
        status_value = "ended" if now > end and c["status"] == "active" else c["status"]

        stats.append(
            {
                "campaign_id": c["id"],
                "name": c["name"],
                "type": c["type"],
                "status": status_value,
                "apy_boost": c.get("apy_boost", 0),
                "tvl": c.get("total_staked", 0),
                "participants": c.get("participants", 0),
                "rewards_distributed": c.get("rewards_distributed", 0),
                "duration_days": duration_days,
                "elapsed_days": elapsed_days,
                "progress_pct": progress_pct,
                "start_date": c["start_date"],
                "end_date": c["end_date"],
            }
        )

    if len(stats) == 1:
        output(stats[0], ctx.obj["output_format"])
    else:
        output(stats, ctx.obj["output_format"])


def _admin_client(ctx: click.Context, timeout: int = 15) -> AITBCHTTPClient:
    """Build a client for an admin-authenticated coordinator endpoint.

    /v1/admin requires a Bearer JWT with the admin role, so the plain
    X-API-Key header _monitoring_client sends is not enough: it 401s. Prefer a
    stored admin credential, fall back to whatever the invocation supplied, and
    follow the repo-wide convention of sending a JWT as a Bearer token and
    anything else as an API key.
    """
    config = ctx.obj["config"]
    base_url = service_root_url(ctx.obj.get("url") or config.coordinator_api_url, "http://localhost:8203")
    # Explicit --api-key on the command line wins over stored credentials.
    return AITBCHTTPClient(
        base_url=base_url,
        timeout=timeout,
        **auth_client_kwargs(ctx.obj.get("api_key"), config.api_key, credential="admin", warn_within_seconds=24 * 3600),
    )


@monitor.command(
    epilog="""Examples:

  aitbc monitor sweepers

  aitbc monitor sweepers --config

  aitbc monitor sweepers --output json"""
)
@click.option("--config", "show_config", is_flag=True, help="Also show each sweeper's effective settings")
@click.pass_context
def sweepers(ctx, show_config: bool):
    """Show the coordinator's background sweepers: which are enabled, and which are actually running.

    The sweepers refund stuck escrow, release accepted payments, slash bonds and
    expire dead jobs. They are run_forever coroutines with no other handle on
    them, so this is the only way to see - without reading journald - that one
    is enabled but has crashed out of its loop.

    An enabled sweeper in any state other than `running` is the alarm: a
    run_forever task that has finished has stopped doing its job while the
    config still claims it is on.

    Read-only. This reports the sweepers, it does not trigger them.

    `ipfs_rental_sweeper` runs in the market service, a separate process,
    and is listed under external sweepers without a status for that reason.
    """
    fmt = ctx.obj["output_format"]
    try:
        client = _admin_client(ctx)
        data = client.get("/v1/admin/sweepers")
    except ExpiredAdminToken as e:
        abort(ctx, str(e))
        return
    except _MONITOR_ERRORS as e:
        if is_unauthorized(e):
            abort(ctx, _login_hint(ctx))
        abort(ctx, f"Error fetching sweeper status: {e}", from_exception=e)
        return

    entries = data.get("sweepers", [])

    if fmt == "json":
        output(data, fmt, title="Background Sweepers")
        return

    rows = []
    for entry in entries:
        row = {
            "sweeper": entry.get("name"),
            "enabled": "yes" if entry.get("enabled") else "no",
            "status": entry.get("status"),
            "purpose": entry.get("purpose"),
        }
        if show_config:
            cfg = entry.get("config") or {}
            row["config"] = ", ".join(f"{k}={v}" for k, v in cfg.items()) or "-"
        rows.append(row)

    output(rows, fmt, title="Background Sweepers")

    for entry in data.get("external_sweepers", []):
        output(
            {
                "sweeper": entry.get("name"),
                "process": entry.get("process"),
                "status": entry.get("status"),
                "purpose": entry.get("purpose"),
            },
            fmt,
            title="External Sweepers",
        )

    other = data.get("other_tasks") or []
    if other:
        output(other, fmt, title="Other Background Tasks")

    degraded = data.get("degraded") or []
    if degraded:
        abort(ctx, f"Enabled but not running: {', '.join(degraded)}")
    else:
        success("All enabled sweepers are running")
