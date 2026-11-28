"""#3266: pin every CLI argv the agent-sdk ops modules generate against the
real ``aitbc`` command tree.

The ops modules previously shelled out to ``/opt/aitbc/aitbc-click`` (absent
on every host) and to command trees the CLI never had (``agent zk``,
``agent knowledge``, ``agent bounty``, ``agent dispute``, ``swarm``,
``staking manage``, ``database``, ``analytics query``, ``ai training``,
``island bridge``). These tests capture the exact argv each public method
produces and resolve it against ``aitbc_cli.core.main.cli`` — the same tree
``aitbc … --help`` prints — so a drift between SDK and CLI fails here.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from aitbc_agent import bounty, dispute, extended, zk


class _Recorder:
    """Stand-in CommandExecutor that records argv and returns success."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[Any, list[str]]] = []
        self._data = data if data is not None else {}

    def execute_command(self, command: Any, args: list[str]) -> dict[str, Any]:
        self.calls.append((command, args))
        return {"success": True, "output": "", "data": self._data}


def _argv(command: Any, args: list[str]) -> list[str]:
    parts = list(command) if isinstance(command, list) else command.split()
    return parts + args


@pytest.fixture(scope="module")
def cli_group():
    from aitbc_cli.core.main import cli

    return cli


# Flags the CLI defines as boolean (no value token follows them).
_FLAG_ONLY = {
    "--json",
    "--json-output",
    "--pin",
    "--no-pin",
    "--revoke",
    "--approve",
    "--reject",
    "--wait",
    "--confidential",
    "--password-stdin",
    "--allow-high-fee",
    "--bootstrap",
    "--realtime",
    "--yes",
}


def _resolve(cli_group, argv: list[str]):
    """Walk the click tree along argv; return (leaf_command, path, rest)."""
    cmd = cli_group
    path: list[str] = []
    i = 0
    while i < len(argv):
        nxt = cmd.get_command(None, argv[i]) if hasattr(cmd, "get_command") else None
        if nxt is None:
            break
        path.append(argv[i])
        cmd = nxt
        i += 1
    return cmd, path, argv[i:]


def _param_names(cmd) -> tuple[set[str], int]:
    """Return (long option names, positional param count) for a click command."""
    opts: set[str] = set()
    positionals = 0
    for p in getattr(cmd, "params", []):
        p_opts = getattr(p, "opts", []) or []
        long_opts = {o for o in p_opts if o.startswith("--")}
        opts.update(long_opts)
        opts.update(getattr(p, "secondary_opts", []) or [])
        if not any(o.startswith("--") for o in p_opts):
            positionals += 1
    return opts, positionals


def assert_valid_argv(cli_group, argv: list[str], expected_path: list[str]) -> None:
    cmd, path, rest = _resolve(cli_group, argv)
    assert path == expected_path, f"{argv}: resolved command path {path} != {expected_path}"
    assert not hasattr(cmd, "commands"), f"{argv}: {expected_path} is a group, not a command"

    known_opts, max_positionals = _param_names(cmd)
    bare: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("--"):
            assert tok in known_opts, f"{argv}: {tok} is not an option of {' '.join(expected_path)}"
            if tok not in _FLAG_ONLY:
                i += 1  # skip the option's value
        else:
            bare.append(tok)
        i += 1
    assert len(bare) <= max_positionals, f"{argv}: {len(bare)} positional args but command takes {max_positionals}"


def _ops_with_recorder(cls, data=None):
    ops = cls("aitbc")
    recorder = _Recorder(data)
    ops.executor = recorder  # type: ignore[assignment]
    return ops, recorder


class TestZKOperationsArgv:
    def test_verify_proof(self, cli_group):
        ops, rec = _ops_with_recorder(zk.ZKOperations, {"verified": True})
        assert ops.verify_proof("PROOFJSON", "SIGNALSJSON") is True
        argv = _argv(*rec.calls[0])
        assert argv == ["zk", "verify", "--proof", "PROOFJSON", "--public-signals", "SIGNALSJSON", "--format", "json"]
        assert_valid_argv(cli_group, argv, ["zk", "verify"])


class TestBountyOperationsArgv:
    def test_create_bounty(self, cli_group):
        ops, rec = _ops_with_recorder(bounty.BountyOperations, {"bounty_id": "b_1"})
        assert ops.create_bounty("Fix bug", "details", Decimal("2.5")) == "b_1"
        argv = _argv(*rec.calls[0])
        assert argv[:2] == ["bounty", "deploy"]
        assert "--amount" in argv and "2.5" in argv and "--json" in argv
        assert_valid_argv(cli_group, argv, ["bounty", "deploy"])

    def test_submit_bounty_solution(self, cli_group):
        ops, rec = _ops_with_recorder(bounty.BountyOperations, {"submission_id": "s_1"})
        assert ops.submit_bounty_solution("b_1", "my solution") == "s_1"
        argv = _argv(*rec.calls[0])
        assert argv[:2] == ["bounty", "submit"]
        assert_valid_argv(cli_group, argv, ["bounty", "submit"])


