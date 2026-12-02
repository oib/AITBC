"""Analytics and monitoring commands for AITBC CLI"""

import asyncio
from datetime import datetime, timedelta
from typing import Any

import click
import httpx

from aitbc.exceptions import AITBCError
from aitbc.utils import format_ait
from ..core.analytics import ChainAnalytics
from ..core.config import load_multichain_config
from ..utils import output, resolve_output_format, success, warning
from ..utils.error_handling import CLIError, abort
from ..utils.http_client import get_logger

# Expected failure surface for the command handlers below: filesystem/JSON,
# data-shape, runtime, optional-dependency imports, HTTP-client errors and
# both error hierarchies (CLIError, aitbc_errors.AITBCError). RuntimeError
# covers generic runtime failures; abort() raises CLIError (already listed),
# preserving the previous re-abort behaviour. BaseExceptions still propagate
# (#1864).
_OPS_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    CLIError,
    AITBCError,
    httpx.HTTPError,
)


def _fmt(ctx: click.Context, command_format: str | None) -> str:
    """Respect command --format first, then global --output, then table."""
    return resolve_output_format(ctx, command_format)


def _num(value: Any, digits: int = 2) -> str:
    """Format a possibly-unmeasured metric.

    ``None`` means the source never reported the field — render "unknown",
    never a fabricated 0 (#2412).
    """
    return "unknown" if value is None else f"{value:.{digits}f}"


def _mb(value: Any) -> str:
    return "unknown" if value is None else f"{value:.1f}MB"


def _count(value: Any) -> str:
    return "unknown" if value is None else str(value)


logger = get_logger(__name__)


@click.group(
    epilog="""Examples:

  aitbc analytics dashboard

  aitbc analytics monitor --chain-id ait-mainnet"""
)
def analytics():
    """Analyze, monitor, predict, and optimize AITBC chain performance and resource usage."""
    pass


@analytics.command(
    epilog="""Examples:

  aitbc analytics summary

  aitbc analytics summary --chain-id ait-mainnet --hours 12"""
)
@click.option("--chain-id", help="Specific chain ID to analyze")
@click.option("--hours", default=24, help="Time range in hours")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def summary(ctx, chain_id, hours, format):
    """Get a performance summary for one chain or a cross-chain analysis."""
    try:
        config = load_multichain_config()
        analytics = ChainAnalytics(config)

        # Ensure metrics are collected before producing any summary
        asyncio.run(analytics.collect_all_metrics())

        fmt = _fmt(ctx, format)
        if chain_id:
            # Single chain summary
            summary = analytics.get_chain_performance_summary(chain_id, hours)
            if not summary:
                abort(ctx, f"No data available for chain {chain_id}")

            # Format summary for display
            summary_data = [
                {"Metric": "Chain ID", "Value": summary["chain_id"]},
                {"Metric": "Time Range", "Value": f"{summary['time_range_hours']} hours"},
                {"Metric": "Data Points", "Value": summary["data_points"]},
                {"Metric": "Health Score", "Value": f"{summary['health_score']:.1f}/100"},
                {"Metric": "Active Alerts", "Value": summary["active_alerts"]},
                {"Metric": "Avg TPS", "Value": _num(summary["statistics"]["tps"]["avg"])},
                {
                    "Metric": "Avg Block Time",
                    "Value": (
                        f"{_num(summary['statistics']['block_time']['avg'])}s"
                        if summary["statistics"]["block_time"]["avg"] is not None
                        else "unknown"
                    ),
                },
                # gas_price is a raw chain integer — the chain's base unit is
                # compute-units (1 AIT = 36,000,000), not wei (#2220, same
                # units convention as #2197).
                {
                    "Metric": "Avg Gas Price",
                    "Value": (
                        format_ait(summary["statistics"]["gas_price"]["avg"])
                        if summary["statistics"]["gas_price"]["avg"] is not None
                        else "unknown"
                    ),
                },
                # Provenance matters as much as the numbers: synthetic rows
                # come from the local-RPC fallback, not a node metrics
                # endpoint (#2219/#2220).
                {"Metric": "Data Source", "Value": summary.get("data_source", "unknown")},
            ]

            output(summary_data, fmt, title=f"Chain Summary: {chain_id}")
        else:
            # Cross-chain analysis
            analysis = analytics.get_cross_chain_analysis()

            if not analysis:
                abort(ctx, "No analytics data available")

            # Overview data
            overview_data = [
                {"Metric": "Total Chains", "Value": analysis["total_chains"]},
                {"Metric": "Active Chains", "Value": analysis["active_chains"]},
                {"Metric": "Total Alerts", "Value": analysis["alerts_summary"]["total_alerts"]},
                {"Metric": "Critical Alerts", "Value": analysis["alerts_summary"]["critical_alerts"]},
                {"Metric": "Total Memory Usage", "Value": _mb(analysis["resource_usage"]["total_memory_mb"])},
                {"Metric": "Total Disk Usage", "Value": _mb(analysis["resource_usage"]["total_disk_mb"])},
                {"Metric": "Total Clients", "Value": _count(analysis["resource_usage"]["total_clients"])},
                {"Metric": "Total Agents", "Value": _count(analysis["resource_usage"]["total_agents"])},
            ]

            # Performance comparison
            comparison_data = (
                [
                    {
                        "Chain ID": chain_id,
                        "TPS": _num(data["tps"]),
                        "Block Time": (f"{_num(data['block_time'])}s" if data["block_time"] is not None else "unknown"),
                        "Health Score": f"{data['health_score']:.1f}/100",
                    }
                    for chain_id, data in analysis["performance_comparison"].items()
                ]
                if analysis["performance_comparison"]
                else None
            )

            if fmt == "table":
                # Human-readable: two titled sections on stdout.
                output(overview_data, fmt, title="Cross-Chain Analysis Overview")
                if comparison_data:
                    output(comparison_data, fmt, title="Chain Performance Comparison")
            else:
                # Machine formats must emit exactly ONE document: both
                # datasets are merged into a single payload.
                payload: dict[str, Any] = {"overview": overview_data}
                if comparison_data:
                    payload["comparison"] = comparison_data
                output(payload, fmt)

    except CLIError:
        # abort() already printed the error once — do not wrap it again.
        raise
    except _OPS_ERRORS as e:
        abort(ctx, f"Error getting analytics summary: {str(e)}", from_exception=e)


