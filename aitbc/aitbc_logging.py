"""
AITBC Logging Module
Centralized logging utilities for the AITBC project

Output format is fixed and deliberately not configurable: the console (systemd journal)
always gets `JournalFormatter`, and a rotating file, when one is configured, always gets
`StructuredFormatter`. Human-readable where a human reads it, JSON where a parser does.

That was decided in 1b81d840 ("switch systemd journal logging to compact human-readable
format"), which removed the conditional that chose between them. What it did not remove was
the way to ask for the other branch, so until V23-78 this module still offered three: a
`structured` flag on `setup_logger` and `configure_logging`, a `format_string` on the former,
and a `LOG_FORMAT` environment variable read by `_get_log_format`. None of the three had been
connected to anything since 19 June 2026. `LOG_FORMAT=json` was nevertheless set in five
systemd units and asserted by two release gates, which is the reason to delete a dead switch
rather than leave it lying around: people go on wiring things up to it.
"""

import json
import logging
import logging.handlers
import os
import re
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import constants
from .url_redact import redact_text


class JournalFormatter(logging.Formatter):
    """Compact human-readable formatter for systemd journal output.

    Produces clean output like:
        [INFO] [app.main] Starting Coordinator API
        [ERROR] [app.core.lifecycle] Database connection failed

    When the record carries an exception, the line gets the exception type and
    the first line of its message, redacted and capped at 200 characters. No
    traceback is written to the journal, to avoid multi-line spam.
    Use StructuredFormatter (file output) for full traceback capture.
    """

    def format(self, record: logging.LogRecord) -> str:
        # Do NOT clear record.exc_info/exc_text here. This method builds the
        # message directly and never calls super().format(), so the traceback is already
        # absent from *this* handler's output -- but a LogRecord is shared by every
        # handler on the logger, and configure_logging() registers the console
        # handler first. Clearing it here therefore blanked the traceback for the
        # file handler's StructuredFormatter too, so logger.exception() wrote a
        # message with no "exception" key anywhere. That defeated the split this
        # module's docstring describes: compact in the journal, full capture in
        # the file.
        # The message itself is redacted too: a ``logger.error("...: %s", e)``
        # carries no exc_info, so the exception-summary branch below never
        # runs — but ``str(e)`` can still embed a keyed URL (httpx
        # HTTPStatusError, provider errors). ETH-15 policy applies to every
        # byte that reaches the journal, not only traceback heads.
        msg = f"[{record.levelname}] [{record.name}] {redact_text(record.getMessage())}"
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            first = redact_text((str(exc).splitlines() or [""])[0])[:200]
            msg += f": {type(exc).__name__}"
            if first:
                msg += f": {first}"
        return msg


# Backward-compat alias: v0.5.11 renamed BlockchainTextFormatter → JournalFormatter.
# The alias is also exported from aitbc.log_utils; keep it here so direct
# importers of the canonical module don't break.
BlockchainTextFormatter = JournalFormatter


class StructuredFormatter(logging.Formatter):
    """Structured JSON formatter for log aggregation"""

    BLOCKCHAIN_FIELDS = (
        "chain_id",
        "supported_chains",
        "height",
        "hash",
        "proposer",
        "error",
        "request_id",
        "node_id",
        "service",
        "environment",
        "version",
        "correlation_id",
    )

    def __init__(self, include_timestamp: bool = True) -> None:
        """Initialize formatter with optional timestamp inclusion"""
        super().__init__()
        self.include_timestamp = include_timestamp

    def format(self, record: logging.LogRecord) -> str:
        """Format log record as structured JSON"""
        log_entry = {
            "level": record.levelname,
            "logger": record.name,
            # Same ETH-15 rule as the journal: no URL path/query/userinfo in
            # persisted logs, whether it arrived via the message or a
            # traceback (provider errors re-embed the keyed request URL).
            "message": redact_text(record.getMessage()),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
        }

        # Only include timestamp if configured (avoid duplicate with systemd journal)
        if self.include_timestamp:
            log_entry["timestamp"] = f"{datetime.now(UTC).isoformat().replace('+00:00', 'Z')}"

        # Add standard fields
        for f in self.BLOCKCHAIN_FIELDS:
            if hasattr(record, f):
                log_entry[f] = getattr(record, f)

        # Add extra fields if present
        if hasattr(record, "extra"):
            log_entry.update(record.extra)

        # Add exception info if present
        if record.exc_info:
            log_entry["exception"] = redact_text(self.formatException(record.exc_info))

        return json.dumps(log_entry)


