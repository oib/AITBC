"""
Tests for enhanced logging module
"""

import json
import logging
import os
from io import StringIO
import sys

import pytest


from aitbc import constants
from aitbc.aitbc_logging import (
    JournalFormatter,
    LogContext,
    StructuredFormatter,
    _get_log_file_path,
    _HttpxStatusFilter,
    configure_logging,
    get_logger,
    log_context,
    setup_logger,
)


class TestStructuredFormatter:
    """Test StructuredFormatter"""

    def test_structured_formatter_format(self):
        """Test formatting log record as structured JSON"""
        formatter = StructuredFormatter()

        record = logging.LogRecord(
            name="test_logger",
            level=logging.ERROR,
            pathname="/path/to/test.py",
            lineno=42,
            msg="Test message",
            args=(),
            exc_info=None,
        )

        formatted = formatter.format(record)
        log_entry = json.loads(formatted)

        assert log_entry["level"] == "ERROR"
        assert log_entry["logger"] == "test_logger"
        assert log_entry["message"] == "Test message"
        assert log_entry["module"] == "test"
        # Function name may be None in test context
        assert "function" in log_entry
        assert log_entry["line"] == 42
        assert "timestamp" in log_entry

    def test_timestamp_is_parseable_iso_3113(self):
        """#3113: timestamp must be a single ISO-8601 instant — offset OR
        'Z' suffix, never '+00:00Z' which fromisoformat/log parsers reject."""
        from datetime import datetime

        formatter = StructuredFormatter()
        record = logging.LogRecord(
            name="t",
            level=logging.INFO,
            pathname="/p.py",
            lineno=1,
            msg="m",
            args=(),
            exc_info=None,
        )
        ts = json.loads(formatter.format(record))["timestamp"]
        assert "+00:00Z" not in ts
        assert ts.endswith("Z")
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        assert parsed.tzinfo is not None

    def test_structured_formatter_with_exception(self):
        """Test formatting log record with exception"""
        formatter = StructuredFormatter()

        try:
            raise ValueError("Test exception")
        except ValueError:
            exc_info = sys.exc_info()

        record = logging.LogRecord(
            name="test_logger",
            level=logging.ERROR,
            pathname="/path/to/test.py",
            lineno=42,
            msg="Test message",
            args=(),
            exc_info=exc_info,
        )

        formatted = formatter.format(record)
        log_entry = json.loads(formatted)

        assert "exception" in log_entry
        assert log_entry["level"] == "ERROR"

    def test_structured_formatter_with_extra(self):
        """Test formatting log record with extra fields"""
        formatter = StructuredFormatter()

        record = logging.LogRecord(
            name="test_logger", level=logging.INFO, pathname="test.py", lineno=42, msg="Test message", args=(), exc_info=None
        )
        record.extra = {"custom_field": "custom_value"}

        formatted = formatter.format(record)
        log_entry = json.loads(formatted)

        assert log_entry["custom_field"] == "custom_value"


