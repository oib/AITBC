"""#3945 AI-EMPTY-PROVIDER-1: flag-like or empty party option values.

Click binds the token after an option as its value even when that token is
another flag, so ``ai submit --provider-address --wait`` silently made
``--wait`` the provider address and dropped the flag. The party options now
reject empty and flag-like values at parse time.
"""

from __future__ import annotations

from click.testing import CliRunner

from aitbc_cli.commands.ai import ai


def _invoke_submit(*args: str):
    return CliRunner().invoke(ai, ["submit", *args])


def test_provider_address_does_not_swallow_next_flag():
    result = _invoke_submit("--provider-address", "--wait")
    assert result.exit_code != 0
    assert "--provider-address" in result.output
    assert "--wait" in result.output


def test_provider_address_flag_value_names_the_problem():
    result = _invoke_submit("--provider-address", "--payment", "5")
    assert result.exit_code != 0
    # the stray '5' must not surface as the confusing "unexpected extra argument"
    assert "unexpected extra argument" not in result.output
    assert "looks like another option" in result.output


def test_empty_provider_address_is_rejected():
    result = _invoke_submit("--provider-address", "")
    assert result.exit_code != 0
    assert "non-empty" in result.output


def test_empty_provider_address_equals_form_is_rejected():
    result = _invoke_submit("--provider-address=")
    assert result.exit_code != 0
    assert "non-empty" in result.output


def test_buyer_address_and_agent_ids_get_the_same_guard():
    for flag in ("--buyer-address", "--buyer-agent-id", "--provider-agent-id"):
        result = _invoke_submit(flag, "--wait")
        assert result.exit_code != 0, flag
        assert "looks like another option" in result.output, flag


def test_pay_command_gets_the_same_guard():
    result = CliRunner().invoke(ai, ["pay", "--job-id", "j1", "--wallet", "w", "--provider-address", "--wait"])
    assert result.exit_code != 0
    assert "looks like another option" in result.output


def test_valid_party_values_still_parse():
    # A well-formed value must pass the callback — the failure then comes
    # from the missing coordinator/wallet, not argument parsing.
    result = _invoke_submit("--provider-address", "0x" + "ab" * 20, "--buyer-agent-id", "agent_123")
    assert "looks like another option" not in result.output
    assert "non-empty" not in result.output
