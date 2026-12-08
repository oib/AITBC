"""Prometheus querying and alerting commands for AITBC CLI."""

from __future__ import annotations

import ipaddress
import json
import logging
import logging.handlers
import os
import re
import socket
from typing import cast
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import click
import httpx

from aitbc.aitbc_logging import configure_logging

from ..utils import output, success
from ..utils.http_client import get_logger
from ..utils.error_handling import CLIError, abort

logger = get_logger(__name__)

DEFAULT_PROMETHEUS_URL = "http://127.0.0.1:9090"
DEFAULT_ALERT_HISTORY_LIMIT = 50


def _prometheus_url(ctx: click.Context, url: str | None) -> str:
    """Resolve Prometheus URL from option, config, or default."""
    if url:
        return url.rstrip("/")
    config = ctx.obj.get("config")
    if config is not None:
        configured = getattr(config, "prometheus_url", None)
        if configured:
            return str(configured).rstrip("/")
    return DEFAULT_PROMETHEUS_URL


# One shared client for the watch loop: the module-level httpx.get builds a
# fresh Client (pool, TLS context, proxy resolution) per call and drops it
# after one request — in the 15s watch cadence that construction churn was
# the dominant allocator-fragmentation driver behind the watcher's monotone
# RSS growth (#4487). A shared client is also just correct for a polling
# loop. httpx sync Clients are thread-safe; the per-call timeout override
# below is a documented request-level httpx feature.
_SHARED_PROMETHEUS_CLIENT: httpx.Client | None = None


def _shared_prometheus_client() -> httpx.Client:
    global _SHARED_PROMETHEUS_CLIENT
    if _SHARED_PROMETHEUS_CLIENT is None:
        _SHARED_PROMETHEUS_CLIENT = httpx.Client()
    return _SHARED_PROMETHEUS_CLIENT


def _prometheus_get(url: str, path: str, params: dict[str, Any] | None = None, timeout: int = 10) -> dict[str, Any]:
    """Issue a GET against the Prometheus expression/admin API."""
    try:
        # One scalar bound used to cover every phase: a wedged connect could
        # sit inside the watch iteration for minutes and starve the systemd
        # watchdog even though "timeout=10" looked bounded. connect is capped
        # separately so a dead listener fails fast while a slow query still
        # gets the full read window.
        response = _shared_prometheus_client().get(
            f"{url}{path}",
            params=params,
            timeout=httpx.Timeout(
                connect=min(5.0, float(timeout)),
                read=float(timeout),
                write=min(10.0, float(timeout)),
                pool=min(5.0, float(timeout)),
            ),
        )
        response.raise_for_status()
        return cast(dict[str, Any], response.json())
    except httpx.RequestError as e:
        abort(None, f"Could not reach Prometheus at {url}: {e}")
        return {}
    except httpx.HTTPStatusError as e:
        abort(None, f"Prometheus returned {e.response.status_code}: {e}")
        return {}


@click.group(
    epilog="""Examples:

  aitbc prometheus targets

  aitbc prometheus query --expr 'up'"""
)
def prometheus():
    """Query Prometheus, inspect targets, rules, alerts, and validate configuration."""
    pass


@prometheus.command(
    epilog="""Examples:

  aitbc prometheus targets

  aitbc prometheus targets --prometheus-url http://127.0.0.1:9090"""
)
@click.option("--prometheus-url", default=None, help="Prometheus base URL (default: http://127.0.0.1:9090)")
@click.pass_context
def targets(ctx: click.Context, prometheus_url: str | None):
    """Show the health of every Prometheus scrape target."""
    url = _prometheus_url(ctx, prometheus_url)
    data = _prometheus_get(url, "/api/v1/targets")
    active = data.get("data", {}).get("activeTargets", [])
    dropped = data.get("data", {}).get("droppedTargets", [])

    result = {
        "targets": [
            {
                "job": t.get("labels", {}).get("job"),
                "instance": t.get("labels", {}).get("instance"),
                "health": t.get("health"),
                "last_error": t.get("lastError", ""),
            }
            for t in active
        ],
        "dropped_count": len(dropped),
    }
    output(result, ctx.obj["output_format"])


@prometheus.command(
    epilog="""Examples:

  aitbc prometheus rules

  aitbc prometheus rules --prometheus-url http://127.0.0.1:9090"""
)
@click.option("--prometheus-url", default=None, help="Prometheus base URL (default: http://127.0.0.1:9090)")
@click.pass_context
def rules(ctx: click.Context, prometheus_url: str | None):
    """List loaded Prometheus recording and alerting rules."""
    url = _prometheus_url(ctx, prometheus_url)
    data = _prometheus_get(url, "/api/v1/rules")
    result = []
    for group in data.get("data", {}).get("groups", []):
        result.append(
            {
                "name": group.get("name"),
                "file": group.get("file"),
                "rules": [r.get("name") for r in group.get("rules", [])],
            }
        )
    output({"groups": result}, ctx.obj["output_format"])


ALERT_LOG_MAX_BYTES = 5 * 1024 * 1024
ALERT_LOG_BACKUPS = 5


def _alert_id(alert: dict[str, Any]) -> str:
    labels = alert.get("labels", {})
    return f"{labels.get('alertname')}{json.dumps(labels, sort_keys=True)}"


def _emit_alert_changes(
    current: dict[str, Any],
    firing: dict[str, dict[str, Any]],
    silences: list[Any],
    now_mono: float,
    now_wall: datetime,
    remind_interval: float,
    first_poll: bool,
    event: Any,
) -> None:
    """Emit firing/resolved/still-firing events for one poll.

    Extracted so tests can drive the diff directly — the restart-sim
    case must fail when the state load is stubbed (WATCHER-REEMIT-1).
    """
    for alert_id, alert in current.items():
        silence = _silence_for(alert, silences, now_wall)
        state = firing.get(alert_id)
        if state is None:
            event(
                "prometheus_alert_firing",
                alert,
                via="startup" if first_poll else "transition",
                silenced=silence,
            )
            firing[alert_id] = {
                "alert": alert,
                "silenced": silence is not None,
                "last_notify": None if silence is not None else now_mono,
            }
            continue
        state["alert"] = alert
        if state["silenced"] and silence is None:
            event("prometheus_alert_firing", alert, via="silence_expired", silenced=None)
            state["last_notify"] = now_mono
        elif (
            silence is None
            and remind_interval > 0
            and state["last_notify"] is not None
            and now_mono - state["last_notify"] >= remind_interval
        ):
            event("prometheus_alert_still_firing", alert, via="reminder", silenced=None)
            state["last_notify"] = now_mono
        state["silenced"] = silence is not None
    for alert_id, prev in list(firing.items()):
        if alert_id in current:
            continue
        silence = _silence_for(prev["alert"], silences, now_wall)
        event("prometheus_alert_resolved", prev["alert"], via="transition", silenced=silence)
        firing.pop(alert_id)