def _get_log_level() -> int:
    """Get log level from environment"""
    return getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper())  # type: ignore[no-any-return]


_DEPLOYED_LOG_ROOT = "/var/log/aitbc"


def _is_deployed_log_root(path: Path) -> bool:
    real = os.path.realpath(path)
    return real == _DEPLOYED_LOG_ROOT or real.startswith(_DEPLOYED_LOG_ROOT + os.sep)


def _get_log_file_path(service_name: str) -> Path | None:
    """Resolve the rotating log file for a service, or None if it is unusable.

    `LOG_DIR` in the environment wins; otherwise fall back to `constants.LOG_DIR`
    (`/var/log/aitbc`, or `$AITBC_HOME/logs`). Only two units ever set `LOG_DIR`,
    so honouring the variable alone meant `to_file=True` silently produced no file
    for everything else -- the caller could not tell the difference between "file
    logging is off" and "file logging is on but went nowhere".

    Returns None rather than raising. This runs at import time in every service
    main, so an unwritable directory must degrade to journal-only logging, not
    abort startup.
    """
    log_dir = os.getenv("LOG_DIR") or str(constants.LOG_DIR)
    log_path = Path(log_dir)
    # Refuse relative/placeholder env values to avoid writing a log tree into
    # whatever directory happens to be the current working directory.
    if not log_path.is_absolute():
        return None
    # #4451: under pytest, never create files inside the deployed log tree.
    # Suites that run as root on live nodes otherwise leave root-owned
    # <service>/<service>.log files the aitbc units can no longer write (they
    # then fall back to the 1-day journal). This must run before mkdir — the
    # damage was the directory/file creation itself, not the handler. Tests
    # that exercise file logging point LOG_DIR at tmp_path, which is not
    # under /var/log/aitbc.
    if os.environ.get("PYTEST_VERSION") and _is_deployed_log_root(log_path):
        return None
    service_path = log_path / service_name
    try:
        service_path.mkdir(parents=True, exist_ok=True)
    except OSError:
        # No ReadWritePaths entry, read-only mount, wrong owner: log to the
        # journal only. Cannot report this through logging -- we are configuring it.
        return None
    if not os.access(service_path, os.W_OK):
        # mkdir(exist_ok=True) succeeds on a directory owned by someone else, so
        # existence is not permission. Services run as `aitbc`; anything that ran
        # this as root first leaves a root-owned directory behind, and without this
        # check the handler constructor below would raise PermissionError at import.
        return None
    return service_path / f"{service_name}.log"


def setup_logger(
    name: str,
    level: str = "INFO",
    service_name: str | None = None,
    to_file: bool = False,
    rotation: str = "daily",
    max_files: int = 7,
) -> logging.Logger:
    """Setup a logger with consistent formatting and optional file rotation.

    Which formatter is used is not configurable, by decision: console output is always
    `JournalFormatter` and file output is always `StructuredFormatter`. See the module
    docstring for why this function used to take `structured` and `format_string`.
    """
    logger = logging.getLogger(name)
    logger.setLevel(getattr(logging, level.upper()))

    if not logger.handlers:
        # Console handler
        console_handler = logging.StreamHandler(sys.stdout)

        # Console handler - compact human-readable for journal
        console_handler.setFormatter(JournalFormatter())
        logger.addHandler(console_handler)

        # File handler with rotation (JSON format with timestamps for log aggregation)
        if to_file and service_name:
            log_file = _get_log_file_path(service_name)
            if log_file:
                file_handler: logging.Handler
                try:
                    if rotation == "daily":
                        file_handler = logging.handlers.TimedRotatingFileHandler(
                            log_file, when="midnight", interval=1, backupCount=max_files, encoding="utf-8"
                        )
                    elif rotation == "size":
                        file_handler = logging.handlers.RotatingFileHandler(
                            log_file, maxBytes=10 * 1024 * 1024, backupCount=max_files, encoding="utf-8"
                        )
                    else:
                        file_handler = logging.FileHandler(log_file, encoding="utf-8")
                except OSError:
                    return logger  # console-only; see _get_log_file_path

                file_handler.setFormatter(StructuredFormatter(include_timestamp=True))
                logger.addHandler(file_handler)

    return logger


