"""CLI-EMPTY-ID-ACCEPTED-1 (#4905): ``--proposal-id ""`` / ``--grant-id ""``
passed ``required=True`` (which only rejects a *missing* option) and reached
URL interpolation — ``/v1/grants//vote`` -> 404, or a JSON-shape error on
``economics status``. Every ``--proposal-id``/``--grant-id`` option now uses
the NONEMPTY param type and fails with a plain usage error instead.
"""

import click
import pytest
from click.testing import CliRunner

import aitbc_cli.commands.economics as econ_mod
import aitbc_cli.commands.grant as grant_mod
import aitbc_cli.commands.governance as gov_mod
import aitbc_cli.commands.operations as ops_mod

_ID_PARAMS = ("proposal_id", "grant_id")


def _leaf_commands(group):
    for cmd in group.commands.values():
        if isinstance(cmd, click.Group):
            yield from _leaf_commands(cmd)
        elif isinstance(cmd, click.Command):
            yield cmd


def _all_commands():
    for mod in (econ_mod, grant_mod, gov_mod, ops_mod):
        for name in dir(mod):
            obj = getattr(mod, name)
            if isinstance(obj, click.Group):
                yield from _leaf_commands(obj)


def _dummy_value(param):
    t = param.type
    if isinstance(t, click.Choice):
        return next(iter(t.choices))
    if param.type.name in ("integer", "int"):
        return "1"
    if param.type.name in ("float",):
        return "1.0"
    if param.type.name == "decimal":
        return "1"
    return "x"


def _invoke_args(cmd, empty_param):
    """Args satisfying every required param, with ``empty_param`` set to ''."""
    args = []
    for param in cmd.params:
        if not isinstance(param, click.Option):
            continue
        if param.name == empty_param:
            args += [param.opts[0], ""]
        elif param.required:
            if param.is_flag or param.is_bool_flag:
                args.append(param.opts[0])
            else:
                args += [param.opts[0], _dummy_value(param)]
    return args


_CASES = []
for _cmd in _all_commands():
    for _param in _ID_PARAMS:
        if any(getattr(p, "name", None) == _param for p in _cmd.params):
            _CASES.append((_cmd, _param))


@pytest.mark.parametrize("cmd,param_name", _CASES, ids=lambda v: getattr(v, "name", str(v)))
def test_empty_id_is_a_usage_error(cmd, param_name):
    result = CliRunner().invoke(cmd, _invoke_args(cmd, param_name))
    assert result.exit_code == 2, f"{cmd.name}: exit {result.exit_code}: {result.output[:300]}"
    assert "must not be empty" in result.output


def test_nonempty_id_still_parses():
    """The type must not reject legitimate ids (whitespace is stripped)."""
    from aitbc_cli.utils.params import NONEMPTY

    assert NONEMPTY.convert(" prop-1 ", None, None) == "prop-1"
    with pytest.raises(click.UsageError):
        NONEMPTY.convert("   ", None, None)
