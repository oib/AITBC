"""Pins for #5142 — the restore runbook's bridge comparison must start from
the chain, must not name abandon-and-resign for paid rows, and must list the
paying services and records the original text missed.

The auditor proved both failure shapes end in a double payment: a deposit
paid after the backup is invisible in the restored ledger (no row to check),
and `abandon-and-resign` on a paid row re-queues it for a fresh payout. These
pins lock the runbook's corrected content so a future edit cannot silently
revert the direction of the comparison or drop the flag guidance.
"""

import re
from pathlib import Path

RUNBOOK = Path(__file__).parent.parent / "docs" / "ops" / "backup-restore.md"


def _text() -> str:
    return RUNBOOK.read_text()


def _comparison_section() -> str:
    src = _text()
    start = src.index("### The comparison")
    end = src.index("### The ordered restart")
    return src[start:end]


def test_comparison_starts_from_sealed_payouts_on_chain():
    """The chain-first direction: sealed payouts in the gap window are
    enumerated before the ledger rows are walked, because a deposit paid
    post-snapshot has no row in the restored ledger at all."""
    section = _comparison_section()
    chain_step = section.find("start from the chain")
    ledger_step = section.find("the reverse direction")
    assert chain_step != -1, "the comparison must start from sealed payouts on the chain"
    assert ledger_step != -1, "the reverse (ledger-first) check must still exist as the second half"
    assert chain_step < ledger_step, "chain-first ordering inverted"
    assert "transaction_type=TRANSFER" in section and "sender=" in section, (
        "the runbook must prescribe the concrete chain enumeration an operator can run"
    )
    assert "no row" in section or "invisible" in section, (
        "the reason for the direction — the invisible post-snapshot deposit — must be stated"
    )


def test_paid_rows_are_written_off_never_abandoned():
    """abandon-and-resign re-queues a row for a fresh payout — naming it for a
    paid row IS the double payment. The runbook must forbid it there and name
    both write-off flags, which are load-bearing."""
    section = _comparison_section()
    assert "--envelope-dead" in section, "the envelope-dead attestation flag must be named"
    assert "--unpaid-with-recipient" in section, "the recipient-override flag must be named"
    forbid = re.search(r"[Nn]ever\s+`abandon-and-resign` a paid row", section)
    assert forbid, "the runbook must explicitly forbid abandon-and-resign for paid rows"
    # And the positive rule: abandon is only for provably unpaid rows.
    assert re.search(r"only for rows provably \*?unpaid", section), (
        "abandon-and-resign's legitimate scope must be stated so the forbidden case is unambiguous"
    )


def test_the_paying_inventory_lists_every_signer():
    """ops-signer and the agent-coordinator faucet sign autonomously; pool-hub
    does whenever rewards are on. The inventory must name them as paying
    services, not omit them or file them as harmless."""
    src = _text()
    inventory = src[src.index("### The paying inventory") : src.index("### The hold")]
    assert "aitbc-ops-signer" in inventory
    assert "aitbc-agent-coordinator" in inventory
    pool_line = [ln for ln in inventory.splitlines() if "pool-hub" in ln]
    assert pool_line and any("POOL_REWARD_PRIVATE_KEY" in ln or "signs" in ln for ln in pool_line), (
        "pool-hub must be in the paying inventory with its reward-signing condition, not only in the read-only group"
    )
    read_only = inventory[inventory.index("Market-facing services") :]
    assert "aitbc-pool-hub`)" not in read_only and "aitbc-trading`)" in read_only, (
        "pool-hub must no longer be filed with the non-signing market services"
    )


def test_the_smaller_records_are_named():
    """The wallet's own records, the exchange.db ordering constraint, and the
    faucet/ops-signer/pool reward comparisons must each appear — they are
    records of money already paid and freeze at snapshot time like the rest."""
    section = _comparison_section()
    assert "withdrawal" in section and "sell lock" in section, "the wallet's own paying records must be named"
    assert "exchange.db" in section, "the exchange.db ordering constraint must be named"
    assert re.search(r"exchange\.db`?\s+must not be restored\s+\*?older", section), (
        "the direction of the ordering constraint matters: exchange newer than bridge, never reverse"
    )
    assert "ops-signer-ledger" in section, "the ops-signer's own ledger must be named"
    assert "FAUCET_*" in section, "the faucet payout comparison must be prescribed"