class TestSetupLogger:
    """Test setup_logger function"""

    def test_setup_logger_default(self):
        """Test setting up logger with default parameters"""
        logger = setup_logger("test_logger")

        assert logger.name == "test_logger"
        assert logger.level == logging.INFO
        assert len(logger.handlers) > 0

    def test_setup_logger_custom_level(self):
        """Test setting up logger with custom level"""
        logger = setup_logger("test_logger", level="DEBUG")

        assert logger.name == "test_logger"
        assert logger.level == logging.DEBUG

    def test_console_output_is_always_the_journal_formatter(self):
        """The console formatter is not selectable, and the parameters that offered to are gone.

        `setup_logger` used to take `structured` and `format_string`. Neither reached the
        console handler, or anything else: 1b81d840 removed the conditional they fed and left
        them in the signature, so from June 2026 on, a caller passing either got exactly the
        logger a caller passing nothing got. Both are deleted; this asserts the contract that
        replaced them (V23-78).
        """
        logging.getLogger("test_logger_console").handlers.clear()
        logger = setup_logger("test_logger_console")

        assert [type(h.formatter) for h in logger.handlers] == [JournalFormatter]

    def test_file_output_is_always_the_structured_formatter(self, tmp_path, monkeypatch):
        """The other half of that contract: a file gets JSON regardless, for aggregation."""
        monkeypatch.setenv("LOG_DIR", str(tmp_path))
        logging.getLogger("test_logger_file").handlers.clear()
        logger = setup_logger("test_logger_file", service_name="svc", to_file=True)

        assert [type(h.formatter) for h in logger.handlers] == [JournalFormatter, StructuredFormatter]

    def test_setup_logger_no_duplicate_handlers(self):
        """Test that setup_logger doesn't add duplicate handlers"""
        logger = setup_logger("test_logger")
        initial_handler_count = len(logger.handlers)

        # Call setup_logger again
        logger = setup_logger("test_logger")

        # Handler count should not increase
        assert len(logger.handlers) == initial_handler_count


class TestGetLogger:
    """Test get_logger function"""

    def test_get_logger(self):
        """Test getting logger instance"""
        logger = get_logger("test_logger")

        assert logger.name == "test_logger"
        assert isinstance(logger, logging.Logger)

    def test_get_logger_same_instance(self):
        """Test that get_logger returns same instance for same name"""
        logger1 = get_logger("test_logger")
        logger2 = get_logger("test_logger")

        assert logger1 is logger2


class TestConfigureLogging:
    """Test configure_logging function"""

    def test_configure_logging_default(self):
        """Test configuring root logging with default level"""
        configure_logging()

        root_logger = logging.getLogger()
        assert root_logger.level == logging.INFO

    def test_configure_logging_custom_level(self):
        """Test configuring root logging with custom level"""
        configure_logging(level="DEBUG")

        root_logger = logging.getLogger()
        assert root_logger.level == logging.DEBUG

    def test_configure_logging_replaces_root_handlers_with_the_journal_formatter(self):
        """Same contract at the root logger, which is what every service actually calls.

        This one took a `structured` flag too, equally unread. Note the clearing: unlike
        `setup_logger`, this replaces whatever handlers the root logger already had, so it is
        the last caller that wins.
        """
        logging.getLogger().addHandler(logging.StreamHandler(StringIO()))
        configure_logging()

        root_logger = logging.getLogger()
        assert root_logger.level == logging.INFO
        assert [type(h.formatter) for h in root_logger.handlers] == [JournalFormatter]

    def test_httpx_level_untouched_and_httpcore_quiet(self):
        """ETH-15: the httpx logger's level is left alone — INFO records
        must still reach _HttpxStatusFilter, which does the dropping.
        Setting WARNING instead would silently kill the 4xx/5xx signal."""
        configure_logging()
        httpx_logger = logging.getLogger("httpx")
        assert httpx_logger.isEnabledFor(logging.INFO)
        assert any(isinstance(f, _HttpxStatusFilter) for f in httpx_logger.filters)
        assert logging.getLogger("httpcore").level == logging.WARNING

    @staticmethod
    def _capture_module_log():
        """Handler on the aitbc_logging logger itself — configure_logging
        clears root handlers, so caplog would lose the record."""
        records = []

        class _ListHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        mod_logger = logging.getLogger("aitbc.aitbc_logging")
        handler = _ListHandler()
        mod_logger.addHandler(handler)
        return records, mod_logger, handler

    def test_to_file_without_usable_log_path_warns(self, monkeypatch):
        """#4048: a relative LOG_DIR makes _get_log_file_path return None —
        file logging silently became console-only. It must say so."""
        monkeypatch.setenv("LOG_DIR", "relative/not-absolute")
        records, mod_logger, handler = self._capture_module_log()
        try:
            configure_logging(level="INFO", service_name="svc-no-path", to_file=True)
        finally:
            mod_logger.removeHandler(handler)
        assert any("console/journal only" in r.getMessage() for r in records)

    def test_to_file_handler_failure_warns(self, monkeypatch, tmp_path):
        """#4048: an OSError constructing the rotating handler (e.g. a unit
        missing ReadWritePaths) must not be silent either."""
        monkeypatch.setenv("LOG_DIR", str(tmp_path))

        def _boom(*args, **kwargs):
            raise OSError("read-only file system")

        monkeypatch.setattr(logging.handlers, "TimedRotatingFileHandler", _boom)
        records, mod_logger, handler = self._capture_module_log()
        try:
            configure_logging(level="INFO", service_name="svc-handler-boom", to_file=True)
        finally:
            mod_logger.removeHandler(handler)
        assert any("console/journal only" in r.getMessage() for r in records)