def _load_firing_state(path: str) -> dict[str, dict[str, Any]]:
    """Hydrate the watcher's firing map from its persisted state file.

    A restart should keep quiet about alerts that were already firing:
    hydrating suppresses the "startup" re-emit for alerts the previous
    run already reported. last_notify stays None so reminders do not
    fire early for a hydrated alert either.
    """
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, RecursionError, ValueError):
        return {}
    if data.get("version") != 1:
        return {}
    return {
        alert_id: {"alert": entry["alert"], "silenced": bool(entry.get("silenced")), "last_notify": None}
        for alert_id, entry in data.get("firing", {}).items()
        if isinstance(entry, dict) and "alert" in entry
    }


def _save_firing_state(path: str, firing: dict[str, dict[str, Any]]) -> None:
    """Persist the firing map atomically beside the alert log."""
    target = Path(path)
    tmp = target.with_suffix(target.suffix + ".tmp")
    try:
        tmp.write_text(
            json.dumps(
                {"version": 1, "firing": {k: {"alert": v["alert"], "silenced": v["silenced"]} for k, v in firing.items()}}
            )
        )
        os.replace(tmp, target)
    except OSError as exc:
        logger.warning("firing-state file %s is not writable (%s); restart dedupe is degraded for this run", path, exc)


def _open_alert_log(path: str) -> logging.Logger | None:
    """A logger that writes bare alert-event lines, and nothing else, to ``path`` (rotated at 5 MiB, 5 backups).

    The service log of this watcher carries one httpx line per poll, so an alert event is easy to lose in it. This file
    is what an operator tails. An unwritable path degrades to the journal and the service log, with one warning.
    """
    try:
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=ALERT_LOG_MAX_BYTES, backupCount=ALERT_LOG_BACKUPS, encoding="utf-8"
        )
    except OSError as exc:
        logger.warning("alert log %s is not writable (%s); alerts go to the journal and the service log only", path, exc)
        return None
    handler.setFormatter(logging.Formatter("%(message)s"))
    alert_logger = logging.getLogger("aitbc.alert-events")
    alert_logger.propagate = False
    alert_logger.setLevel(logging.INFO)
    alert_logger.handlers = [handler]
    return alert_logger


def _seconds_since(active_at: str | None) -> int | None:
    if not active_at:
        return None
    try:
        started = datetime.fromisoformat(active_at)
    except ValueError:
        return None
    return int((datetime.now(UTC) - started).total_seconds())


def _silence_expired(entry: dict[str, Any], now: datetime) -> bool:
    until = entry.get("until")
    if not until:
        return False
    try:
        expires = datetime.fromisoformat(str(until).replace("Z", "+00:00"))
    except ValueError:
        # An unparseable "until" is a permanent silence rather than a broken one.
        return False
    return expires <= now


def _silence_for(alert: dict[str, Any], silences: list[dict[str, Any]], now: datetime) -> dict[str, Any] | None:
    """The first active silence entry matching this alert, if any.

    An entry needs a non-empty ``match`` -- alertname and/or a label subset -- so an
    accidental ``{"match": {}}`` cannot mute the whole fleet.
    """
    labels = alert.get("labels", {})
    for entry in silences:
        match = entry.get("match") or {}
        name = match.get("alertname")
        wanted = match.get("labels") or {}
        if not name and not wanted:
            continue
        if _silence_expired(entry, now):
            continue
        if name and name != labels.get("alertname"):
            continue
        if all(str(labels.get(key)) == str(value) for key, value in wanted.items()):
            return entry
    return None


def _load_silences(path: str | None, cache: dict[str, Any]) -> list[dict[str, Any]]:
    """Reload the silence file whenever its mtime changes.

    A missing file means "no silences"; a malformed one fails open -- silence
    problems must never mute alerts -- with one warning per broken state.
    """
    if not path:
        return []
    try:
        mtime: float | None = os.path.getmtime(path)
    except OSError:
        mtime = None
    if mtime is not None and mtime == cache.get("mtime"):
        return cast(list[dict[str, Any]], cache.get("entries") or [])
    cache["mtime"] = mtime
    entries: list[dict[str, Any]] = []
    if mtime is not None:
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            if isinstance(raw, list):
                entries = [e for e in raw if isinstance(e, dict)]
        except (OSError, ValueError) as exc:
            if not cache.get("warned"):
                logger.warning("silence file %s unreadable (%s); alerts are unsilenced", path, exc)
                cache["warned"] = True
        else:
            cache["warned"] = False
    cache["entries"] = entries
    return entries


# Notify-side watchdog budget: each POST attempt gets an explicit
# connect/read/write bound, and the whole pass stops spending attempts once
# _NOTIFY_BUDGET_SECONDS is spent. 60s sits far under the unit's
# WatchdogSec=300 window even with several configured URLs.
_NOTIFY_TIMEOUT = httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=3.0)
_NOTIFY_BUDGET_SECONDS = 60.0  # not-money: time/duration value, not an amount