def get_logger(name: str) -> logging.Logger:
    """Get a logger instance.

    When a module is run directly (python -m foo.bar or python script.py),
    __name__ is '__main__' which produces unhelpful log output. Replace it
    with the actual module name inferred from sys.argv so logs show the
    real service name.
    """
    if name == "__main__":
        import sys

        argv = sys.argv if sys.argv else []
        if len(argv) >= 3 and argv[1] == "-m":
            # python -m bridge_monitor.main  ->  bridge_monitor
            name = argv[2].rsplit(".", 1)[0] if "." in argv[2] else argv[2]
        elif argv:
            # python /path/to/bridge_monitor/main.py  ->  bridge_monitor
            stem = Path(argv[0]).stem
            name = Path(argv[0]).parent.name if stem == "main" else stem
        else:
            name = "app"
    return logging.getLogger(name)


def get_blockchain_logger(name: str) -> logging.Logger:
    """Get a logger that reuses the shared AITBC log formatting."""
    logger = logging.getLogger(name)
    logger.setLevel(_get_log_level())
    return logger


def configure_uvicorn_logging() -> None:
    """Make uvicorn loggers reuse the shared AITBC log format.

    Renames uvicorn's internal loggers to cleaner names so journal output
    reads as [uvicorn] instead of the confusing [uvicorn.error] / [uvicorn.access].
    """
    # Map uvicorn's internal logger names to cleaner display names
    _UVICORN_LOGGER_RENAMES = {
        "uvicorn": "uvicorn",
        "uvicorn.error": "uvicorn",
        "uvicorn.access": "uvicorn.access",
    }

    for logger_name, display_name in _UVICORN_LOGGER_RENAMES.items():
        logger = logging.getLogger(logger_name)
        logger.propagate = True
        logger.handlers = []
        # Override the name shown in log output without breaking uvicorn's
        # internal references (it looks up loggers by original name)
        logger.name = display_name

    # Suppress uvicorn access logs — request logging is handled by
    # RequestIDMiddleware and PerformanceLoggingMiddleware which use
    # appropriate log levels (DEBUG for routine, WARNING for errors).
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


_HTTPX_STATUS_RE = re.compile(r'"HTTP/\d+(?:\.\d+)? (\d{3})[^"]*"')
_HTTPX_REQUEST_MARK = "HTTP Request:"


def _httpx_get_404_logging_enabled() -> bool:
    """True when GET-404 request lines should reach the journal after all.

    Default off (#4516): an expected-miss read is data, not an error, and its
    volume scales with backlog rather than failure — the settlement sweeper
    re-probing a stuck batch produced ~26 lines per 5-minute cycle on hub.
    Set ``AITBC_HTTPX_LOG_GET_404`` truthy for a debugging session that needs
    the lines; they then pass redacted at the emitted INFO level.
    """
    return os.getenv("AITBC_HTTPX_LOG_GET_404", "").strip().lower() in ("1", "true", "yes", "on")


