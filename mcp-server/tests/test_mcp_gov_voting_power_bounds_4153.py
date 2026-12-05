"""#4153 pins: ``voting_power`` inputs are bounded at every MCP surface.

Negative, NaN and infinite voting power must be rejected before it can reach
the coordinator: the mutating wrappers (``init_governance_profile`` /
``set_governance_voting_power``) and the generated CLI passthroughs
(``aitbc_governance_profile_init`` / ``aitbc_governance_profile_power``)
all carry ``ge=0`` + ``allow_inf_nan=False`` on the parameter, matching the
coordinator's ``VotingPowerRequest`` / ``ProfileInitRequest`` bounds.
"""

from __future__ import annotations

import sys
import typing
from pathlib import Path

MCP_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MCP_SERVER_DIR))

import aitbc_mcp_server as mcp_server  # noqa: E402

mcp_server._HOSTS_CONFIG = {
    "roles": {"hub": "hub", "customer": "node0", "shop": "node2"},
    "default_host": "hub",
    "ssh_user": "",
}

import aitbc_mcp_mutating_tools  # noqa: E402
import aitbc_mcp_cli_tools_generated_governance as generated_governance  # noqa: E402


def _param_metadata(fn: object, param: str) -> list[object]:
    """Flatten the pydantic constraint objects carried by one Annotated param."""
    hints = typing.get_type_hints(fn, include_extras=True)  # type: ignore[arg-type]
    ann = hints[param]
    metas: list[object] = list(getattr(ann, "__metadata__", ()))
    for meta in list(metas):
        metas.extend(getattr(meta, "metadata", []) or [])
    return metas


def _assert_bounded(fn: object, param: str = "voting_power") -> None:
    metas = _param_metadata(fn, param)
    ge_values = [getattr(m, "ge", None) for m in metas]
    inf_nan = [getattr(m, "allow_inf_nan", None) for m in metas]
    assert 0 in ge_values or 0.0 in ge_values, f"{fn.__name__}.{param} lacks ge=0: {metas}"
    assert False in inf_nan, f"{fn.__name__}.{param} lacks allow_inf_nan=False: {metas}"


def test_init_governance_profile_voting_power_bounded():
    _assert_bounded(aitbc_mcp_mutating_tools.init_governance_profile)


def test_set_governance_voting_power_bounded():
    _assert_bounded(aitbc_mcp_mutating_tools.set_governance_voting_power)


def test_generated_profile_init_voting_power_bounded():
    _assert_bounded(generated_governance.aitbc_governance_profile_init)


def test_generated_profile_power_voting_power_bounded():
    _assert_bounded(generated_governance.aitbc_governance_profile_power)


def test_field_extra_constraints_only_cover_profile_voting_power():
    """The generator override is deliberately narrow: sibling ``--voting-power``
    surfaces (``governance vote``) keep their own semantics and are not
    silently bound by this table."""
    import importlib.util

    generator_path = MCP_SERVER_DIR.parent / "scripts" / "dev" / "generate_mcp_cli_tools.py"
    spec = importlib.util.spec_from_file_location("generate_mcp_cli_tools", generator_path)
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)

    assert set(gen.FIELD_EXTRA_CONSTRAINTS) == {
        (("governance", "profile", "init"), "voting-power"),
        (("governance", "profile", "power"), "voting-power"),
    }