def _notify(
    urls: tuple[str, ...],
    record: dict[str, Any],
    stats: dict[str, Any],
    *,
    notify_format: str = "json",
    topic: str = "aitbc-alerts",
    click_url: str = "https://hub.example.net/alerts.html",
    token: str | None = None,
) -> None:
    """POST the event to every notify URL, with one retry per URL.

    ``json`` posts the raw event record exactly as before; ``ntfy`` posts a
    whitelisted ntfy publish body (:func:`_ntfy_body`) — the record never
    leaves the process. The bearer token comes from the environment only and
    travels in the Authorization header, never in the URL, an argument, a log
    line or the event record. The ntfy server is deny-all, so in ntfy mode a
    missing token skips the push instead of firing a guaranteed-403 request.
    """
    if notify_format == "ntfy":
        body = _ntfy_body(record, topic, click_url)
    else:
        body = record
    headers = {"Authorization": f"Bearer {token}"} if token else None
    # Hard ceiling for the whole notification pass: worst case is
    # len(urls) x 2 attempts x the per-attempt timeout, which used to scale
    # with the configured URL list and could keep a watch iteration silent
    # for minutes on a saturated box. The budget stops spending attempts
    # once it is spent -- remaining deliveries are counted and logged, so
    # the gap is auditable instead of silent.
    deadline = time.monotonic() + _NOTIFY_BUDGET_SECONDS
    for notify_url in urls:
        if notify_format == "ntfy" and not token:
            stats["notify_errors"] = stats.get("notify_errors", 0) + 1
            logger.warning(
                "ntfy notify to %s skipped: AITBC_WATCH_NOTIFY_TOKEN is unset",
                notify_url.split("?", 1)[0],
            )
            continue
        for attempt in range(2):
            if time.monotonic() >= deadline:
                stats["notify_errors"] = stats.get("notify_errors", 0) + 1
                logger.warning(
                    "notify POST to %s skipped: %.0fs notify budget spent",
                    notify_url.split("?", 1)[0],
                    _NOTIFY_BUDGET_SECONDS,
                )
                break
            try:
                httpx.post(notify_url, json=body, headers=headers, timeout=_NOTIFY_TIMEOUT).raise_for_status()
                break
            # transport and HTTP failures are alike here
            except Exception as exc:  # noqa: BLE001
                if attempt == 1:
                    stats["notify_errors"] = stats.get("notify_errors", 0) + 1
                    # The logged URL drops any query/fragment and the exception
                    # text is redacted, so a token can never reach the journal
                    # even if one were ever embedded in the configured URL.
                    detail = str(exc).replace(token, "***") if token else str(exc)
                    logger.warning("notify POST to %s failed: %s", notify_url.split("?", 1)[0], detail)
            finally:
                # Ping after every attempt, success or failure: a notify pass
                # over several slow URLs is exactly the long step that used
                # to leave the watchdog unfed mid-iteration.
                _sd_notify_watchdog()


_NTFY_FLEET_HOSTS = {"hub", "hub1", "node0", "node1", "node2"}

_NTFY_STATE_TEXT = {
    "prometheus_watch_started": "watch started",
    "prometheus_alert_firing": "firing",
    "prometheus_alert_still_firing": "still firing",
    "prometheus_alert_resolved": "resolved",
}

_NTFY_TAGS = {
    "prometheus_watch_started": ["eyes"],
    "prometheus_alert_firing": ["rotating_light"],
    "prometheus_alert_still_firing": ["warning"],
    "prometheus_alert_resolved": ["white_check_mark"],
}

_NTFY_PRIORITY = {"critical": 5, "error": 4, "high": 4, "warning": 3, "info": 2}


def _ntfy_host(labels: dict[str, Any]) -> str:
    """Fleet host from an alert label, else the local hostname, else ``fleet``.

    Node-exporter targets are labelled with fleet names, but local services
    show up as ``localhost:PORT`` — for those the sending machine's own
    hostname is the only hint. Values outside the allowlist are never echoed.
    """
    for key in ("host", "instance", "node"):
        candidate = str(labels.get(key) or "").split(":", 1)[0]
        if candidate in _NTFY_FLEET_HOSTS:
            return candidate
    local = socket.gethostname().split(".", 1)[0]
    return local if local in _NTFY_FLEET_HOSTS else "fleet"


