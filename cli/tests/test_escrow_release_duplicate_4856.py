"""#4856: ``market escrow release`` must not print the released headline
for a pending or refused settle, and ``duplicate`` only marks a true
replay. The relay's settled answer and the chain's inflight answer both
flow through ``_report_release_result``.
"""

from types import SimpleNamespace

from click.testing import CliRunner

import aitbc_cli.commands.market.escrow as esc_mod


def _invoke_with_result(monkeypatch, result):
    monkeypatch.setattr(esc_mod, "get_config", lambda: SimpleNamespace())
    monkeypatch.setattr(esc_mod, "_release_via_market_job", lambda ctx, config, job_id: (None, None, None))
    monkeypatch.setattr(esc_mod, "_post_escrow_release", lambda *a, **kw: (result, []))
    msgs: dict[str, list[str]] = {"success": [], "warning": [], "error": []}
    monkeypatch.setattr(esc_mod, "success", lambda m: msgs["success"].append(m))
    monkeypatch.setattr(esc_mod, "warning", lambda m: msgs["warning"].append(m))
    monkeypatch.setattr(esc_mod, "error", lambda m: msgs["error"].append(m))
    monkeypatch.setattr(esc_mod, "output", lambda *a, **kw: None)
    res = CliRunner().invoke(esc_mod.escrow_release, ["--job-id", "j1"], obj={"output_format": "json"})
    return res, msgs


def test_settled_release_prints_released(monkeypatch):
    res, msgs = _invoke_with_result(
        monkeypatch,
        {"success": True, "tx_hash": "0xleg1", "released_amount": "1.95", "duplicate": False},
    )
    assert res.exit_code == 0, res.output
    assert any("Escrow released" in m for m in msgs["success"])
    assert not msgs["warning"] and not msgs["error"]


def test_inflight_release_warns_pending_not_released(monkeypatch):
    """The #4491 inflight answer (success false + inflight) is a pending
    settle with a tx hash — not 'released', not a failure."""
    res, msgs = _invoke_with_result(
        monkeypatch,
        {
            "success": False,
            "inflight": True,
            "settlement_status": "inflight",
            "tx_hash": "0xleg1",
            "leg_amount": "1.95",
            "duplicate": False,
        },
    )
    assert res.exit_code == 0, res.output
    assert not msgs["success"]
    assert any("pending seal" in m and "0xleg1" in m for m in msgs["warning"])
    assert not msgs["error"]


def test_unsettled_release_is_an_error(monkeypatch):
    """success:false without inflight is a refused settle — error + abort,
    never the released headline (the pre-#4856 behaviour)."""
    res, msgs = _invoke_with_result(
        monkeypatch,
        {
            "success": False,
            "settlement_status": "unsettled",
            "tx_hash": None,
            "message": "escrow release could not be settled on-chain",
            "duplicate": False,
        },
    )
    assert res.exit_code != 0
    assert not msgs["success"]
    assert any("could not be settled" in m for m in msgs["error"])


def test_duplicate_replay_still_reports_released(monkeypatch):
    """A true replay is a completed release report — duplicate:true with
    the stored tx_hash prints normally."""
    res, msgs = _invoke_with_result(
        monkeypatch,
        {"success": True, "tx_hash": "0xold", "released_amount": "1.95", "duplicate": True},
    )
    assert res.exit_code == 0, res.output
    assert any("Escrow released" in m for m in msgs["success"])