class _HttpxStatusFilter(logging.Filter):
    """Gate httpx request logs: drop routine lines, keep errors — redacted.

    httpx logs every request at INFO with the full URL; a keyed RPC
    endpoint's credential path would land in the journal on every poll.
    Sub-400 lines are dropped entirely (routine noise), 4xx/5xx keep their
    upgrade to WARNING/ERROR but with the URL rewritten to scheme://host
    (the error signal survives without the credential path), and an
    'HTTP Request:' line the regex cannot parse is dropped rather than
    risk passing a URL (ETH-15).

    A GET that answers 404 is the same expected-miss shape the RPC server
    already logs below WARNING for account/tx/escrow lookups (#2430):
    "no such resource" on a read is data, not an error. Expected-miss volume
    scales with backlog, not failure — the settlement reconciler re-probing
    a stuck batch produced ~26 lines per 5-minute cycle on hub (#4516) — so
    the line is dropped entirely by default; ``AITBC_HTTPX_LOG_GET_404``
    re-enables it (redacted) for a debugging session. Every other 4xx keeps
    the WARNING upgrade.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        match = _HTTPX_STATUS_RE.search(msg)
        if match:
            try:
                status = int(match.group(1))
            except ValueError:
                status = -1
            if 400 <= status < 500:
                if status == 404 and self._is_get(msg):
                    if not _httpx_get_404_logging_enabled():
                        # Structural suppression (#4516 respin): mutating the
                        # record to DEBUG does NOT keep it out of the journal —
                        # handler levels are not re-tested during propagation
                        # and the journal handler is NOTSET, so the line still
                        # prints. Dropping the record here is the only shape
                        # that actually silences it.
                        return False
                    record.msg = redact_text(msg)
                    record.args = ()
                    return True
                record.levelno = logging.WARNING
                record.levelname = "WARNING"
            elif status >= 500:
                record.levelno = logging.ERROR
                record.levelname = "ERROR"
            else:
                # Routine success lines — the noisy ones carrying the URL.
                return False
            # Keep the error signal; rewrite the message so it can never
            # carry a URL path/query.
            record.msg = redact_text(msg)
            record.args = ()
            return True
        if _HTTPX_REQUEST_MARK in msg:
            return False
        return True

    @staticmethod
    def _is_get(msg: str) -> bool:
        """True when the request line's method is GET."""
        tail = msg.partition(_HTTPX_REQUEST_MARK)[2].strip()
        return tail.split(None, 1)[0].upper() == "GET" if tail else False


def configure_httpx_logging() -> None:
    """Attach the httpx request-line gate and quiet httpcore (ETH-15).

    The httpx logger's level is left alone: _HttpxStatusFilter does the
    dropping, so 4xx/5xx request lines still reach the journal at
    WARNING/ERROR (with the URL redacted) instead of disappearing at a
    WARNING-level logger — filters never see records below the level.
    httpcore's own request lines are DEBUG; WARNING silences them too.
    """
    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(f, _HttpxStatusFilter) for f in httpx_logger.filters):
        httpx_logger.addFilter(_HttpxStatusFilter())
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def configure_logging(
    level: str = "INFO",
    service_name: str | None = None,
    to_file: bool = False,
) -> None:
    """Configure root logging level and handlers.

    Console is always `JournalFormatter`, file is always `StructuredFormatter`; see the
    module docstring. This took a `structured` flag that has never been read.
    """
    configure_uvicorn_logging()
    configure_httpx_logging()
    root_logger = logging.getLogger()
    root_logger.setLevel(getattr(logging, level.upper()))

    # Clear existing handlers for clean configuration
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)

    # Console handler - use compact format for journal readability
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(JournalFormatter())
    root_logger.addHandler(console_handler)

    # File handler with rotation (JSON format with timestamps for log aggregation)
    if to_file and service_name:
        log_file = _get_log_file_path(service_name)
        if log_file is None:
            # Console handler is already attached, so this reaches the
            # journal — the whole point is that "file logging went nowhere"
            # must not be silent (#4048).
            logging.getLogger(__name__).warning(
                "file logging requested for service %r but no usable log path "
                "(LOG_DIR unset/unwritable) — continuing console/journal only",
                service_name,
            )
        else:
            try:
                file_handler = logging.handlers.TimedRotatingFileHandler(
                    log_file, when="midnight", interval=1, backupCount=7, encoding="utf-8"
                )
            except OSError as e:
                # Console-only rather than a service that will not start. Every caller
                # of this runs it at import time; see _get_log_file_path.
                logging.getLogger(__name__).warning(
                    "file logging to %s failed (%s) — continuing console/journal only", log_file, e
                )
                return
            file_handler.setFormatter(StructuredFormatter(include_timestamp=True))
            root_logger.addHandler(file_handler)


@contextmanager
def log_context(**kwargs: Any) -> Any:
    """Context manager for adding contextual information to logs"""
    logger = logging.getLogger()

    class ContextFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            for key, value in kwargs.items():
                setattr(record, key, value)
            return True

    context_filter = ContextFilter()
    logger.addFilter(context_filter)
    try:
        yield
    finally:
        logger.removeFilter(context_filter)


class LogContext:
    """Class for adding contextual information to logs across multiple calls"""

    def __init__(self, **kwargs: Any) -> None:
        self.context = kwargs

    def __enter__(self) -> Any:
        return log_context(**self.context).__enter__()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        pass