def _fmt_duration(seconds: float) -> str:
    s = int(seconds)
    hours, s = divmod(s, 3600)
    minutes, s = divmod(s, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{s:02d}s"
    if minutes:
        return f"{minutes}m{s:02d}s"
    return f"{s}s"


def _ntfy_body(record: dict[str, Any], topic: str, click_url: str) -> dict[str, Any]:
    """Whitelisted ntfy publish body — only name, host, severity, state and the click link.

    Everything else in the record (labels, annotations, summaries, instance
    addresses) stays on the host: the ntfy server is reachable from the
    internet, so nothing beyond this set is ever pushed (SD-2 hygiene rule).
    """
    event = str(record.get("event") or "")
    state = _NTFY_STATE_TEXT.get(event, "event")
    host = _ntfy_host(record.get("labels") or {})
    severity = record.get("severity")
    duration = ""
    seconds = record.get("duration_seconds")
    if event == "prometheus_alert_resolved" and isinstance(seconds, (int, float)):
        duration = f" after {_fmt_duration(seconds)}"
    message = " ".join(part for part in (str(severity).lower() if severity else "", f"{state}{duration}") if part)
    priority = 2 if event == "prometheus_alert_resolved" else _NTFY_PRIORITY.get(str(severity or "").lower(), 2)
    return {
        "topic": topic,
        "title": f"{record.get('alertname') or 'prometheus-watch'} on {host}",
        "message": message,
        "priority": priority,
        "tags": _NTFY_TAGS.get(event, ["information_source"]),
        "click": click_url,
    }


_SEVERITY_ORDER = {"info": 0, "warning": 1, "critical": 2}


def _severity_at_least(severity: str | None, floor: str | None) -> bool:
    """Whether a record's severity reaches the notify floor (SD-2).

    Alert records carry ``labels.severity``; lifecycle events like
    ``prometheus_watch_started`` carry none and are not alerts — they still
    notify so a watcher restart (a possible delivery gap) stays visible.
    Unset floor keeps the historical behaviour: everything is pushed.
    """
    if floor is None or severity is None:
        return True
    return _SEVERITY_ORDER.get(str(severity).lower(), 0) >= _SEVERITY_ORDER[floor.lower()]


def _write_metrics_file(path: str, gauges: dict[str, float], warn: dict[str, bool]) -> None:
    """Atomically write the watcher's own heartbeat as a node-exporter textfile.

    Written once per poll so ``time() - aitbc_prometheus_watch_poll_timestamp_seconds``
    exposes a dead watcher even while the events it would emit are absent.
    """
    lines = [
        "# HELP aitbc_prometheus_watch_poll_timestamp_seconds Unix time of the watcher's last poll attempt.",
        "# TYPE aitbc_prometheus_watch_poll_timestamp_seconds gauge",
        f"aitbc_prometheus_watch_poll_timestamp_seconds {gauges['poll_unix']}",
        "# HELP aitbc_prometheus_watch_prometheus_reachable Whether the last poll got an answer (1) or not (0).",
        "# TYPE aitbc_prometheus_watch_prometheus_reachable gauge",
        f"aitbc_prometheus_watch_prometheus_reachable {int(gauges['reachable'])}",
        "# HELP aitbc_prometheus_watch_firing Currently firing alerts, excluding silenced ones.",
        "# TYPE aitbc_prometheus_watch_firing gauge",
        f"aitbc_prometheus_watch_firing {int(gauges['firing'])}",
        "# HELP aitbc_prometheus_watch_silenced_firing Currently firing alerts suppressed by the silence file.",
        "# TYPE aitbc_prometheus_watch_silenced_firing gauge",
        f"aitbc_prometheus_watch_silenced_firing {int(gauges['silenced_firing'])}",
        "# HELP aitbc_prometheus_watch_notify_errors_total Cumulative failed webhook deliveries.",
        "# TYPE aitbc_prometheus_watch_notify_errors_total counter",
        f"aitbc_prometheus_watch_notify_errors_total {int(gauges['notify_errors'])}",
    ]
    try:
        fd, tmp = tempfile.mkstemp(dir=str(Path(path).parent), prefix=".watch-", suffix=".tmp")
        # mkstemp lands at 0600; node-exporter runs as the prometheus user and
        # must be able to read the finished file, so widen before the rename.
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
        warn["failed"] = False
    except OSError as exc:
        if not warn.get("failed"):
            logger.warning("metrics file %s is not writable (%s); heartbeat metrics disabled", path, exc)
            warn["failed"] = True


def _sd_notify_watchdog() -> None:
    """systemd watchdog ping; a no-op outside systemd (NOTIFY_SOCKET unset).

    Sent as a raw datagram from this process — a ``systemd-notify`` subprocess
    would send with the child's PID, which the unit's default
    ``NotifyAccess=main`` silently discards (seen live: watchdog killed the
    watcher every WatchdogSec on hub/node0).
    """
    sock_addr = os.environ.get("NOTIFY_SOCKET")
    if not sock_addr:
        return
    if sock_addr.startswith("@"):
        sock_addr = "\0" + sock_addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"WATCHDOG=1", sock_addr)
    except OSError:
        pass


_DURATION_RE = re.compile(r"^(\d+)([smhd])$")


def _parse_since(value: str | None) -> float | None:
    """Cutoff epoch seconds for ``--since``: a duration like 24h/30m or an ISO timestamp."""
    if not value:
        return None
    match = _DURATION_RE.match(value.strip())
    if match:
        unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
        return time.time() - int(match.group(1)) * unit
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise click.BadParameter(f"--since must be a duration like 24h or an ISO timestamp, got {value!r}") from None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.timestamp()


def _event_epoch(record: dict[str, Any]) -> float | None:
    """Epoch seconds of an alert-log record -- timestamp_unix if present, else the ISO field."""
    unix_ts = record.get("timestamp_unix")
    if isinstance(unix_ts, int | float):
        return float(unix_ts)
    raw = record.get("timestamp")
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.timestamp()