class TestHttpxRequestLineGate:
    """ETH-15: _HttpxStatusFilter drops routine httpx request lines (they
    carry the full URL) and keeps 4xx/5xx at WARNING/ERROR — with the URL
    rewritten to scheme://host so a keyed path never reaches the journal."""

    _KEYED = "https://rpc.example.invalid/v3/FAKEKEY123?x=y"

    def _record(self, tail: str, method: str = "POST") -> logging.LogRecord:
        return logging.LogRecord(
            name="httpx",
            level=logging.INFO,
            pathname="httpx/_client.py",
            lineno=1025,
            msg=f"HTTP Request: {method} {self._KEYED} {tail}",
            args=None,
            exc_info=None,
        )

    def _formatted(self, record: logging.LogRecord) -> str:
        return JournalFormatter().format(record)

    def test_2xx_request_line_is_dropped(self):
        assert _HttpxStatusFilter().filter(self._record('"HTTP/1.1 200 OK"')) is False

    def test_5xx_is_error_and_url_redacted(self):
        record = self._record('"HTTP/1.1 500 Internal Server Error"')
        assert _HttpxStatusFilter().filter(record) is True
        assert record.levelno == logging.ERROR
        out = self._formatted(record)
        assert "FAKEKEY123" not in out
        assert "x=y" not in out
        assert "https://rpc.example.invalid" in out
        assert "500" in out

    def test_4xx_is_warning_and_url_redacted(self):
        record = self._record('"HTTP/1.1 404 Not Found"')
        assert _HttpxStatusFilter().filter(record) is True
        assert record.levelno == logging.WARNING
        out = self._formatted(record)
        assert "FAKEKEY123" not in out
        assert "x=y" not in out
        assert "https://rpc.example.invalid" in out

    def test_get_404_is_dropped_by_default(self, monkeypatch):
        """#4516 respin: the GET-404 line is dropped structurally. The first
        fix downgraded the record to DEBUG and returned True — cosmetic,
        because handler levels are not re-tested during propagation and the
        journal handler is NOTSET, so the line still printed (the Validator
        reproduced it on the landed commit). Only returning False silences
        the line."""
        monkeypatch.delenv("AITBC_HTTPX_LOG_GET_404", raising=False)
        assert _HttpxStatusFilter().filter(self._record('"HTTP/1.1 404 Not Found"', method="GET")) is False

    def test_get_404_passes_redacted_when_env_gated(self, monkeypatch):
        """The debugging escape hatch: AITBC_HTTPX_LOG_GET_404 truthy keeps
        the line — redacted, at the emitted INFO level, no level mutation."""
        monkeypatch.setenv("AITBC_HTTPX_LOG_GET_404", "true")
        record = self._record('"HTTP/1.1 404 Not Found"', method="GET")
        assert _HttpxStatusFilter().filter(record) is True
        assert record.levelno == logging.INFO
        out = self._formatted(record)
        assert "FAKEKEY123" not in out
        assert "x=y" not in out
        assert "https://rpc.example.invalid" in out

    def test_post_404_still_warns(self):
        """The INFO downgrade is GET-only — a mutation hitting a missing
        resource keeps the WARNING upgrade."""
        record = self._record('"HTTP/1.1 404 Not Found"', method="POST")
        assert _HttpxStatusFilter().filter(record) is True
        assert record.levelno == logging.WARNING

    def test_unparseable_request_line_is_dropped(self):
        """No status the regex can read — never pass a possible URL."""
        assert _HttpxStatusFilter().filter(self._record("<no status here>")) is False

    def test_non_request_httpx_lines_pass(self):
        record = self._record("")
        record.msg = "a non-request httpx message with no URL shape"
        assert _HttpxStatusFilter().filter(record) is True

    def test_other_loggers_untouched(self):
        """The gate is attached to the httpx logger only."""
        configure_logging()
        other = logging.getLogger("wallet_app.bridge.somewhere")
        assert not any(isinstance(f, _HttpxStatusFilter) for f in other.filters)