def _health_color(score: float) -> str:
    return "green" if score > 70 else "yellow" if score > 40 else "red"


def _monitor_table() -> Any:
    from rich.table import Table

    table = Table(title=f"Chain Monitor - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    table.add_column("Chain ID", style="cyan")
    table.add_column("TPS", style="green")
    table.add_column("Block Time", style="yellow")
    table.add_column("Health", style="red")
    table.add_column("Alerts", style="magenta")
    return table


def _single_chain_row(table, cid: str, summary: dict[str, Any]) -> None:
    health_color = _health_color(summary["health_score"])
    block_avg = summary["statistics"]["block_time"]["avg"]
    table.add_row(
        cid,
        _num(summary["statistics"]["tps"]["avg"]),
        f"{_num(block_avg)}s" if block_avg is not None else "unknown",
        f"[{health_color}]{summary['health_score']:.1f}[/{health_color}]",
        str(summary["active_alerts"]),
    )


def _all_chains_rows(table, analytics: ChainAnalytics) -> None:
    analysis = analytics.get_cross_chain_analysis()
    # One pass over the alert list for all chains — a per-chain scan inside
    # the loop was O(chains × alerts) on every realtime frame (#3860).
    alert_counts = analytics.chain_alert_counts()
    for chain_id, data in analysis.get("performance_comparison", {}).items():
        health_color = _health_color(data["health_score"])
        block_time = data["block_time"]
        table.add_row(
            chain_id,
            _num(data["tps"]),
            f"{_num(block_time)}s" if block_time is not None else "unknown",
            f"[{health_color}]{data['health_score']:.1f}[/{health_color}]",
            str(alert_counts.get(chain_id, 0)),
        )


def _monitor_table_or_error(analytics: ChainAnalytics, cid: str | None) -> Any:
    """Build the realtime monitor table for one snapshot; error text on failure."""
    try:
        # Collect latest metrics
        asyncio.run(analytics.collect_all_metrics())

        table = _monitor_table()
        if cid:
            # Single chain monitoring
            summary = analytics.get_chain_performance_summary(cid, 1)
            if summary:
                _single_chain_row(table, cid, summary)
        else:
            # All chains monitoring
            _all_chains_rows(table, analytics)
        return table
    except _OPS_ERRORS as e:
        logger.warning("Error collecting metrics: %s", e, exc_info=True)
        return f"Error collecting metrics: {e}"


def _realtime_monitor(analytics: ChainAnalytics, interval, chain_id: str | None) -> None:
    import time

    from rich.console import Console
    from rich.live import Live

    console = Console()

    with Live(_monitor_table_or_error(analytics, chain_id), refresh_per_second=1) as live:
        try:
            while True:
                live.update(_monitor_table_or_error(analytics, chain_id))
                time.sleep(interval)
        except KeyboardInterrupt:
            console.print("\n[yellow]Monitoring stopped by user[/yellow]")


def _single_chain_monitor_rows(summary: dict[str, Any]) -> list[dict[str, str]]:
    latest = summary["latest_metrics"]
    tps_avg = summary["statistics"]["tps"]["avg"]
    block_avg = summary["statistics"]["block_time"]["avg"]
    return [
        {"Metric": "Chain ID", "Value": summary["chain_id"]},
        {"Metric": "Current TPS", "Value": _num(tps_avg)},
        {"Metric": "Current Block Time", "Value": f"{_num(block_avg)}s" if block_avg is not None else "unknown"},
        {"Metric": "Health Score", "Value": f"{summary['health_score']:.1f}/100"},
        {"Metric": "Active Alerts", "Value": str(summary["active_alerts"])},
        {"Metric": "Memory Usage", "Value": _mb(latest.get("memory_usage_mb"))},
        {"Metric": "Disk Usage", "Value": _mb(latest.get("disk_usage_mb"))},
        {"Metric": "Active Nodes", "Value": _count(latest.get("active_nodes"))},
        {"Metric": "Client Count", "Value": _count(latest.get("client_count"))},
        {"Metric": "Agent Count", "Value": _count(latest.get("agent_count"))},
    ]


def _all_chains_monitor_rows(analysis: dict[str, Any]) -> list[dict[str, str]]:
    usage = analysis["resource_usage"]
    return [
        {"Metric": "Total Chains", "Value": _count(analysis["total_chains"])},
        {"Metric": "Active Chains", "Value": _count(analysis["active_chains"])},
        {"Metric": "Total Memory Usage", "Value": _mb(usage["total_memory_mb"])},
        {"Metric": "Total Disk Usage", "Value": _mb(usage["total_disk_mb"])},
        {"Metric": "Total Clients", "Value": _count(usage["total_clients"])},
        {"Metric": "Total Agents", "Value": _count(usage["total_agents"])},
        {"Metric": "Total Alerts", "Value": analysis["alerts_summary"]["total_alerts"]},
        {"Metric": "Critical Alerts", "Value": analysis["alerts_summary"]["critical_alerts"]},
    ]


def _snapshot_monitor(ctx: click.Context, analytics: ChainAnalytics, chain_id: str | None) -> None:
    # Single snapshot
    asyncio.run(analytics.collect_all_metrics())
    fmt = _fmt(ctx, None)

    if chain_id:
        summary = analytics.get_chain_performance_summary(chain_id, 1)
        if not summary:
            abort(ctx, f"No data available for chain {chain_id}")
        output(_single_chain_monitor_rows(summary), fmt, title=f"Chain Monitor: {chain_id}")
    else:
        analysis = analytics.get_cross_chain_analysis()
        if not analysis:
            abort(ctx, "No analytics data available")
        output(_all_chains_monitor_rows(analysis), fmt, title="System Monitor")


@analytics.command(
    epilog="""Examples:

  aitbc analytics monitor --chain-id ait-mainnet

  aitbc analytics monitor --realtime --interval 10"""
)
@click.option("--realtime", is_flag=True, help="Real-time monitoring")
@click.option("--interval", type=int, default=30, help="Update interval in seconds")
@click.option("--chain-id", help="Monitor specific chain")
@click.pass_context
def monitor(ctx, realtime, interval, chain_id):
    """Monitor chain performance in real time or take a single snapshot."""
    # #3860: --interval had no type/ge check — "--interval 0" busy-looped
    # (and a string value crashed time.sleep). Same guard as the exchange
    # monitor (exchange/main.py).
    if interval < 1:
        abort(ctx, "--interval must be at least 1 second")
        return
    try:
        config = load_multichain_config()
        analytics = ChainAnalytics(config)

        if realtime:
            _realtime_monitor(analytics, interval, chain_id)
        else:
            _snapshot_monitor(ctx, analytics, chain_id)

    except CLIError:
        # abort() already printed the error once — do not wrap it again.
        raise
    except _OPS_ERRORS as e:
        abort(ctx, f"Error during monitoring: {str(e)}", from_exception=e)


@analytics.command(
    epilog="""Examples:

  aitbc analytics predict

  aitbc analytics predict --chain-id ait-mainnet --hours 6"""
)
@click.option("--chain-id", help="Specific chain ID for predictions")
@click.option("--hours", default=24, help="Prediction time horizon in hours")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def predict(ctx, chain_id, hours, format):
    """Predict future chain performance for a single chain or all chains."""
    try:
        config = load_multichain_config()
        analytics = ChainAnalytics(config)

        # Collect current metrics first
        asyncio.run(analytics.collect_all_metrics())

        if chain_id:
            # Single chain prediction
            predictions = asyncio.run(analytics.predict_chain_performance(chain_id, hours))

            if not predictions:
                abort(ctx, f"No prediction data available for chain {chain_id}")

            prediction_data = [
                {
                    "Metric": pred.metric,
                    "Predicted Value": f"{pred.predicted_value:.2f}",
                    "Confidence": f"{pred.confidence:.1%}",
                    "Time Horizon": f"{pred.time_horizon_hours}h",
                }
                for pred in predictions
            ]

            output(prediction_data, _fmt(ctx, format), title=f"Performance Predictions: {chain_id}")
        else:
            # All chains prediction
            analysis = analytics.get_cross_chain_analysis()
            all_predictions = {}

            for chain_id in analysis.get("performance_comparison", {}):
                predictions = asyncio.run(analytics.predict_chain_performance(chain_id, hours))
                if predictions:
                    all_predictions[chain_id] = predictions

            if not all_predictions:
                abort(ctx, "No prediction data available")

            # Format predictions for display
            prediction_data = []
            for chain_id, predictions in all_predictions.items():
                for pred in predictions:
                    prediction_data.append(
                        {
                            "Chain ID": chain_id,
                            "Metric": pred.metric,
                            "Predicted Value": f"{pred.predicted_value:.2f}",
                            "Confidence": f"{pred.confidence:.1%}",
                            "Time Horizon": f"{pred.time_horizon_hours}h",
                        }
                    )

            output(prediction_data, _fmt(ctx, format), title="Chain Performance Predictions")

    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(ctx, f"Error generating predictions: {str(e)}", from_exception=e)


@analytics.command(
    epilog="""Examples:

  aitbc analytics optimize

  aitbc analytics optimize --chain-id ait-mainnet"""
)
@click.option("--chain-id", help="Specific chain ID for recommendations")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def optimize(ctx, chain_id, format):
    """Get optimization recommendations for one chain or all chains."""
    try:
        config = load_multichain_config()
        analytics = ChainAnalytics(config)

        # Collect current metrics first
        asyncio.run(analytics.collect_all_metrics())

        if chain_id:
            # Single chain recommendations
            recommendations = analytics.get_optimization_recommendations(chain_id)

            if not recommendations:
                success(f"No optimization recommendations for chain {chain_id}")
                return

            recommendation_data = [
                {
                    "Type": rec["type"],
                    "Priority": rec["priority"],
                    "Issue": rec["issue"],
                    "Current Value": rec["current_value"],
                    "Recommended Action": rec["recommended_action"],
                    "Expected Improvement": rec["expected_improvement"],
                }
                for rec in recommendations
            ]

            output(recommendation_data, _fmt(ctx, format), title=f"Optimization Recommendations: {chain_id}")
        else:
            # All chains recommendations
            analysis = analytics.get_cross_chain_analysis()
            all_recommendations = {}

            for chain_id in analysis.get("performance_comparison", {}):
                recommendations = analytics.get_optimization_recommendations(chain_id)
                if recommendations:
                    all_recommendations[chain_id] = recommendations

            if not all_recommendations:
                success("No optimization recommendations available")
                return

            # Format recommendations for display
            recommendation_data = []
            for chain_id, recommendations in all_recommendations.items():
                for rec in recommendations:
                    recommendation_data.append(
                        {
                            "Chain ID": chain_id,
                            "Type": rec["type"],
                            "Priority": rec["priority"],
                            "Issue": rec["issue"],
                            "Current Value": rec["current_value"],
                            "Recommended Action": rec["recommended_action"],
                        }
                    )

            output(recommendation_data, _fmt(ctx, format), title="Chain Optimization Recommendations")

    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(ctx, f"Error getting optimization recommendations: {str(e)}", from_exception=e)


@analytics.command(
    epilog="""Examples:

  aitbc analytics alerts

  aitbc analytics alerts --severity critical --hours 6"""
)
@click.option("--severity", type=click.Choice(["all", "critical", "warning"]), default="all", help="Alert severity filter")
@click.option("--hours", default=24, help="Time range in hours")
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def alerts(ctx, severity, hours, format):
    """View performance alerts filtered by severity and time range.

    Alerts come only from live node metrics; when no configured node
    answers, the command reports that no sources were reachable instead of
    printing a misleading "No alerts found" (#2219)."""
    try:
        config = load_multichain_config()
        analytics = ChainAnalytics(config)

        # Collect current metrics first
        asyncio.run(analytics.collect_all_metrics())

        # Filter alerts
        cutoff_time = datetime.now() - timedelta(hours=hours)
        filtered_alerts = [alert for alert in analytics.alerts if alert.timestamp >= cutoff_time]

        if severity != "all":
            filtered_alerts = [a for a in filtered_alerts if a.severity == severity]

        if not filtered_alerts:
            # Judge THIS collection pass, not the persisted history file: a
            # run where every node failed must not look measured just
            # because yesterday's samples are on disk (#2412). Test doubles
            # without the attribute fall back to the history check.
            collected_live = getattr(analytics, "last_collect_live", analytics.has_live_metrics())
            if not collected_live:
                # Every configured node failed and only the synthetic
                # local-RPC fallback (or nothing) produced rows — "No alerts
                # found" would falsely imply the sources were checked (#2219).
                unreachable = sorted(nid for nid, ok in analytics.node_status.items() if ok != "reachable")
                detail = f"; unreachable: {', '.join(unreachable)}" if unreachable else ""
                warning(
                    f"No alerts evaluated — no reachable node sources{detail}. "
                    "Check `aitbc node list` and the multichain registry."
                )
            else:
                success("No alerts found")
            return

        alert_data = [
            {
                "Chain ID": alert.chain_id,
                "Type": alert.alert_type,
                "Severity": alert.severity,
                "Message": alert.message,
                "Current Value": f"{alert.current_value:.2f}",
                "Threshold": f"{alert.threshold:.2f}",
                "Time": alert.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            }
            for alert in filtered_alerts
        ]

        output(alert_data, _fmt(ctx, format), title=f"Performance Alerts (Last {hours}h)")

    except CLIError:
        raise
    except _OPS_ERRORS as e:
        abort(ctx, f"Error getting alerts: {str(e)}", from_exception=e)


@analytics.command(
    epilog="""Examples:

  aitbc analytics dashboard

  aitbc analytics dashboard --format json"""
)
@click.option("--format", type=click.Choice(["json"]), default="json", help="Output format")
@click.pass_context
def dashboard(ctx, format):
    """Export a complete dashboard data snapshot as JSON."""
    try:
        config = load_multichain_config()
        analytics = ChainAnalytics(config)

        # Collect current metrics
        asyncio.run(analytics.collect_all_metrics())

        # Get dashboard data
        dashboard_data = analytics.get_dashboard_data()

        if format == "json":
            import json

            click.echo(json.dumps(dashboard_data, indent=2, default=str))
        else:
            abort(ctx, "Dashboard data only available in JSON format")

    except _OPS_ERRORS as e:
        abort(ctx, f"Error getting dashboard data: {str(e)}", from_exception=e)