@prometheus.command(
    epilog="""Examples:

  aitbc prometheus alerts

  aitbc prometheus alerts --watch --interval 15

  aitbc prometheus alerts --watch --alert-log /var/log/aitbc/alerts.log \\
      --notify-url https://ops.example/hook --silence-file /etc/aitbc/silences.json"""
)
@click.option("--prometheus-url", default=None, help="Prometheus base URL (default: http://127.0.0.1:9090)")
@click.option("--watch", is_flag=True, help="Poll continuously and emit firing and resolved alerts")
@click.option(
    "--interval",
    type=int,
    default=15,
    envvar="AITBC_WATCH_INTERVAL",
    help="Poll interval in seconds (watch mode)",
)
@click.option(
    "--emit/--no-emit",
    default=True,
    help="Emit one structured log line per alert state change to stdout and the service log (watch mode)",
)
@click.option(
    "--alert-log",
    "alert_log_path",
    type=click.Path(dir_okay=False),
    default=None,
    envvar="AITBC_WATCH_ALERT_LOG",
    help="Also append every alert state change (firing, resolved) as one JSON line to this file, rotated at 5 MiB "
    "(watch mode)",
)
@click.option(
    "--notify-url",
    "notify_urls",
    multiple=True,
    envvar="AITBC_WATCH_NOTIFY_URL",
    help="POST every alert event as a JSON body to this webhook URL; repeatable (env: space-separated) (watch mode)",
)
@click.option(
    "--notify-format",
    "notify_format",
    type=click.Choice(["json", "ntfy"], case_sensitive=False),
    default="json",
    envvar="AITBC_WATCH_NOTIFY_FORMAT",
    help="Webhook body shape: 'json' posts the full event record (unchanged default); 'ntfy' posts an ntfy "
    "publish body built only from alert name, fleet host, severity, state and the click link (watch mode)",
)
@click.option(
    "--notify-topic",
    "notify_topic",
    default="aitbc-alerts",
    envvar="AITBC_WATCH_NOTIFY_TOPIC",
    help="ntfy topic for --notify-format=ntfy; travels inside the JSON body, never in the URL (watch mode)",
)
@click.option(
    "--notify-click",
    "notify_click",
    default="https://hub.example.net/alerts.html",
    envvar="AITBC_WATCH_NOTIFY_CLICK",
    help="Public link attached to ntfy notifications (watch mode)",
)
@click.option(
    "--notify-min-severity",
    "notify_min_severity",
    envvar="AITBC_WATCH_NOTIFY_MIN_SEVERITY",
    type=click.Choice(["info", "warning", "critical"], case_sensitive=False),
    default=None,
    help="Push only alerts at or above this severity; lower-severity alerts are still recorded to the alert log "
    "but not pushed. Non-alert lifecycle events (e.g. watch started) always notify (watch mode)",
)
@click.option(
    "--silence-file",
    "silence_file",
    type=click.Path(dir_okay=False),
    default=None,
    envvar="AITBC_WATCH_SILENCE_FILE",
    help='JSON silence list reloaded each poll, e.g. [{"match": {"alertname": "ServiceDown", "labels": {"instance": '
    '"x:9100"}}, "until": "2026-10-05T00:00:00Z", "reason": "maintenance"}]; silenced events are recorded but not '
    "notified (watch mode)",
)
@click.option(
    "--remind-interval",
    type=int,
    default=0,
    envvar="AITBC_WATCH_REMIND_INTERVAL",
    help="Re-emit and re-notify a still-firing alert every N seconds; 0 disables (watch mode)",
)
@click.option(
    "--metrics-file",
    "metrics_file",
    type=click.Path(dir_okay=False),
    default=None,
    envvar="AITBC_WATCH_METRICS_FILE",
    help="Write node-exporter textfile heartbeat metrics to this path every poll (watch mode)",
)
@click.pass_context
def alerts(
    ctx: click.Context,
    prometheus_url: str | None,
    watch: bool,
    interval: int,
    emit: bool,
    alert_log_path: str | None,
    notify_urls: tuple[str, ...],
    notify_format: str,
    notify_topic: str,
    notify_click: str,
    notify_min_severity: str | None,
    silence_file: str | None,
    remind_interval: int,
    metrics_file: str | None,
):
    """Show current Prometheus alerts.

    With --watch this becomes a long-lived mode (used by the watcher
    service) that keeps polling and reports alerts as they fire and
    resolve, with optional webhook notification and textfile metrics.
    Without it the command prints the current alerts once and exits.
    """
    url = _prometheus_url(ctx, prometheus_url)

    if not watch:
        raw_now = _fetch_alerts(url)
        output(_present_alerts(raw_now or []), ctx.obj["output_format"])
        return

    # Watch mode is the one path in this CLI that runs as a long-lived service
    # (aitbc-prometheus-watch), so it is the one path that should hold open a
    # rotating file in the service log tree. Configuring it above this line would
    # make every one-shot `aitbc prometheus alerts` -- run by whoever is at the
    # keyboard -- try to create /var/log/aitbc/prometheus-watch as them.
    configure_logging(level="INFO", service_name="prometheus-watch", to_file=True)
    alert_log = _open_alert_log(alert_log_path) if alert_log_path else None

    stats: dict[str, Any] = {"notify_errors": 0}

    # Alert state is tracked across polls: an alert is reported when it starts firing (again, if it had resolved) and
    # when it stops. A poll Prometheus did not answer changes nothing -- it must not read as "everything resolved".
    # firing maps alert_id -> {"alert": ..., "silenced": bool, "last_notify": monotonic|None}.
    # The map is hydrated from a state file beside the alert log so a
    # watcher restart does not re-emit every active alert as a fresh
    # "startup" event (WATCHER-REEMIT-1).
    state_path = alert_log_path + ".state" if alert_log_path else None
    watch_state: dict[str, Any] = {
        "alert_log": alert_log,
        "emit": emit,
        "notify_urls": notify_urls,
        "notify_format": notify_format,
        "notify_topic": notify_topic,
        "notify_click": notify_click,
        "notify_min_severity": notify_min_severity,
        "stats": stats,
        "state_path": state_path,
        "metrics_file": metrics_file,
        "metrics_warn": {},
        "silence_file": silence_file,
        "remind_interval": remind_interval,
        "firing": _load_firing_state(state_path) if state_path else {},
        "unreachable": False,
        "first_poll": True,
        "silence_cache": {"mtime": None, "entries": [], "warned": False},
        "interval": interval,
    }
    watch_state["event"] = lambda name, alert, **kwargs: _emit_watch_event(watch_state, name, alert, **kwargs)
    try:
        while True:
            _watch_iteration(ctx, url, watch_state)
    except KeyboardInterrupt:
        click.echo("\nWatch stopped")


