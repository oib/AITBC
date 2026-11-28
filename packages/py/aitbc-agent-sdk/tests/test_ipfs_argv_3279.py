"""#3279 pins: ipfs.py argv must match the real ``aitbc ipfs``/``aitbc market``
click tree.

- ``ipfs download``/``pin`` take ``--cid`` (no positional cid argument)
- ``market download`` takes ``--output-path`` for the file (``--output`` is
  the format alias there) and every market call needs ``--format json`` so
  CommandExecutor can parse the envelope
"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aitbc_agent.ipfs import IPFSOperations  # noqa: E402


def _click_opts(command) -> set[str]:
    """All option strings a click command accepts (--cid, --no-pin, ...)."""
    opts: set[str] = set()
    for param in command.params:
        opts.update(getattr(param, "opts", []))
        opts.update(getattr(param, "secondary_opts", []))
    return opts


def _assert_argv_against_click(argv: list[str], group, subcommand_name: str) -> None:
    """Every --flag in argv must be a real option on the resolved command.

    ``argv`` is the token list after the ``aitbc`` binary itself.
    """
    pytest.importorskip("aitbc_cli")
    sub = group.commands[subcommand_name]
    group_opts = _click_opts(group)
    sub_opts = _click_opts(sub)
    [t for t in argv if t.startswith("--")]
    # Group-level flags (e.g. market --wallet) may appear before the
    # subcommand name; everything else must be a subcommand option.
    before_sub = argv[: argv.index(subcommand_name)] if subcommand_name in argv else []
    after_sub = argv[argv.index(subcommand_name) + 1 :] if subcommand_name in argv else argv
    for tok in before_sub:
        if tok.startswith("--"):
            assert tok in group_opts, f"{tok} not a {group.name} group option"
    for tok in after_sub:
        if tok.startswith("--"):
            assert tok in sub_opts, f"{tok} not an option of '{subcommand_name}'"


@pytest.fixture(scope="module")
def click_groups():
    pytest.importorskip("aitbc_cli")
    from aitbc_cli.commands.ipfs import ipfs
    from aitbc_cli.commands.market._group import market

    return {"ipfs": ipfs, "market": market}


def _ops() -> IPFSOperations:
    ops = IPFSOperations(cli_path="aitbc")
    ops.executor = MagicMock()
    ops.executor.execute_command = MagicMock(return_value={"success": True, "data": {}})
    ops.executor.execute_command_async = AsyncMock(return_value={"success": True, "data": {}})
    return ops


class TestIpfsArgv:
    def test_download_uses_cid_flag(self):
        ops = _ops()
        ops.executor.execute_command.return_value = {
            "success": True,
            "data": {"file_path": "/tmp/x"},
        }
        try:
            ops.retrieve_ipfs("QmCid", "/tmp/out")
        except OSError:
            pass  # file may not exist; argv is what matters
        args = ops.executor.execute_command.call_args[0][1]
        # cid must be a --cid option value, not a bare positional
        assert args[:2] == ["download", "--cid"]
        assert args[2] == "QmCid"
        assert "--output" in args and "/tmp/out" in args

    def test_pin_uses_cid_flag(self):
        ops = _ops()
        ops.executor.execute_command.return_value = {"success": True, "data": {"pinned": True}}
        ops.pin_ipfs("QmCid")
        args = ops.executor.execute_command.call_args[0][1]
        assert args == ["pin", "--cid", "QmCid"]

    def test_download_async_uses_cid_flag(self):
        ops = _ops()
        ops.executor.execute_command_async.return_value = {
            "success": True,
            "data": {"file_path": "/tmp/x"},
        }

        async def _run():
            try:
                await ops.retrieve_ipfs_async("QmCid")
            except OSError:
                pass

        asyncio.run(_run())
        args = ops.executor.execute_command_async.call_args[0][1]
        assert args[:2] == ["download", "--cid"]


class TestMarketArgv:
    def test_download_uses_output_path_and_format(self):
        ops = _ops()
        ops.executor.execute_command.return_value = {
            "success": True,
            "data": {"file_path": "/tmp/m"},
        }
        try:
            ops.download_market_ipfs(cid="QmX", output_path="/tmp/m")
        except OSError:
            pass
        command, args = ops.executor.execute_command.call_args[0]
        assert command == "market"
        assert "--output-path" in args and "/tmp/m" in args
        assert "--output" not in args  # --output is the format alias on market download
        assert args[-2:] == ["--format", "json"]

    def test_download_async_output_path_and_format(self):
        ops = _ops()
        ops.executor.execute_command_async.return_value = {
            "success": True,
            "data": {"file_path": "/tmp/m"},
        }

        async def _run():
            try:
                await ops.download_market_ipfs_async(rental_id="r1", output_path="/tmp/m")
            except OSError:
                pass

        asyncio.run(_run())
        args = ops.executor.execute_command_async.call_args[0][1]
        assert "--output-path" in args
        assert "--output" not in args
        assert args[-2:] == ["--format", "json"]

    def test_host_passes_format_json(self):
        ops = _ops()
        ops.host_market_ipfs("offer1", "QmCid", days=3, wallet="w1")
        command, args = ops.executor.execute_command.call_args[0]
        assert command == ["market", "--wallet", "w1", "host"]
        assert args[-2:] == ["--format", "json"]
        assert "--offer-id-or-plugin-id" in args and "offer1" in args
        assert "--cid-or-file" in args and "QmCid" in args

    def test_host_async_passes_format_json(self):
        ops = _ops()

        async def _run():
            await ops.host_market_ipfs_async("offer1", "QmCid", pin=False)

        asyncio.run(_run())
        command, args = ops.executor.execute_command_async.call_args[0]
        assert command == ["market", "--wallet", "genesis", "host"]
        assert "--no-pin" in args
        assert args[-2:] == ["--format", "json"]

    def test_jobs_and_cancel_pass_format_json(self):
        ops = _ops()
        ops.list_market_ipfs_jobs(service_type="ipfs", state="active")
        args = ops.executor.execute_command.call_args[0][1]
        assert args == ["jobs", "--service-type", "ipfs", "--state", "active", "--format", "json"]

        ops.cancel_market_ipfs_job("job9", reason="buyer_requested")
        args = ops.executor.execute_command.call_args[0][1]
        assert args == ["cancel", "--job-id", "job9", "--reason", "buyer_requested", "--format", "json"]

    def test_jobs_and_cancel_async_format_json(self):
        ops = _ops()

        async def _run():
            await ops.list_market_ipfs_jobs_async()
            await ops.cancel_market_ipfs_job_async("job9")

        asyncio.run(_run())
        calls = ops.executor.execute_command_async.call_args_list
        assert calls[0][0][1][-2:] == ["--format", "json"]
        assert calls[1][0][1][-2:] == ["--format", "json"]


class TestArgvAgainstClickTree:
    """Every flag the SDK emits must exist on the real click command."""

    def _argv(self, call_args) -> list[str]:
        command, args = call_args[0]
        parts = list(command) if isinstance(command, list) else command.split()
        return parts + list(args)

    def test_ipfs_download_and_pin_argv(self, click_groups):
        ops = _ops()
        for method, sub in (("retrieve_ipfs", "download"), ("pin_ipfs", "pin")):
            ops.executor.execute_command = MagicMock(
                return_value={"success": True, "data": {"file_path": "/tmp/x", "pinned": True}}
            )
            try:
                getattr(ops, method)("QmCid")
            except OSError:
                pass
            argv = self._argv(ops.executor.execute_command.call_args)
            assert argv[0] == "ipfs"
            _assert_argv_against_click(argv[1:], click_groups["ipfs"], sub)
            # ipfs download/pin take no positional cid — first arg after the
            # subcommand must be a flag (--cid)
            sub_index = argv.index(sub)
            assert argv[sub_index + 1].startswith("--")

    def test_market_host_argv(self, click_groups):
        ops = _ops()
        ops.host_market_ipfs("offer1", "QmCid", wallet="w1")
        argv = self._argv(ops.executor.execute_command.call_args)
        _assert_argv_against_click(argv[1:], click_groups["market"], "host")

    def test_market_download_jobs_cancel_argv(self, click_groups):
        ops = _ops()
        ops.executor.execute_command = MagicMock(return_value={"success": True, "data": {"file_path": "/tmp/x", "items": []}})
        for call, sub in (
            (lambda: ops.download_market_ipfs(cid="QmX"), "download"),
            (lambda: ops.list_market_ipfs_jobs(), "jobs"),
            (lambda: ops.cancel_market_ipfs_job("job9"), "cancel"),
        ):
            try:
                call()
            except OSError:
                pass
            argv = self._argv(ops.executor.execute_command.call_args)
            assert argv[0] == "market"
            _assert_argv_against_click(argv[1:], click_groups["market"], sub)