class TestDisputeOperationsArgv:
    def test_file_dispute(self, cli_group):
        ops, rec = _ops_with_recorder(dispute.DisputeOperations, {"dispute_id": "d_1"})
        ops.file_dispute("agr_1", "0xrespondent", "nonpayment", "late delivery", "0xhash")
        argv = _argv(*rec.calls[0])
        assert argv[:2] == ["dispute", "file"]
        for flag in ("--agreement-id", "--respondent", "--dispute-type", "--reason", "--evidence-hash"):
            assert flag in argv
        assert_valid_argv(cli_group, argv, ["dispute", "file"])

    def test_register_arbitrator(self, cli_group):
        ops, rec = _ops_with_recorder(dispute.DisputeOperations, {"authorized": True})
        assert ops.register_arbitrator("0xarbitrator") is True
        argv = _argv(*rec.calls[0])
        assert argv[:3] == ["dispute", "arbitrator", "authorize"]
        assert "0xarbitrator" in argv
        assert_valid_argv(cli_group, argv, ["dispute", "arbitrator", "authorize"])

    def test_submit_dispute_evidence(self, cli_group):
        ops, rec = _ops_with_recorder(dispute.DisputeOperations, {"submitted": True})
        assert ops.submit_dispute_evidence("42", "0xhash", "document", "invoice scan") is True
        argv = _argv(*rec.calls[0])
        assert argv[:3] == ["dispute", "evidence", "add"]
        for flag in ("--dispute-id", "--evidence-hash", "--evidence-type", "--description"):
            assert flag in argv
        assert_valid_argv(cli_group, argv, ["dispute", "evidence", "add"])

    def test_vote_dispute(self, cli_group):
        ops, rec = _ops_with_recorder(dispute.DisputeOperations, {"accepted": True})
        assert ops.vote_dispute("42", "plaintiff", "evidence is conclusive") is True
        argv = _argv(*rec.calls[0])
        assert argv[:2] == ["dispute", "vote"]
        for flag in ("--dispute-id", "--vote", "--reasoning"):
            assert flag in argv
        assert_valid_argv(cli_group, argv, ["dispute", "vote"])


class TestExtendedOperationsArgv:
    def test_submit_ai_test(self, cli_group):
        ops, rec = _ops_with_recorder(extended.ExtendedOperations, {"job_id": "j_1"})
        assert ops.submit_ai_test("model-x", "ping") == "j_1"
        argv = _argv(*rec.calls[0])
        assert argv[:2] == ["ai", "submit"]
        assert "--model" in argv and "--prompt" in argv
        assert_valid_argv(cli_group, argv, ["ai", "submit"])

    def test_submit_training_job(self, cli_group):
        ops, rec = _ops_with_recorder(extended.ExtendedOperations, {"job_id": "j_2"})
        assert ops.submit_training_job("model-y", "s3://dataset") == "j_2"
        argv = _argv(*rec.calls[0])
        assert argv[:2] == ["ai", "submit"]
        assert "--type" in argv and "training" in argv
        assert_valid_argv(cli_group, argv, ["ai", "submit"])

    def test_list_gpu(self, cli_group):
        ops, rec = _ops_with_recorder(extended.ExtendedOperations, {"listings": [{"id": "g1"}]})
        result = ops.list_gpu({"status": "active", "price_max": "10", "region": "eu"})
        assert result == [{"id": "g1"}]
        argv = _argv(*rec.calls[0])
        assert argv[:3] == ["market", "gpu", "list"]
        assert "--json-output" in argv
        assert_valid_argv(cli_group, argv, ["market", "gpu", "list"])

    def test_list_gpu_rejects_unknown_filter(self):
        ops, _ = _ops_with_recorder(extended.ExtendedOperations)
        with pytest.raises(ValueError, match="unsupported GPU list filter"):
            ops.list_gpu({"bogus": "x"})


class TestNoDeadDefaults:
    """Every ops module must let CommandExecutor resolve ``aitbc`` — the
    hard-coded ``/opt/aitbc/aitbc-click`` default is gone (#3266)."""

    @pytest.mark.parametrize(
        "cls",
        [zk.ZKOperations, bounty.BountyOperations, dispute.DisputeOperations, extended.ExtendedOperations],
    )
    def test_default_cli_path_resolves_aitbc(self, cls):
        import inspect

        sig = inspect.signature(cls.__init__)
        default = sig.parameters["cli_path"].default
        assert default is None