class TestLogContext:
    """Test log_context context manager"""

    def test_log_context_adds_context(self):
        """Test that log_context adds contextual information"""
        get_logger("test_logger")

        with log_context(user_id="test_user", request_id="test_request"):
            # Context should be added to logger
            pass

        # Context should be removed after exiting
        pass

    def test_log_context_with_logger_output(self):
        """Test log_context with actual logger output"""
        logger = setup_logger("test_logger", level="INFO")

        # Capture log output
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)

        with log_context(user_id="test_user"):
            logger.info("Test message with context")

        output = stream.getvalue()
        assert "Test message with context" in output

        # Clean up
        logger.removeHandler(handler)


class TestLogContextClass:
    """Test LogContext class"""

    def test_log_context_class_init(self):
        """Test initializing LogContext"""
        context = LogContext(user_id="test_user", request_id="test_request")

        assert context.context == {"user_id": "test_user", "request_id": "test_request"}

    def test_log_context_class_enter_exit(self):
        """Test LogContext context manager"""
        get_logger("test_logger")

        context = LogContext(user_id="test_user", request_id="test_request")

        with context:
            # Context should be active
            pass

        # Context should be removed after exiting
        pass

    def test_log_context_class_nested(self):
        """Test nested LogContext usage"""
        get_logger("test_logger")

        context1 = LogContext(user_id="user1")
        context2 = LogContext(request_id="req1")

        with context1:
            with context2:
                # Both contexts should be active
                pass

        # Contexts should be removed after exiting
        pass


class TestStructuredLoggingIntegration:
    """StructuredFormatter end to end, over a handler attached by hand.

    These used to pass `structured=True` to `setup_logger` and then attach their own handler
    carrying a `StructuredFormatter`, which is what every assertion below actually runs
    through — the flag changed nothing and its removal changes nothing here. Attaching the
    formatter explicitly is also how file output gets it, so this is the real path (V23-78).
    """

    def test_structured_logging_end_to_end(self):
        """Test end-to-end structured logging"""
        logger = setup_logger("test_logger", level="INFO")

        # Capture log output
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(StructuredFormatter())
        logger.addHandler(handler)

        logger.info("Test message")

        output = stream.getvalue()
        log_entry = json.loads(output)

        assert log_entry["level"] == "INFO"
        assert log_entry["message"] == "Test message"
        assert "timestamp" in log_entry

        # Clean up
        logger.removeHandler(handler)

    def test_structured_logging_with_context(self):
        """Test structured logging with contextual information"""
        logger = setup_logger("test_logger", level="INFO")

        # Capture log output
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(StructuredFormatter())
        logger.addHandler(handler)

        with log_context(user_id="test_user", request_id="test_request"):
            logger.info("Test message with context")

        output = stream.getvalue()
        log_entry = json.loads(output)

        assert log_entry["level"] == "INFO"
        assert log_entry["message"] == "Test message with context"
        assert "timestamp" in log_entry

        # Clean up
        logger.removeHandler(handler)

    def test_structured_logging_different_levels(self):
        """Test structured logging at different log levels"""
        logger = setup_logger("test_logger", level="DEBUG")

        # Capture log output
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(StructuredFormatter())
        logger.addHandler(handler)

        logger.debug("Debug message")
        logger.info("Info message")
        logger.warning("Warning message")
        logger.error("Error message")
        logger.critical("Critical message")

        output = stream.getvalue()
        lines = output.strip().split("\n")

        assert len(lines) == 5
        for line in lines:
            log_entry = json.loads(line)
            assert "level" in log_entry
            assert "message" in log_entry
            assert "timestamp" in log_entry

        # Clean up
        logger.removeHandler(handler)