def _emit_watch_event(
    w: dict[str, Any],
    name: str,
    alert: dict[str, Any] | None,
    *,
    via: str,
    silenced: dict[str, Any] | None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Record one watch event to the alert log/journal and push it unless silenced."""
    record: dict[str, Any] = {
        "event": name,
        "via": via,
        "timestamp": datetime.now(UTC).replace(tzinfo=None).isoformat(),
        "timestamp_unix": int(time.time()),
    }
    if alert is not None:
        labels = alert.get("labels", {})
        record.update(
            {
                "alertname": labels.get("alertname"),
                "state": "resolved" if name == "prometheus_alert_resolved" else "firing",
                "severity": labels.get("severity"),
                "summary": alert.get("annotations", {}).get("summary"),
                "description": alert.get("annotations", {}).get("description"),
                "labels": labels,
                "active_at": alert.get("activeAt"),
            }
        )
        if name == "prometheus_alert_resolved":
            record["duration_seconds"] = _seconds_since(alert.get("activeAt"))
    if silenced is not None:
        record["silenced"] = True
        if silenced.get("reason"):
            record["silence_reason"] = silenced["reason"]
    if extra:
        record.update(extra)
    line = json.dumps(record, sort_keys=True)
    alert_log = w["alert_log"]
    if alert_log is not None:
        alert_log.info(line)
    if w["emit"]:
        # Structured line for journalctl / external watchers.
        # Alert transitions (firing/resolved/reminders) are the alert signal
        # doing its job, not a service fault: they log at INFO so the
        # journal-errors scanner (WARNING+) does not count them as unit
        # warnings (#3124). Real watch/poll/notify failures stay at
        # WARNING/ERROR at their own call sites.
        click.echo(line, file=sys.stdout)
        logger.info(line)
    # A silence suppresses the push, not the record: the event still lands in
    # the alert log and the journal so "what happened" stays auditable.
    # The severity floor works the same way: below-floor alerts are logged
    # (the daily digest reads them) but never pushed.
    if silenced is None and _severity_at_least(record.get("severity"), w["notify_min_severity"]):
        _notify(
            w["notify_urls"],
            record,
            w["stats"],
            notify_format=w["notify_format"],
            topic=w["notify_topic"],
            click_url=w["notify_click"],
            # Env only -- the token is never an option, never in a URL and
            # never in a log line (AITBC_WATCH_NOTIFY_TOKEN).
            token=os.environ.get("AITBC_WATCH_NOTIFY_TOKEN"),
        )


def _fetch_alerts(url: str) -> list[dict[str, Any]] | None:
    """The alerts Prometheus reports, or None when it did not answer (which is not the same as "no alerts")."""
    data = _prometheus_get(url, "/api/v1/alerts")
    if data.get("status") != "success":
        return None
    return cast(list[dict[str, Any]], data.get("data", {}).get("alerts", []))


def _present_alerts(raw_alerts: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "alerts": [
            {
                "name": a.get("labels", {}).get("alertname"),
                "state": a.get("state"),
                "severity": a.get("labels", {}).get("severity"),
                "summary": a.get("annotations", {}).get("summary"),
                "description": a.get("annotations", {}).get("description"),
                "active_at": a.get("activeAt"),
                "labels": a.get("labels"),
            }
            for a in raw_alerts
        ],
        "firing": sum(1 for a in raw_alerts if a.get("state") == "firing"),
        "pending": sum(1 for a in raw_alerts if a.get("state") == "pending"),
        "checked_at": datetime.now(UTC).replace(tzinfo=None).isoformat(),
    }


def _watch_iteration(ctx: click.Context, url: str, w: dict[str, Any]) -> None:
    """One watch-loop poll: fetch, diff alert state, emit events, write metrics, sleep."""
    # Feed the watchdog at the top of every iteration, not only at
    # the bottom: under load one iteration used to exceed
    # WatchdogSec between end-of-loop pings and systemd SIGABRT'd
    # the watcher (21 restarts on hub during the 22 Oct OOM night).
    _sd_notify_watchdog()
    now_mono = time.monotonic()
    try:
        raw = _fetch_alerts(url)
    except CLIError as e:
        # _prometheus_get abort()s (exit 2) on a refused connection or
        # an HTTP error status. In watch mode that must be an
        # unanswered poll, not a process exit: the whole point of the
        # unreachable path below is to outlive a Prometheus outage,
        # and aborting here crash-looped the service every RestartSec
        # while Prometheus was down (Refs #1609). The one-shot
        # `alerts` command still aborts — it is outside this loop.
        logger.debug("prometheus poll failed, treating as unanswered: %s", e.message)
        raw = None
    # The Prometheus query is the iteration's first long step; ping
    # again once it returns so a slow query plus a slow notify pass
    # cannot chain into one silent window.
    _sd_notify_watchdog()
    if raw is None:
        if not w["unreachable"]:
            logger.warning("Prometheus did not answer; alert state is unknown until it does")
        w["unreachable"] = True
    else:
        _watch_alerts_poll(ctx, raw, now_mono, w)
    _sd_notify_watchdog()
    if w["metrics_file"]:
        _write_metrics_file(
            w["metrics_file"],
            {
                "poll_unix": float(time.time()),
                "reachable": 0.0 if w["unreachable"] else 1.0,
                "firing": float(sum(1 for s in w["firing"].values() if not s["silenced"])),
                "silenced_firing": float(sum(1 for s in w["firing"].values() if s["silenced"])),
                "notify_errors": float(w["stats"].get("notify_errors", 0)),
            },
            w["metrics_warn"],
        )
    time.sleep(w["interval"])


def _watch_alerts_poll(ctx: click.Context, raw: list[dict[str, Any]], now_mono: float, w: dict[str, Any]) -> None:
    """Handle one answered poll: reset outage state, emit alert diffs, save state."""
    if w["unreachable"]:
        logger.info("Prometheus answers again")
        # Restart the reminder clocks: an alert that survived an outage
        # should not burst a reminder the moment Prometheus is back.
        for tracked in w["firing"].values():
            tracked["last_notify"] = now_mono
    w["unreachable"] = False
    summary = _present_alerts(raw)
    if ctx.obj["output_format"] == "json":
        output(summary, "json")
    now_wall = datetime.now(UTC)
    silences = _load_silences(w["silence_file"], w["silence_cache"])
    current = {_alert_id(a): a for a in raw if a.get("state") == "firing"}
    if w["first_poll"]:
        w["event"](
            "prometheus_watch_started",
            None,
            via="startup",
            silenced=None,
            extra={
                "firing_count": len(current),
                "firing_alertnames": sorted({a.get("labels", {}).get("alertname") for a in current.values()}),
            },
        )
    _emit_alert_changes(
        current,
        w["firing"],
        silences,
        now_mono,
        now_wall,
        w["remind_interval"],
        w["first_poll"],
        w["event"],
    )
    if w["state_path"]:
        _save_firing_state(w["state_path"], w["firing"])
    w["first_poll"] = False


@prometheus.command(
    name="alert-history",
    epilog="""Examples:

  aitbc prometheus alert-history

  aitbc prometheus alert-history --since 24h --node node0

  aitbc prometheus alert-history --path /var/log/aitbc/alerts.log.1 --alertname ServiceDown""",
)
@click.option(
    "--path",
    "log_path",
    default="/var/log/aitbc/alerts.log",
    type=click.Path(dir_okay=False),
    help="Watcher alert log to read (default: the service's own log)",
)
@click.option(
    "--since",
    default=None,
    help="Only events newer than this: a duration like 30m/24h/7d or an ISO timestamp",
)
@click.option("--alertname", default=None, help="Substring match on the alert name")
@click.option(
    "--state",
    "state_filter",
    type=click.Choice(["firing", "resolved", "silenced"]),
    default=None,
    help="Only events in this state; 'silenced' selects events recorded under a silence",
)
@click.option(
    "--node",
    "node_filter",
    default=None,
    help="Only events whose labels.node (or labels.instance) matches this string",
)
@click.option(
    "--last",
    "last_n",
    type=int,
    default=None,
    help="Keep only the newest N matching events (default 50; 0 = no limit)",
)
@click.pass_context
def alert_history(
    ctx: click.Context,
    log_path: str,
    since: str | None,
    alertname: str | None,
    state_filter: str | None,
    node_filter: str | None,
    last_n: int | None,
):
    """Read the watcher's alert log: matching events plus the set still firing at end of log.

    A silenced event is recorded but never pushed, so this is the only place to see
    them. Rotated files can be read by passing them to --path.
    """
    path = Path(log_path)
    events = _read_alert_events(path)
    cutoff = _parse_since(since)

    matched_all = [e for e in events if _history_record_kept(e, cutoff, state_filter, alertname, node_filter)]
    # #2409: a bare call used to dump the whole log (~4 MB on node0) which
    # MCP clients reject. Default-cap the returned events; matched_events
    # still reports the true total and `truncated` flags the cap.
    limit = DEFAULT_ALERT_HISTORY_LIMIT if last_n is None else last_n
    matched = matched_all[-limit:] if limit and limit > 0 else matched_all

    # firing-now replays the identity-filtered stream and deliberately ignores
    # --since/--state: a resolve outside the window still clears its firing.
    firing_now = _firing_now(events, alertname, node_filter)

    output(
        {
            "path": str(path),
            "scanned_events": len(events),
            "matched_events": len(matched_all),
            "returned_events": len(matched),
            "limit": limit,
            "truncated": len(matched) < len(matched_all),
            "events": matched,
            "firing_now": [
                {
                    "alertname": record.get("alertname"),
                    "since": record.get("timestamp"),
                    "labels": record.get("labels"),
                    "silenced": bool(record.get("silenced")),
                }
                for record in firing_now.values()
            ],
        },
        ctx.obj["output_format"],
    )


def _read_alert_events(path: Path) -> list[dict[str, Any]]:
    """Parse JSON-lines alert events from the log; skips blanks and bad lines."""
    events: list[dict[str, Any]] = []
    if not path.exists():
        return events
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                events.append(record)
    return events


def _history_identity(record: dict[str, Any], alertname: str | None, node_filter: str | None) -> bool:
    """Filters that also scope the firing-now replay."""
    if alertname and alertname not in str(record.get("alertname") or ""):
        return False
    if node_filter:
        labels = record.get("labels") or {}
        if node_filter not in (str(labels.get("node") or ""), str(labels.get("instance") or "")):
            return False
    return True


def _history_record_kept(
    record: dict[str, Any],
    cutoff,
    state_filter: str | None,
    alertname: str | None,
    node_filter: str | None,
) -> bool:
    if not _history_identity(record, alertname, node_filter):
        return False
    if cutoff is not None:
        epoch = _event_epoch(record)
        if epoch is None or epoch < cutoff:
            return False
    if state_filter == "silenced":
        return record.get("silenced") is True
    if state_filter:
        return record.get("state") == state_filter
    return True


def _firing_now(events: list[dict[str, Any]], alertname: str | None, node_filter: str | None) -> dict[str, dict[str, Any]]:
    """Replay the identity-filtered stream to the set still firing at end of log."""
    firing_now: dict[str, dict[str, Any]] = {}
    for record in events:
        if not _history_identity(record, alertname, node_filter):
            continue
        name = record.get("event")
        if name not in ("prometheus_alert_firing", "prometheus_alert_resolved", "prometheus_alert_still_firing"):
            continue
        key = f"{record.get('alertname')}{json.dumps(record.get('labels') or {}, sort_keys=True)}"
        if name == "prometheus_alert_resolved":
            firing_now.pop(key, None)
        else:
            firing_now[key] = record
    return firing_now


@prometheus.command(
    epilog="""Examples:

  aitbc prometheus query --expr 'up'

  aitbc prometheus query --expr 'up' --prometheus-url http://127.0.0.1:9090"""
)
@click.option("--expr", "expr", required=True, help="The Expr.")
@click.option("--prometheus-url", default=None, help="Prometheus base URL (default: http://127.0.0.1:9090)")
@click.option("--time", default=None, help="Evaluation timestamp (RFC3339 or Unix)")
@click.option("--timeout", default=30, help="Query timeout in seconds")
@click.pass_context
def query(ctx: click.Context, expr: str, prometheus_url: str | None, time: str | None, timeout: int):
    """Run a PromQL query against Prometheus."""
    url = _prometheus_url(ctx, prometheus_url)
    params: dict[str, Any] = {"query": expr, "timeout": timeout}
    if time:
        params["time"] = time
    data = _prometheus_get(url, "/api/v1/query", params=params, timeout=timeout + 5)
    output(data.get("data", {}), ctx.obj["output_format"])


