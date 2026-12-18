"""CLI output and formatting helpers.

This module is intentionally dependency-light so that submodules (e.g.
``wallet_daemon_client``) can import ``error`` / ``success`` / ``warning``
without forcing the whole ``aitbc_cli.utils`` package to finish loading.
"""

import base64
import logging
from functools import update_wrapper
from typing import Any, cast

import click
from click import echo, secho

logger = logging.getLogger(__name__)


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, str | int | float | bool)


def _tabular_rows(message: Any) -> list[dict[str, Any]] | None:
    """Return ``message`` as a list of flat records, or None if it is not tabular.

    A table needs rows of scalars. Anything else -- a nested structure, a bare
    scalar, a ragged mix -- is rendered as JSON instead, which is the honest
    answer for data that has no columns.
    """
    if isinstance(message, dict):
        if all(_is_scalar(v) for v in message.values()):
            # A flat mapping is one record shown as Field/Value rather than as a
            # single very wide row.
            return [{"Field": k, "Value": v} for k, v in message.items()]
        return None
    if isinstance(message, list) and message:
        if all(isinstance(row, dict) and all(_is_scalar(v) for v in row.values()) for row in message):
            return cast(list[dict[str, Any]], message)
        if all(_is_scalar(row) for row in message):
            return [{"Value": row} for row in message]
    return None


def _render_csv(rows: list[dict[str, Any]], headers: list[str]) -> str:
    """Render flat records as CSV."""
    import csv
    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({h: row.get(h, "") for h in headers})
    return buf.getvalue().rstrip("\n")


def _render(message: Any, format: str, disable_numparse: bool = False) -> str:
    """Serialize structured data in the requested format.

    Until 2026-09-15 this function had a single branch for every format: the
    else-arm was commented "Table format -- just JSON for now". So `table`,
    `yaml` and `csv` were accepted by OUTPUT_FORMAT_OPTION on roughly every
    command in the CLI and all three silently produced JSON.
    """
    import json

    if format == "json":
        return json.dumps(message, indent=2, default=str)

    if format == "yaml":
        try:
            import yaml

            # #2530: safe_dump can't represent Decimal/datetime/Path — the
            # json format prints them via default=str, so normalise through
            # the same round trip first.
            normalised = json.loads(json.dumps(message, default=str))
            return cast(str, yaml.safe_dump(normalised, sort_keys=False, default_flow_style=False)).rstrip("\n")
        except ImportError:
            return json.dumps(message, indent=2, default=str)

    rows = _tabular_rows(message)
    if rows is None:
        # Not tabular: JSON is the only faithful rendering.
        return json.dumps(message, indent=2, default=str)

    # Union of keys in order of first appearance, so a row missing a field still
    # lines up under the right column instead of shifting the rest.
    headers: list[str] = []
    for row in rows:
        for key in row:
            if key not in headers:
                headers.append(key)

    if format == "csv":
        return _render_csv(rows, headers)

    try:
        from tabulate import tabulate
    except ImportError:
        return json.dumps(message, indent=2, default=str)

    body = [[row.get(h, "") for h in headers] for row in rows]
    return tabulate(body, headers=headers, tablefmt="grid", disable_numparse=disable_numparse)


def _status_stderr() -> bool:
    """Status labels go to stderr only when a json format is active, so
    piped `--output json` stdout stays parseable while table users keep
    the labels on stdout."""
    try:
        import click

        ctx = click.get_current_context(silent=True)
        while ctx is not None:
            obj = getattr(ctx, "obj", None)
            if isinstance(obj, dict) and obj.get("output_format") == "json":
                return True
            params = getattr(ctx, "params", None)
            # Leaf commands use two names for the same option: plain
            # ``--format`` lands in ``params["format"]`` while
            # OUTPUT_FORMAT_OPTION and ``--format "output_format"``
            # declarations land in ``params["output_format"]``.
            if isinstance(params, dict) and (params.get("format") == "json" or params.get("output_format") == "json"):
                return True
            ctx = ctx.parent
    # output routing must never break the command
    except Exception as e:  # noqa: BLE001
        logger.debug("output format detection failed: %s", type(e).__name__)
    return False