class TestBackwardCompatibility:
    """Test backward compatibility with existing logging"""

    def test_traditional_logging_still_works(self):
        """Test that traditional logging still works"""
        logger = setup_logger("test_logger", level="INFO")

        # Capture log output
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(levelname)s - %(message)s"))
        logger.addHandler(handler)

        logger.info("Traditional message")

        output = stream.getvalue()
        assert "INFO - Traditional message" in output

        # Clean up
        logger.removeHandler(handler)


class TestTracebacksReachTheFile:
    """The journal/file split is only real if the file actually gets the traceback.

    `JournalFormatter.format()` used to clear `exc_info` and `exc_text` on the record
    it was handed. That looked local -- it returns an f-string and never calls
    `super().format()`, so its own output was unaffected either way -- but a LogRecord
    is shared by every handler on the logger, and `configure_logging` registers the
    console handler before the file handler. So the clearing ran first and the
    StructuredFormatter downstream saw `exc_info = None`, emitting JSON with no
    "exception" key. Every `logger.exception()` call on the fleet recorded a message
    and discarded the stack, which is what made 500s undiagnosable from the logs.
    """

    def test_journal_formatter_does_not_clear_exc_info(self):
        try:
            raise ValueError("boom")
        except ValueError:
            record = logging.LogRecord(
                name="t",
                level=logging.ERROR,
                pathname="t.py",
                lineno=1,
                msg="failed",
                args=(),
                exc_info=sys.exc_info(),
            )

        exc_info = record.exc_info
        record.exc_text = "synthetic cached traceback"

        out = JournalFormatter().format(record)

        # The journal line itself stays compact: one line, no traceback.
        assert out == "[ERROR] [t] failed: ValueError: boom"
        assert "Traceback" not in out
        # ...but the record must survive intact for the next handler.
        assert record.exc_info is exc_info
        assert record.exc_text == "synthetic cached traceback"
        assert record.exc_info is not None
        assert record.exc_info[0] is ValueError

    @pytest.mark.parametrize(
        ("message", "suffix"),
        [
            ("first line\nsecond line", ": ValueError: first line"),
            (
                "request https://alice:FAKESECRET@rpc.example.invalid:443/private?key=FAKE#fragment",
                ": ValueError: request https://rpc.example.invalid:443",
            ),
            ("", ": ValueError"),
            ("\nsecond line", ": ValueError"),
            ("x" * 250, ": ValueError: " + "x" * 200),
        ],
    )
    def test_journal_exception_summary_is_one_redacted_line(self, message, suffix):
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(JournalFormatter())
        logger = logging.Logger("journal-exception-test", level=logging.INFO)
        logger.addHandler(handler)
        try:
            try:
                raise ValueError(message)
            except ValueError:
                logger.exception("operation failed")
            assert stream.getvalue() == f"[ERROR] [journal-exception-test] operation failed{suffix}\n"
        finally:
            logger.removeHandler(handler)
            handler.close()

    def test_exception_survives_the_console_handler_and_reaches_the_json_file(self, tmp_path, monkeypatch):
        """The regression guard proper: both handlers, in the order configure_logging uses."""
        monkeypatch.setenv("LOG_DIR", str(tmp_path))
        logger = logging.getLogger("test_traceback_to_file")
        logger.handlers.clear()
        logger.propagate = False
        logger.setLevel(logging.INFO)

        console_stream = StringIO()
        console = logging.StreamHandler(console_stream)
        console.setFormatter(JournalFormatter())
        logger.addHandler(console)  # first, as configure_logging does

        log_file = tmp_path / "svc.log"
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(StructuredFormatter(include_timestamp=True))
        logger.addHandler(file_handler)

        try:
            try:
                raise ValueError("synthetic readiness failure")
            except ValueError:
                logger.exception("Readiness check failed")

            file_handler.flush()
            entry = json.loads(log_file.read_text().strip().splitlines()[-1])

            assert (
                console_stream.getvalue()
                == "[ERROR] [test_traceback_to_file] Readiness check failed: ValueError: synthetic readiness failure\n"
            )
            assert entry["message"] == "Readiness check failed"
            assert "exception" in entry, "traceback was lost before the file handler ran"
            assert "ValueError: synthetic readiness failure" in entry["exception"]
            assert "Traceback (most recent call last)" in entry["exception"]
        finally:
            logger.handlers.clear()
            file_handler.close()
            console.close()


