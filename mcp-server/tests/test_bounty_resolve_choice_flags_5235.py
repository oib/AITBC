"""#5235 (AUDIT-MCP-BOUNTY-RESOLVE-UNUSABLE-1): a same-name switch pair emits
the bare chosen spelling, never --pay=pay.

The generated `aitbc_bounty_resolve` tool could not work: the CLI declares
`--pay`/`--refund` as flag_value switches sharing the parameter `resolution`,
and the generator treated the first as a value option — every call stopped
with "Option '--pay' does not take a value". The generator now merges a
same-name flag_value set into one Literal choice and emits the bare chosen
spelling through `choice_flags`.

Done when: a test builds both commands with the tool and the CLI parser
accepts them with the right meaning.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# The venv's aitbc_cli comes from the DEPLOYED checkout (/opt/aitbc) — stale
# by design (the bounty resolve command is not live yet, which is exactly the
# auditor's "not live" note). The parser under test is the REPO tree's.
_REPO_CLI = str(Path(__file__).resolve().parent.parent.parent / "cli")
if _REPO_CLI not in sys.path:
    sys.path.insert(0, _REPO_CLI)

# aitbc_mcp_server must precede the tool modules: the circular import chain
# resolves only when the server module initializes first (pre-existing on main).
import aitbc_mcp_server  # noqa: E402,F401


def _built_command(resolution: str | None) -> str:
    import aitbc_mcp_cli_tools_generated_bounty as bounty_tools

    kwargs = {"bounty_id": "bounty-1", "dry_run": True}
    if resolution is not None:
        kwargs["resolution"] = resolution
    out = json.loads(bounty_tools.aitbc_bounty_resolve(**kwargs))
    command = out.get("command") or (out.get("dry_run") or {}).get("command") or ""
    assert command, f"no command in tool output: {out}"
    return command


def _parse_as_cli(command: str) -> dict:
    """Feed the command's resolve tokens to the REAL Click parser."""
    from aitbc_cli.commands.bounty import bounty

    tokens = shlex.split(command)
    idx = tokens.index("resolve")
    leaf_tokens = tokens[idx + 1 :]
    # strip the leaf-ineligible global/group spellings for this parse —
    # the point under test is the leaf's own option surface
    cmd = bounty.commands["resolve"]
    import click

    try:
        with cmd.make_context("resolve", leaf_tokens, resilient_parsing=False) as ctx:
            return dict(ctx.params)
    except click.UsageError as e:
        raise AssertionError(f"the CLI parser rejects the built command: {e}") from e


def test_p1_pay_resolution_builds_bare_pay_and_parses():
    """The audit verbatim: resolution='pay' must emit bare --pay, and the
    real CLI parser reads resolution='pay' back."""
    command = _built_command("pay")
    assert "--pay" in shlex.split(command), command
    assert "--pay=" not in command, f"the pre-fix shape: {command}"
    params = _parse_as_cli(command)
    assert params.get("resolution") == "pay", params


def test_p2_refund_resolution_builds_bare_refund_and_parses():
    """The other side of the pair — the auditor's second error row."""
    command = _built_command("refund")
    tokens = shlex.split(command)
    assert "--refund" in tokens, command
    assert "--refund=" not in command and "--pay" not in tokens, command
    params = _parse_as_cli(command)
    assert params.get("resolution") == "refund", params


def test_p3_no_resolution_emits_neither_flag_control():
    """Control: omitting the choice emits neither spelling — the CLI's own
    exactly-one check is the validation surface, not a fabricated default."""
    command = _built_command(None)
    tokens = shlex.split(command)
    assert "--pay" not in tokens and "--refund" not in tokens, command


def test_p4_every_cli_choice_set_is_merged_by_the_generator():
    """The hole class, not just the instance: every same-name flag_value
    set in the CLI tree must surface as a merged choice_flags emission —
    the generator's generic contract, pinned against regression."""
    scripts_dir = Path(__file__).resolve().parent.parent.parent / "scripts" / "dev"
    sys.path.insert(0, str(scripts_dir))
    import generate_mcp_cli_tools as gen  # noqa: E402

    found = []
    from aitbc_cli.core.main import cli

    def walk(group, path=()):
        for name, cmd in group.commands.items():
            if hasattr(cmd, "commands"):
                yield from walk(cmd, path + (name,))
            else:
                yield path + (name,), cmd

    sets = 0
    for path, cmd in walk(cli):
        choice_sets = gen._choice_flag_sets(cmd)
        for pname, members in choice_sets.items():
            sets += 1
            spec = gen._parse_choice_flag_set(pname, members, 0, set())
            assert spec is not None, f"{path}: choice set {pname} yielded no spec"
            assert spec.get("choice_flags"), f"{path}: spec carries no choice_flags map"
            values = set(spec["choice_flags"])
            expected = {str(getattr(m, "flag_value", "")) for m in members}
            assert values == expected, f"{path}: map {values} misses spellings {expected}"
            found.append((path, pname))
    assert sets >= 1, "the bounty resolve pair must be found — the guard lost its subject"
