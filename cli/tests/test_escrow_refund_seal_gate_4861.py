"""#4861: ``market escrow refund`` must not print the refunded headline
for a pending or refused settle. The chain's admitted-but-unsealed
answer (``success: false`` + ``inflight``) and its unsettled refusal both
flow through ``_report_refund_result`` — same contract as
``_report_release_result`` (#4856).
"""

from types import SimpleNamespace

from click.testing import CliRunner

import aitbc_cli.commands.market.escrow as esc_mod


def _invoke_with_result(monkeypatch, result, *, via_relay: bool = False):
    monkeypatch.setattr(esc_mod, "get_config", lambda: SimpleNamespace())
    monkeypatch.setattr(esc_mod, "_client_auth_kwargs", lambda ctx: {})
    if via_relay:
        monkeypatch.setattr(esc_mod, "_coordinator_refund", lambda ctx, job_id, reason: None)
        monkeypatch.setattr(esc_mod, "_coordinator_escrow_refund_relay", lambda ctx, job_id, reason: result)
    else:
        monkeypatch.setattr(esc_mod, "_coordinator_refund", lambda ctx, job_id, reason: None)
        monkeypatch.setattr(esc_mod, "_coordinator_escrow_refund_relay", lambda ctx, job_id, reason: None)
        monkeypatch.setattr(esc_mod, "_post_escrow_rpc", lambda *a, **kw: (result, []))
    msgs: dict[str, list[str]] = {"success": [], "warning": [], "error": []}
    monkeypatch.setattr(esc_mod, "success", lambda m: msgs["success"].append(m))
    monkeypatch.setattr(esc_mod, "warning", lambda m: msgs["warning"].append(m))
    monkeypatch.setattr(esc_mod, "error", lambda m: msgs["error"].append(m))
    monkeypatch.setattr(esc_mod, "output", lambda *a, **kw: None)
    res = CliRunner().invoke(esc_mod.escrow_refund, ["--job-id", "j1"], obj={"output_format": "json"})
    return res, msgs


def test_settled_refund_prints_refunded(monkeypatch):
    res, msgs = _invoke_with_result(
        monkeypatch,
        {"success": True, "refund_tx_hash": "0xleg1", "refunded_amount": "2.0"},
    )
    assert res.exit_code == 0, res.output
    assert any("Escrow refunded" in m for m in msgs["success"])
    assert not msgs["warning"] and not msgs["error"]


def test_inflight_refund_warns_pending_not_refunded(monkeypatch):
    """The chain's inflight answer (success false + inflight) is a
    pending settle with a tx hash — not 'refunded', not a failure."""
    res, msgs = _invoke_with_result(
        monkeypatch,
        {
            "success": False,
            "inflight": True,
            "settlement_status": "inflight",
            "refund_tx_hash": "0xleg1",
            "refund_amount": "2.0",
        },
    )
    assert res.exit_code == 0, res.output
    assert not msgs["success"]
    assert any("pending seal" in m and "0xleg1" in m for m in msgs["warning"])
    assert not msgs["error"]


def test_unsettled_refund_is_an_error(monkeypatch):
    """success:false without inflight is a refused settle — error +
    abort, never the refunded headline."""
    res, msgs = _invoke_with_result(
        monkeypatch,
        {
            "success": False,
            "settlement_status": "unsettled",
            "refund_tx_hash": None,
            "message": "escrow refund could not be settled on-chain",
        },
    )
    assert res.exit_code != 0
    assert not msgs["success"]
    assert any("could not be settled" in m for m in msgs["error"])


def test_relay_inflight_refund_warns_pending(monkeypatch):
    """The coordinator relay's passthrough of the inflight answer gets the
    same truthful pending-seal report (relayed=True path)."""
    res, msgs = _invoke_with_result(
        monkeypatch,
        {
            "success": False,
            "inflight": True,
            "settlement_status": "inflight",
            "refund_tx_hash": "0xleg9",
            "duplicate": False,
        },
        via_relay=True,
    )
    assert res.exit_code == 0, res.output
    assert not msgs["success"]
    assert any("pending seal" in m and "0xleg9" in m for m in msgs["warning"])
    assert not msgs["error"]


def test_relay_settled_refund_reports_relayed(monkeypatch):
    """A verified settle through the relay prints the relayed headline."""
    res, msgs = _invoke_with_result(
        monkeypatch,
        {"success": True, "refund_tx_hash": "0xleg9", "duplicate": False},
        via_relay=True,
    )
    assert res.exit_code == 0, res.output
    assert any("refund relayed" in m for m in msgs["success"])
