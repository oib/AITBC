"""Regression pins for #4851: OUTPUT_FORMAT_OPTION must not self-wrap.

The bare ``@OUTPUT_FORMAT_OPTION`` form passes the callback as ``command``,
which used to run ``update_wrapper(decorator(command), command)``. Since
``click.option`` returns the same function object, that was
``update_wrapper(f, f)`` — self-assigning ``f.__wrapped__ = f`` and sending
``inspect.unwrap``/``getsource`` into a loop for every decorated command.
"""

import inspect

from aitbc_cli.utils.output import OUTPUT_FORMAT_OPTION


def test_bare_decorator_does_not_self_assign_wrapped():
    @OUTPUT_FORMAT_OPTION
    def cmd(output_format: str) -> str:
        return output_format

    assert getattr(cmd, "__wrapped__", None) is not cmd
    # unwrap terminates and getsource returns the real function source
    assert inspect.unwrap(cmd) is cmd
    assert "def cmd" in inspect.getsource(cmd)


def test_direct_call_form_does_not_self_assign_wrapped():
    def cmd(output_format: str) -> str:
        return output_format

    out = OUTPUT_FORMAT_OPTION(cmd)
    assert getattr(out, "__wrapped__", None) is not out
    assert inspect.unwrap(out) is out


def test_factory_form_still_returns_decorator():
    decorator = OUTPUT_FORMAT_OPTION()
    assert callable(decorator)

    @decorator
    def cmd(output_format: str) -> str:
        return output_format

    assert getattr(cmd, "__wrapped__", None) is not cmd
    opts = [opt for p in cmd.__click_params__ for opt in p.opts]
    assert "--format" in opts and "--output" in opts
