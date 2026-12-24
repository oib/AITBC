"""AUDIT-CLI-SESSION-ACCEPT-MISSING-1 (#5254) — the CLI must be able to send
AGENT_SESSION_ACCEPT, and a grant must say the session waits for the agent.

Since v46 a new spending session binds only after the agent signs the
zero-value AGENT_SESSION_ACCEPT (#5167/#5169). The type was missing in the
CLI's mirrored zero-value set, so ``--amount 0`` was refused with "Amount
must be positive" while ``--amount 1`` signed a tx the chain then refused —
a new session could not be activated with the CLI at all, and the grant's
success line never mentioned the pending accept.

Pin classes:
  defect  — accept passes amount validation at zero, refuses nonzero with the
            zero-value message, grant emits the waiting-for-accept note;
            fail pre-fix
  control — grant/revoke zero-amount validation and the positive-amount rule
            for ordinary types; pass before and after
"""

from decimal import Decimal
from unittest.mock import patch

from aitbc_cli.commands import transactions as tx_cmd

RECIPIENT = "0x02B8F2C61DB19B04aB68cfb43d0605E63dE74c5B"


def _send(tmp_path, tx_type, amount, payload=None):
    """Invoke the send impl with a nonexistent wallet; capture user-facing messages.

    Amount validation and the grant notes fire before wallet resolution, so the
    missing wallet never masks the signals under test."""
    errors: list[str] = []
    warnings: list[str] = []
    infos: list[str] = []
    with (
        patch.object(tx_cmd, "error", side_effect=lambda m, **kw: errors.append(str(m))),
        patch.object(tx_cmd, "warning", side_effect=lambda m, **kw: warnings.append(str(m))),
        patch.object(tx_cmd, "info", side_effect=lambda m, **kw: infos.append(str(m))),
    ):
        tx_cmd._send_transaction_impl(
            "no-such-wallet",
            RECIPIENT,
            Decimal(str(amount)),
            Decimal("0.001"),
            "pw",
            keystore_dir=tmp_path,
            tx_type=tx_type,
            payload=payload,
        )
    return errors, warnings, infos


class TestAcceptAmountValidation:
    def test_p1_zero_amount_accept_is_not_refused_positive(self, tmp_path):
        """The audit's exact reproduction: ``transactions send --type
        AGENT_SESSION_ACCEPT --amount 0`` must pass amount validation — the
        chain requires zero and the CLI may not demand positive."""
        errors, _, _ = _send(tmp_path, "AGENT_SESSION_ACCEPT", "0", {"session_id": "s1"})
        assert not any("Amount must be positive" in e for e in errors), (
            f"zero-amount accept must not hit the positive-amount refusal: {errors}"
        )

    def test_p2_nonzero_accept_refused_with_zero_value_message(self, tmp_path):
        """The other half of the audit's trap: with amount 1 the old CLI signed
        the tx and the chain refused it. Post-fix the CLI itself refuses
        nonzero with the zero-value message, before any signing."""
        errors, _, _ = _send(tmp_path, "AGENT_SESSION_ACCEPT", "1", {"session_id": "s1"})
        assert any("must have amount=0" in e for e in errors), f"nonzero accept must hit the zero-value refusal: {errors}"

    def test_p5_grant_zero_amount_still_passes(self, tmp_path):
        """Control: the grant control from the audit's table stays green."""
        errors, _, _ = _send(tmp_path, "AGENT_SESSION_GRANT", "0", {"agent_address": RECIPIENT})
        assert not any("Amount must be positive" in e for e in errors)

    def test_p6_revoke_zero_amount_still_passes(self, tmp_path):
        """Control: the revoke control from the audit's table stays green."""
        errors, _, _ = _send(tmp_path, "AGENT_SESSION_REVOKE", "0", {"session_id": "s1"})
        assert not any("Amount must be positive" in e for e in errors)

    def test_p7_transfer_zero_amount_still_refused(self, tmp_path):
        """Control: the positive-amount rule for ordinary value types is intact —
        widening the mirror must not let zero-value transfers through."""
        errors, _, _ = _send(tmp_path, "TRANSFER", "0")
        assert any("Amount must be positive" in e for e in errors), f"zero transfer must stay refused: {errors}"


class TestGrantWaitingNote:
    def test_p3_grant_says_the_session_waits_for_the_agent(self, tmp_path):
        """Done-when 2: after a grant the CLI says the session is waiting for
        the agent's accept — the success line alone read as the limit already
        being active."""
        _, _, infos = _send(tmp_path, "AGENT_SESSION_GRANT", "0", {"agent_address": RECIPIENT})
        assert any("until the agent accepts" in i for i in infos), f"grant must carry the waiting-for-accept note: {infos}"
        assert any("AGENT_SESSION_ACCEPT" in i for i in infos), f"the note must name the accept step: {infos}"

    def test_p4_grant_note_present_even_with_expiry_payload(self, tmp_path):
        """The accept note is unconditional — independent of the never-expires
        warning, which only fires without expires_at_height."""
        _, warnings, infos = _send(
            tmp_path,
            "AGENT_SESSION_GRANT",
            "0",
            {"agent_address": RECIPIENT, "expires_at_height": 999999},
        )
        assert any("until the agent accepts" in i for i in infos)
        assert not any("never expire" in w for w in warnings), "the expiry warning stays scoped"

    def test_p8_non_grant_types_carry_no_accept_note(self, tmp_path):
        """Control: the note is grant-scoped — accepts and revokes themselves
        must not sprout it."""
        _, _, infos = _send(tmp_path, "AGENT_SESSION_REVOKE", "0", {"session_id": "s1"})
        assert not any("until the agent accepts" in i for i in infos)