_METRIC_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_SAMPLE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+?)(?:\s+(-?\d+))?\s*$")
_LABEL_PAIR_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"')
DEFAULT_METRICS_URL = "http://127.0.0.1:9009/metrics"


def _is_loopback_url(url: str) -> bool:
    """True when the URL host is loopback only — the raw scrape stays on-node."""
    host = urlsplit(url).hostname
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _parse_sample_labels(text: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    for key, raw in _LABEL_PAIR_RE.findall(text or ""):
        labels[key] = raw.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
    return labels


def _parse_metric_value(text: str) -> int | Decimal | str:
    """Counters stay integers; other numerics stay Decimal — never float."""
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return Decimal(text)
    except InvalidOperation:
        return text


def _exposition_samples(text: str) -> tuple[list[dict[str, Any]], int]:
    """Parse Prometheus exposition text into samples; malformed lines are counted, not fatal."""
    samples: list[dict[str, Any]] = []
    bad = 0
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = _SAMPLE_RE.match(line)
        if not m:
            bad += 1
            continue
        sample: dict[str, Any] = {"name": m.group(1), "value": _parse_metric_value(m.group(3))}
        if m.group(2):
            sample["labels"] = _parse_sample_labels(m.group(2))
        if m.group(4) is not None:
            sample["timestamp_ms"] = int(m.group(4))
        samples.append(sample)
    return samples, bad


@prometheus.command(
    epilog="""Examples:

  aitbc prometheus metric --name v9_would_reject_total

  aitbc prometheus metric --name blockchain_bridge_pending_transfers --url http://127.0.0.1:8202/metrics"""
)
@click.option("--name", "metric_name", required=True, help="Exact metric name — ONE metric per call, no prefix match")
@click.option(
    "--url",
    "metrics_url",
    default=DEFAULT_METRICS_URL,
    help=f"Metrics exposition URL (default: {DEFAULT_METRICS_URL}; loopback only unless --allow-remote)",
)
@click.option(
    "--label",
    "label_filters",
    multiple=True,
    metavar="K=V",
    help="Keep only samples carrying this label pair (repeatable)",
)
@click.option(
    "--allow-remote",
    is_flag=True,
    help="Permit a non-loopback --url (the node's own endpoint is the intended source; MCP tools never set this)",
)
@click.option("--timeout", default=10, help="Request timeout in seconds")
@click.pass_context
def metric(
    ctx: click.Context,
    metric_name: str,
    metrics_url: str,
    label_filters: tuple[str, ...],
    allow_remote: bool,
    timeout: int,
):
    """Read ONE named metric straight from a node's own /metrics endpoint.

    This is the raw exposition the service exposes right now — not what
    Prometheus last scraped — so a counter bumped since the last scrape (or
    reset by a restart) reads truthfully. Exact name match only: ``foo_total``
    never returns ``foo_total_bucket``.
    """
    if not _METRIC_NAME_RE.match(metric_name):
        raise click.ClickException(f"invalid metric name: {metric_name!r}")
    if not _is_loopback_url(metrics_url) and not allow_remote:
        raise click.ClickException(
            f"--url {metrics_url} is not loopback — the node's own metrics endpoint is the only default source; "
            "pass --allow-remote to override"
        )
    wanted: dict[str, str] = {}
    for item in label_filters:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise click.ClickException(f"--label expects K=V, got {item!r}")
        wanted[key] = value

    try:
        response = httpx.get(metrics_url, timeout=timeout)
        response.raise_for_status()
    except httpx.RequestError as e:
        raise click.ClickException(f"could not reach metrics endpoint {metrics_url}: {e}") from e
    except httpx.HTTPStatusError as e:
        raise click.ClickException(f"metrics endpoint {metrics_url} returned {e.response.status_code}") from e

    samples, malformed = _exposition_samples(response.text)
    matched = [
        s for s in samples if s["name"] == metric_name and all(s.get("labels", {}).get(k) == v for k, v in wanted.items())
    ]
    output(
        {
            "name": metric_name,
            "url": metrics_url,
            "read_at": datetime.now(UTC).isoformat(),
            "samples": matched,
            "matched": len(matched),
            "malformed_lines": malformed,
            # #2409: a recording-rule or alert name (e.g.
            # aitbc_attestation_arrival_share) exists only inside Prometheus,
            # never in the node's raw exposition — matched=0 there is not
            # "metric absent", it is "wrong source". Say so instead of
            # leaving a bare zero that reads as dead telemetry.
            "note": (
                None
                if matched
                else "no series in this node's /metrics exposition — recording rules and alert names "
                "live in Prometheus, not here; try `prometheus query --expr <name>` or `prometheus alerts`"
            ),
        },
        ctx.obj["output_format"],
    )


@prometheus.command(
    epilog="""Examples:

  aitbc prometheus check

  aitbc prometheus check --config /etc/prometheus/prometheus.yml --rules /etc/prometheus/aitbc_rules.yml"""
)
@click.option("--config", "config_path", default="/etc/prometheus/prometheus.yml", help="Prometheus config file")
@click.option("--rules", "rules_path", default="/etc/prometheus/aitbc_rules.yml", help="Prometheus rules file")
@click.pass_context
def check(ctx: click.Context, config_path: str, rules_path: str):
    """Validate Prometheus config and rules with promtool."""
    config_file = Path(config_path)
    rules_file = Path(rules_path)
    results: dict[str, Any] = {"config": None, "rules": None}

    if config_file.exists():
        try:
            proc = subprocess.run(
                ["promtool", "check", "config", str(config_file)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            results["config"] = {"ok": proc.returncode == 0, "output": proc.stdout + proc.stderr}
        except FileNotFoundError:
            results["config"] = {"ok": False, "output": "promtool not found in PATH"}
        except subprocess.TimeoutExpired:
            results["config"] = {"ok": False, "output": "promtool timed out"}
    else:
        results["config"] = {"ok": False, "output": f"config not found: {config_file}"}

    if rules_file.exists():
        try:
            proc = subprocess.run(
                ["promtool", "check", "rules", str(rules_file)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            results["rules"] = {"ok": proc.returncode == 0, "output": proc.stdout + proc.stderr}
        except FileNotFoundError:
            results["rules"] = {"ok": False, "output": "promtool not found in PATH"}
        except subprocess.TimeoutExpired:
            results["rules"] = {"ok": False, "output": "promtool timed out"}
    else:
        results["rules"] = {"ok": False, "output": f"rules not found: {rules_file}"}

    all_ok = all(r["ok"] for r in results.values() if r is not None)
    output(results, ctx.obj["output_format"])
    if all_ok:
        success("Prometheus config and rules are valid")
    else:
        abort(None, "Prometheus config or rules validation failed")


@prometheus.command(
    epilog="""Examples:

  aitbc prometheus series

  aitbc prometheus series --prometheus-url http://127.0.0.1:9090"""
)
@click.option("--prometheus-url", default=None, help="Prometheus base URL (default: http://127.0.0.1:9090)")
@click.pass_context
def series(ctx: click.Context, prometheus_url: str | None):
    """Show the count of currently loaded metric series for cardinality."""
    url = _prometheus_url(ctx, prometheus_url)
    data = _prometheus_get(url, "/api/v1/label/__name__/values")
    names = data.get("data", [])
    output({"metric_names": len(names)}, ctx.obj["output_format"])