class TestLogFilePathResolution:
    """`to_file=True` must not silently produce no file.

    Only `aitbc-miner` and `aitbc-monitoring` set `LOG_DIR` in their units, so honouring
    the environment variable alone meant every other service asked for file logging and
    got nothing, with no way to tell that apart from file logging being switched off.
    """

    def test_falls_back_to_constants_log_dir(self, tmp_path, monkeypatch):
        """With no LOG_DIR in the environment, the constant is used.

        `constants.LOG_DIR` is redirected at tmp_path rather than asserted against
        its real value, because `_get_log_file_path` creates the directory it
        returns. Reading the real constant here would have this test mkdir into
        `/var/log/aitbc` on whatever host runs it -- and as root, which leaves a
        root-owned directory that the `aitbc` service user then cannot write to.
        That is not hypothetical: an earlier revision of this test did exactly
        that on a live host.
        """
        monkeypatch.delenv("LOG_DIR", raising=False)
        monkeypatch.setattr(constants, "LOG_DIR", tmp_path)

        assert _get_log_file_path("svc") == tmp_path / "svc" / "svc.log"

    def test_env_var_wins_over_the_default(self, tmp_path, monkeypatch):
        monkeypatch.setenv("LOG_DIR", str(tmp_path))

        assert _get_log_file_path("svc") == tmp_path / "svc" / "svc.log"

    def test_relative_value_is_refused(self, monkeypatch):
        monkeypatch.setenv("LOG_DIR", "logs")

        assert _get_log_file_path("svc") is None

    def test_unwritable_directory_degrades_instead_of_raising(self, monkeypatch):
        """This runs at import time in every service main, so it must never abort startup."""
        monkeypatch.setenv("LOG_DIR", "/proc/aitbc-cannot-create-this")

        assert _get_log_file_path("svc") is None

    @pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses the permission bits being tested")
    def test_existing_but_unwritable_directory_is_refused(self, tmp_path, monkeypatch):
        """Existence is not permission.

        `mkdir(exist_ok=True)` succeeds on a directory owned by someone else, so the
        mkdir guard alone lets execution reach the handler constructor, which then
        raises PermissionError -- at import time, taking the service down. Services run
        as `aitbc`; anything that ran as root first leaves exactly this state behind.
        """
        monkeypatch.setenv("LOG_DIR", str(tmp_path))
        locked = tmp_path / "svc"
        locked.mkdir()
        locked.chmod(0o500)
        try:
            assert _get_log_file_path("svc") is None
        finally:
            locked.chmod(0o700)

    def test_pytest_never_writes_the_deployed_log_root(self, monkeypatch):
        """#4451: under pytest, LOG_DIR=/var/log/aitbc must degrade to journal-only.

        Root-run suites on live nodes were leaving root-owned
        <service>/<service>.log files the aitbc units could no longer write.
        PYTEST_VERSION is set for the whole pytest process, so this pin runs
        in the exact condition the guard targets — and asserts the refusal
        happens before mkdir (the directory itself was the damage).
        """
        monkeypatch.setenv("LOG_DIR", "/var/log/aitbc")
        assert _get_log_file_path("svc-4451-pin") is None

    def test_pytest_guard_is_scoped_to_the_deployed_root(self, tmp_path, monkeypatch):
        """The guard must not break ordinary tmp_path file logging under pytest."""
        monkeypatch.setenv("LOG_DIR", str(tmp_path))
        assert _get_log_file_path("svc") == tmp_path / "svc" / "svc.log"

    def test_deployed_root_guard_respects_a_remapped_root(self, tmp_path, monkeypatch):
        """Outside pytest the same path is allowed — pin both sides of PYTEST_VERSION."""
        fake_root = tmp_path / "var" / "log" / "aitbc"
        monkeypatch.setattr("aitbc.aitbc_logging._DEPLOYED_LOG_ROOT", str(fake_root))
        monkeypatch.setenv("LOG_DIR", str(fake_root))
        monkeypatch.delenv("PYTEST_VERSION", raising=False)
        assert _get_log_file_path("svc") == fake_root / "svc" / "svc.log"

    def test_root_conftest_redirects_plain_log_dir(self):
        """#4451: the repo-root conftest must move ambient LOG_DIR off deployed paths.

        `_get_log_file_path` prefers plain LOG_DIR over constants.LOG_DIR, so
        redirecting only AITBC_LOG_DIR left the leak open. Assert the env the
        test process actually inherited is scratch, not /var/log.
        """
        log_dir = os.environ.get("LOG_DIR", "")
        assert log_dir, "root conftest did not set LOG_DIR"
        assert not log_dir.startswith("/var/log"), f"LOG_DIR still points at live logs: {log_dir}"


