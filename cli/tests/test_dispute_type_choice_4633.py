"""``dispute file --dispute-type`` validates against the node's DisputeType
enum at the CLI boundary (#4633).

The help text used to suggest ``non_delivery``/``quality`` while the node
only accepts ``Performance, Payment, ServiceQuality, Availability, Other``
— every suggested value 422'd. ``click.Choice`` now rejects bad values
locally with the real list before any network call.
"""

import pytest
from click.testing import CliRunner

from aitbc_cli.commands.dispute import dispute

VALID_TYPES = ["Performance", "Payment", "ServiceQuality", "Availability", "Other"]


@pytest.fixture
def runner():
    return CliRunner()


_BASE_ARGS = [
    "file",
    "--agreement-id",
    "12",
    "--respondent",
    "0x" + "ab" * 20,
    "--reason",
    "job never returned a result",
    "--evidence-hash",
    "0x9f2c",
]


@pytest.mark.parametrize("bad", ["non_delivery", "quality", "payment"])  # payment lowercase also rejected
def test_invalid_dispute_type_rejected_locally(runner, bad):
    result = runner.invoke(dispute, args=_BASE_ARGS + ["--dispute-type", bad])
    assert result.exit_code == 2
    for valid in VALID_TYPES:
        assert valid in result.output


def test_valid_dispute_type_passes_validation(runner, monkeypatch):
    """A valid type gets past Choice parsing — it then fails later on the
    missing wallet/node, proving the type itself was accepted."""
    import aitbc_cli.commands.dispute as dispute_mod

    class _NoClient:
        def __init__(self, *a, **k):
            raise RuntimeError("reached client construction")

    monkeypatch.setattr(dispute_mod, "AITBCHTTPClient", _NoClient)
    result = runner.invoke(
        dispute,
        obj={"output_format": "table"},
        args=_BASE_ARGS + ["--dispute-type", "ServiceQuality"],
    )
    assert "invalid value" not in result.output.lower()
