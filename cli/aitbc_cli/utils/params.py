"""Shared Click parameter types for CLI arguments."""

from __future__ import annotations

from typing import Any

import click


class NonEmptyString(click.ParamType):
    """A string that must contain non-whitespace characters.

    ``required=True`` only rejects a *missing* option — ``--proposal-id ""``
    still passed an empty string through to URL interpolation
    (``/v1/grants//vote`` -> 404) or a confusing JSON-shape error (#4905).
    This type fails at parse time with a plain usage error instead.
    """

    name = "non-empty-string"

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> str:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                self.fail(f"{param.opts[0] if param else 'value'} must not be empty", param, ctx)
            return stripped
        return str(value)


NONEMPTY = NonEmptyString()