class TestHttpxGet404JournalIntegration:
    """#4516 respin — integration proof over the real propagation chain.

    Mirrors production: the ``httpx`` logger carries the filter and
    propagates to a handler whose level is NOTSET (level 0), exactly like
    the journal console handler. The Validator falsified the first fix on
    precisely this chain: a DEBUG-mutated record still prints.
    """

    def _emit(self, method: str) -> str:
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        handler.setLevel(logging.NOTSET)  # the journal console handler's shape
        handler.setFormatter(JournalFormatter())
        httpx_logger = logging.getLogger("httpx")
        httpx_logger.addHandler(handler)
        try:
            httpx_logger.info(f'HTTP Request: {method} https://rpc.example.invalid/v3/FAKEKEY123?x=y "HTTP/1.1 404 Not Found"')
        finally:
            httpx_logger.removeHandler(handler)
        return stream.getvalue()

    def test_default_configuration_emits_no_journal_line(self, monkeypatch):
        monkeypatch.delenv("AITBC_HTTPX_LOG_GET_404", raising=False)
        configure_logging()  # attaches the filter, production shape
        assert self._emit("GET") == ""

    def test_env_gate_emits_the_redacted_line(self, monkeypatch):
        monkeypatch.setenv("AITBC_HTTPX_LOG_GET_404", "1")
        configure_logging()
        out = self._emit("GET")
        assert "404" in out
        assert "FAKEKEY123" not in out

    def test_post_404_still_emits_at_warning(self, monkeypatch):
        """The suppression is GET-404-only: a mutation hitting a missing
        resource keeps its journal line at WARNING."""
        monkeypatch.delenv("AITBC_HTTPX_LOG_GET_404", raising=False)
        configure_logging()
        out = self._emit("POST")
        assert "WARNING" in out
        assert "404" in out