def output(message, format=None, title=None, *, disable_numparse: bool = False, **kwargs):
    """Print a regular output message (handles strings and structured data)

    ``disable_numparse`` keeps numeric-looking strings verbatim in table
    output — tabulate otherwise re-parses them as floats and small decimals
    render in scientific notation (e.g. ``1.26e-05`` instead of
    ``0.00001260``). Use it for pre-formatted fixed-decimal price/amount
    columns (#2204).
    """
    if not isinstance(message, str):
        message = _render(message, format or "table", disable_numparse=disable_numparse)
    # JSON/YAML/CSV output is meant to be machine-readable; do not wrap it in a title.
    if title and format not in ("json", "yaml", "csv"):
        echo(f"\n{title}")
        echo("=" * len(title))
    echo(message, **kwargs)


def error(message: str, **kwargs):
    """Print an error message in red"""
    kwargs.setdefault("err", _status_stderr())
    secho(message, fg="red", **kwargs)


def success(message: str, **kwargs):
    """Print a success message in green"""
    kwargs.setdefault("err", _status_stderr())
    secho(message, fg="green", **kwargs)


def info(message: str, **kwargs):
    """Print an info message in blue"""
    kwargs.setdefault("err", _status_stderr())
    secho(message, fg="blue", **kwargs)


def warning(message: str, **kwargs):
    """Print a warning message in yellow"""
    kwargs.setdefault("err", _status_stderr())
    secho(message, fg="yellow", **kwargs)


def encode_value(value: str, key: str | None = None) -> str:
    """Lightweight reversible encoding used for CLI compatibility."""
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def decode_value(encoded: str, key: str | None = None) -> str:
    """Reverse the lightweight compatibility encoding."""
    return base64.b64decode(encoded.encode("ascii")).decode("utf-8")


def setup_logging(verbosity: int, debug: bool = False) -> str:
    """Configure basic CLI logging for compatibility with the generated entrypoint."""
    if debug or verbosity >= 2:
        level = logging.DEBUG
        level_name = "DEBUG"
    elif verbosity == 1:
        level = logging.INFO
        level_name = "INFO"
    else:
        level = logging.WARNING
        level_name = "WARNING"

    logging.basicConfig(level=level, format="%(message)s")
    return level_name


def resolve_output_format(ctx, command_format: str | None = None) -> str:
    """Return the effective output format for a command.

    Command-level ``--format`` wins, then the global ``--output`` option stored
    in ``ctx.obj["output_format"]``, then the default ``table``.
    """
    if command_format:
        return command_format
    if ctx and ctx.obj:
        return cast(str, ctx.obj.get("output_format", "table"))
    return "table"


def OUTPUT_FORMAT_OPTION(command: Any | None = None, *, default: str | None = None) -> Any:
    """Decorator that adds ``--format`` / ``--output`` aliases to a command.

    Works as ``@OUTPUT_FORMAT_OPTION`` or as a click option factory.
    """

    def decorator(f):
        f = click.option(
            "--format",
            "output_format",
            default=default,
            type=click.Choice(["table", "json", "yaml", "csv"]),
            help="Output format",
        )(f)
        f = click.option(
            "--output",
            "output_format",
            default=default,
            type=click.Choice(["table", "json", "yaml", "csv"]),
            help="Output format (alias for --format)",
        )(f)
        return f

    if command is None:
        return decorator
    wrapped = decorator(command)
    # click.option returns the same function object, so wrapped is command
    # here — update_wrapper(f, f) would self-assign __wrapped__ and send
    # inspect.unwrap into a loop (#4851).
    return update_wrapper(wrapped, command) if wrapped is not command else wrapped
