"""#3085 (AUDIT-ATTEST-EXIT-1): server-side attestation release.

Post-#3080 an on-chain task escrow releases only on the buyer's sealed
``software_job`` record — but the ``job_tx_hash`` lived only in the
provider executor's volatile quote map (flat 1h TTL) and in the
``task_attest`` message. Three structural deadlocks followed:

* HIGH-1: a rational buyer never attests → delivered work, buyer refund.
* HIGH-2: an honest accept+execute+attest cycle longer than the quote TTL
  was silently unpayable — the attestation and result were pruned with the
  quote and nothing retried.
* HIGH-3 (#3049): terminal-settle demotion assumed "a retried complete
  re-submits the release", but the retry could only come from the retained
  quote — every failure shape converged to a buyer refund.

The fix makes the attestation a chain fact the coordinator discovers by
job id: ``_attestation_release_pass`` runs inside the expire sweep *before*
``expire_stale`` and releases any LOCKED on-chain escrow with a sealed
buyer attestation — no executor state involved. Expired escrows that were
delivered but never attested are still refunded (no attestation = no proof
of acceptance) but flagged ``unpaid_work_review`` for the operator path,
which the new admin settle endpoints complete.
"""

from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("JWT_SECRET", "test-secret-for-agent-coordinator-tests" * 2)

pytest.importorskip("fastapi", reason="agent-coordinator app dependencies not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from aitbc.crypto import EscrowStatus, PaymentEscrow  # noqa: E402
from aitbc.utils.units import ait_to_units  # noqa: E402

from agent_app import state  # noqa: E402
from agent_app.config import settings  # noqa: E402
from agent_app.lifespan import _attestation_release_pass, _escrow_sweep_once  # noqa: E402
from agent_app.routers import tasks as tasks_router  # noqa: E402
from agent_app.routers.messages import SendMessageRequest, _note_task_escrow_evidence  # noqa: E402

BUYER = "0xBuyer"
PROVIDER = "0xProvider"
JOB_TX = "0x" + "ab" * 32
CHAIN_ID = "ait-test-chain"


def _attestation_row(task_id: str, *, tx_hash: str = JOB_TX, actual_cost: str = "1", **over) -> dict:
    """A ``/rpc/transactions`` row for a sealed buyer software_job record."""
    payload = {
        "action": "software_job",
        "status": "completed",
        "job_id": task_id,
        "result_hash": "0x" + "cd" * 32,
        "buyer_address": BUYER,
        "provider_address": PROVIDER,
        "actual_cost": actual_cost,
    }
    payload.update(over.pop("payload_over", {}))
    row = {
        "transaction_id": 42,
        "tx_hash": tx_hash,
        "block_height": 11,
        "sender": BUYER,
        "type": "GPU_MARKET",
        "status": "confirmed",
        "payload": payload,
    }
    row.update(over)
    return row


class _ChainRPC:
    """ChainEscrowClient stand-in for the sweep paths."""

    def __init__(self, rows: list[dict] | None = None, probe_fails: bool = False):
        self.rows = rows if rows is not None else []
        self.probe_fails = probe_fails
        self.release_calls: list[dict] = []
        self.refund_calls: list[dict] = []

    def list_transactions(self, *, transaction_type, job_id, chain_id=None, limit=50, before_id=None):
        assert transaction_type == "GPU_MARKET"
        if self.probe_fails:
            return None
        return [r for r in self.rows if (r.get("payload") or {}).get("job_id") == job_id]

    def transaction_probe(self, tx_hash, chain_id=None):
        # #3382: the attestation pass probes the escrow's own lock hash for
        # its seal position — answer a sealed lock predating the attestations.
        return {"status": "confirmed", "block_height": 5, "transaction_id": 1, "tx_hash": tx_hash}

    def transaction_status(self, tx_hash, chain_id=None):
        # Lock/settle reconciles probe the lock hash — answer "unknown" so
        # nothing reconciles in these tests.
        return None

    def get_escrow_record(self, job_id):
        # #3381: bound submitters probe the escrow record first; None means
        # "no record" — the settle POST's own state machine answers.
        return None

    def release(self, job_id, **kwargs):
        self.release_calls.append({"job_id": job_id, **kwargs})
        return {"tx_hash": "0x" + "ef" * 32}

    def refund(self, job_id, *, reason="timeout"):
        self.refund_calls.append({"job_id": job_id, "reason": reason})
        return "0x" + "99" * 32


@pytest.fixture
def env(monkeypatch):
    escrow = PaymentEscrow()
    rpc = _ChainRPC()
    monkeypatch.setattr(state, "payment_escrow", escrow)
    monkeypatch.setattr(state, "escrow_rpc", rpc)
    monkeypatch.setattr(state, "load_balancer", None)
    monkeypatch.setattr(settings, "task_payment_attest_release_enabled", True)
    monkeypatch.setattr(settings, "task_payment_attest_release_batch_size", 25)
    return escrow, rpc


def _locked(escrow: PaymentEscrow, task_id: str, *, expires_in: float = 3600.0, amount: int = 100):
    entry = escrow.create_escrow(
        task_id=task_id,
        chain_id=CHAIN_ID,
        requester=BUYER,
        agent=PROVIDER,
        amount=amount,
    )
    escrow.lock(entry.escrow_id, submitter=lambda *_a: "0x" + "11" * 32)
    entry.tx_hash_lock = "0x" + "11" * 32
    entry.expires_at = time.time() + expires_in
    return entry


class TestServerSideAttestationRelease:
    """HIGH-1/HIGH-2: a sealed buyer attestation releases without the executor."""

    def test_attested_escrow_released_by_sweep(self, env):
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-att")]
        entry = _locked(escrow, "t-att")

        result = _attestation_release_pass(escrow)

        assert result.attested == {"t-att": JOB_TX}
        assert len(rpc.release_calls) == 1
        call = rpc.release_calls[0]
        assert call["job_tx_hash"] == JOB_TX
        # actual_cost "1" AIT = 36_000_000 units >> lock 100 → billed = lock.
        assert call["amount_units"] == 100
        assert entry.status == EscrowStatus.RELEASED
        assert entry.metadata["attestation_job_tx_hash"] == JOB_TX
        assert entry.metadata["released_via"] == "attestation_sweep"

    def test_under_attested_cost_holds_for_review_not_release(self, env):
        """#3393: an attestation below the locked agreed price is the buyer's
        post-delivery word cutting the provider's pay with no provider
        consent on the sweep path — the escrow stays LOCKED, is flagged
        ``unpaid_work_review``, and is never refunded (it remains attested)."""
        escrow, rpc = env
        # actual_cost "0.000001" AIT = 36 units < lock 100 → contested.
        rpc.rows = [_attestation_row("t-part", actual_cost="0.000001")]
        entry = _locked(escrow, "t-part", amount=100)
        entry.expires_at = time.time() - 10
        entry.metadata["result_delivered_at"] = time.time() - 100
        escrow.persist_entry(entry)

        expired = _escrow_sweep_once(escrow)

        assert expired == []
        assert entry.status == EscrowStatus.LOCKED
        assert rpc.release_calls == []
        assert rpc.refund_calls == []
        assert entry.metadata["unpaid_work_review"] == "attested_below_agreed_price"
        assert entry.metadata["attested_units"] == "36"
        assert entry.metadata["attestation_job_tx_hash"] == JOB_TX

    def test_attested_at_or_above_price_releases_full_lock(self, env):
        """#3393 guard: an attestation meeting the agreed price still releases
        the full locked amount — the sweep never bills above entry.amount."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-full", actual_cost="2")]
        entry = _locked(escrow, "t-full", amount=100)

        _attestation_release_pass(escrow)

        assert rpc.release_calls[0]["amount_units"] == 100
        assert entry.status == EscrowStatus.RELEASED

    def test_quote_priced_attestation_releases_quote_not_lock(self, env):
        """#4480 repro: max-price lock, lower accepted quote, honest attestation."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-quote", actual_cost="0.02")]
        entry = _locked(escrow, "t-quote", amount=ait_to_units("0.03"))
        entry.metadata["accepted_quote_price"] = "0.02"
        escrow.persist_entry(entry)

        _attestation_release_pass(escrow)

        assert rpc.release_calls[0]["amount_units"] == ait_to_units("0.02")
        assert entry.status == EscrowStatus.RELEASED
        assert "unpaid_work_review" not in entry.metadata

    def test_under_attested_accepted_quote_still_holds_for_review(self, env):
        """The quote, not the max lock, is the agreed price the buyer must cover."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-quote-low", actual_cost="0.01")]
        entry = _locked(escrow, "t-quote-low", amount=ait_to_units("0.03"))
        entry.metadata["accepted_quote_price"] = "0.02"
        escrow.persist_entry(entry)

        _attestation_release_pass(escrow)

        assert rpc.release_calls == []
        assert entry.status == EscrowStatus.LOCKED
        assert entry.metadata["unpaid_work_review"] == "attested_below_agreed_price"

    def test_newest_attestation_wins(self, env):
        escrow, rpc = env
        older = _attestation_row("t-multi", tx_hash="0x" + "01" * 32, actual_cost="0.5")
        older["transaction_id"] = 10
        newer = _attestation_row("t-multi", tx_hash=JOB_TX, actual_cost="0.25")
        newer["transaction_id"] = 20
        rpc.rows = [older, newer]
        # #3393: both attestations exceed the lock, so the release bills the
        # agreed price and the newest record's hash is what distinguishes.
        _locked(escrow, "t-multi", amount=ait_to_units("0.2"))

        _attestation_release_pass(escrow)

        assert rpc.release_calls[0]["job_tx_hash"] == JOB_TX
        assert rpc.release_calls[0]["amount_units"] == ait_to_units("0.2")

    def test_bookkeeping_escrow_not_a_candidate(self, env):
        """No tx_hash_lock → no on-chain funds → the sweep never touches it."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-book")]
        entry = escrow.create_escrow(task_id="t-book", chain_id=CHAIN_ID, requester=BUYER, agent=PROVIDER, amount=100)
        escrow.lock(entry.escrow_id)

        result = _attestation_release_pass(escrow)

        assert result.attested == {}
        assert rpc.release_calls == []

    def test_disabled_setting_skips_pass(self, env, monkeypatch):
        escrow, rpc = env
        monkeypatch.setattr(settings, "task_payment_attest_release_enabled", False)
        rpc.rows = [_attestation_row("t-off")]
        _locked(escrow, "t-off")

        assert _attestation_release_pass(escrow).attested == {}
        assert rpc.release_calls == []


class TestAttestationBinding:
    """Only a sealed record bound to this escrow's parties may release."""

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda r: r.update(status="pending", block_height=None, state="pending"),
            lambda r: r["payload"].update(job_id="t-other"),
            lambda r: r["payload"].update(provider_address="0xMallory"),
            lambda r: r.update(sender="0xMallory"),
            lambda r: r["payload"].update(status="failed"),
            lambda r: r["payload"].update(actual_cost="not-a-number"),
        ],
        ids=["unsealed", "wrong-job", "wrong-provider", "wrong-sender", "not-completed", "bad-cost"],
    )
    def test_nonconforming_attestation_ignored(self, env, mutate):
        escrow, rpc = env
        row = _attestation_row("t-bind")
        mutate(row)
        rpc.rows = [row]
        entry = _locked(escrow, "t-bind")

        result = _attestation_release_pass(escrow)

        assert result.attested == {}
        assert rpc.release_calls == []
        assert entry.status == EscrowStatus.LOCKED

    def test_probe_failure_is_not_death(self, env):
        """An unreadable chain answer is 'unknown', never 'no attestation'
        acted on — reported via ``probe_failed`` so the expire path defers
        the refund, and never a release."""
        escrow, rpc = env
        rpc.probe_fails = True
        entry = _locked(escrow, "t-probe")

        result = _attestation_release_pass(escrow)

        assert result.attested == {}
        assert result.probe_failed == frozenset({"t-probe"})
        assert entry.status == EscrowStatus.LOCKED

    def test_probe_failure_defers_expired_refund(self, env):
        """F3: a probe that fails while the refund POST would succeed must
        not refund — the expired entry stays LOCKED for the next sweep's
        re-probe instead of converging to a buyer refund on an unknown."""
        escrow, rpc = env
        rpc.probe_fails = True
        entry = _locked(escrow, "t-probe-exp", expires_in=-10)
        entry.metadata["result_delivered_at"] = time.time() - 100
        escrow.persist_entry(entry)

        expired = _escrow_sweep_once(escrow)

        assert expired == []
        assert entry.status == EscrowStatus.LOCKED
        assert rpc.refund_calls == []
        # Once the probe answers again with no attestation, the ordinary
        # never-attested expiry path applies.
        rpc.probe_fails = False
        expired = _escrow_sweep_once(escrow)
        assert [e.escrow_id for e in expired] == [entry.escrow_id]
        assert entry.status == EscrowStatus.REFUNDED
        assert entry.metadata["unpaid_work_review"] == "expired_without_attestation"


class TestExpireOrdering:
    """HIGH-3: attested rows release; never-attested delivered rows refund + flag."""

    def test_attested_expired_escrow_releases_not_refunds(self, env):
        """The money-critical ordering pin: an escrow past expires_at with a
        sealed attestation must RELEASE in the same sweep that would refund
        it — including rows demoted back to LOCKED by the terminal-settle
        sweeper (#3049 convergence)."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-exp-att")]
        entry = _locked(escrow, "t-exp-att", expires_in=-10)
        # Simulate the #3049 shape: the row sat terminal and was demoted.
        escrow.refund(entry.escrow_id, submitter=lambda *_a: "0x" + "22" * 32)
        assert entry.status == EscrowStatus.REFUNDED
        assert escrow.demote_unsealed_settle(
            entry,
            expected_status=EscrowStatus.REFUNDED,
            expected_settle_tx_hash="0x" + "22" * 32,
            reason="settle_tx_absent_from_chain",
            evidence={},
        )

        expired = _escrow_sweep_once(escrow)

        assert expired == []
        assert entry.status == EscrowStatus.RELEASED
        assert rpc.release_calls and rpc.release_calls[0]["job_tx_hash"] == JOB_TX
        assert rpc.refund_calls == []

    def test_never_attested_delivered_expiry_refunds_and_flags(self, env):
        """HIGH-1 residual: delivered work + no attestation → buyer refund
        stands, but the row is flagged unpaid_work_review for the operator."""
        escrow, rpc = env
        entry = _locked(escrow, "t-never", expires_in=-10)
        entry.metadata["result_delivered_at"] = time.time() - 100
        escrow.persist_entry(entry)

        expired = _escrow_sweep_once(escrow)

        assert [e.escrow_id for e in expired] == [entry.escrow_id]
        assert entry.status == EscrowStatus.REFUNDED
        assert rpc.refund_calls and rpc.refund_calls[0]["reason"] == "expired"
        assert entry.metadata["unpaid_work_review"] == "expired_without_attestation"

    def test_forged_attest_claim_does_not_suppress_flag(self, env):
        """F2: a buyer POSTing task_attest with any string stamps only
        ``attestation_claimed_*`` — the never-attested expiry still refunds
        AND still flags unpaid_work_review."""
        escrow, rpc = env
        entry = _locked(escrow, "t-forge", expires_in=-10)
        entry.metadata["result_delivered_at"] = time.time() - 100
        # What _note_task_escrow_evidence now stamps for an unverified claim:
        entry.metadata["attestation_claimed_job_tx_hash"] = "0x" + "ff" * 32
        escrow.persist_entry(entry)

        expired = _escrow_sweep_once(escrow)

        assert [e.escrow_id for e in expired] == [entry.escrow_id]
        assert entry.status == EscrowStatus.REFUNDED
        assert entry.metadata["unpaid_work_review"] == "expired_without_attestation"

    def test_undelivered_expiry_refunds_unflagged(self, env):
        """No delivery evidence → ordinary timeout refund, no review flag."""
        escrow, rpc = env
        entry = _locked(escrow, "t-idle", expires_in=-10)

        expired = _escrow_sweep_once(escrow)

        assert len(expired) == 1
        assert entry.status == EscrowStatus.REFUNDED
        assert "unpaid_work_review" not in entry.metadata

    def test_attested_but_release_failed_stays_locked_never_refunds(self, env, monkeypatch):
        """F1: an attestation that exists but whose release failed this pass
        must NOT converge to a buyer refund in the same sweep — the escrow
        stays LOCKED and the next sweep retries the release. Repeated
        failures are flagged ``unpaid_work_review`` for the operator path
        instead of silently refunding attested work."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-attfail")]

        def _boom(job_id, **kwargs):
            raise RuntimeError("chain unreachable")

        monkeypatch.setattr(rpc, "release", _boom)
        entry = _locked(escrow, "t-attfail", expires_in=-10)
        entry.metadata["result_delivered_at"] = time.time() - 100
        escrow.persist_entry(entry)

        expired = _escrow_sweep_once(escrow)

        # Release failed → the attested task_id is skipped by expire_stale:
        # no refund, no expiry, the row stays LOCKED for the next retry.
        assert expired == []
        assert entry.status == EscrowStatus.LOCKED
        assert rpc.refund_calls == []
        assert "unpaid_work_review" not in entry.metadata
        assert entry.metadata["attestation_job_tx_hash"] == JOB_TX
        assert entry.metadata["attestation_release_error"]
        assert entry.metadata["attestation_release_attempts"] == 1

        # The sweep keeps retrying the release on every pass — the buyer
        # can never win a refund against a sealed attestation.
        for _ in range(2):
            assert _escrow_sweep_once(escrow) == []
            assert entry.status == EscrowStatus.LOCKED
        assert rpc.refund_calls == []
        assert entry.metadata["attestation_release_attempts"] == 3
        assert "unpaid_work_review" not in entry.metadata

        # Past the retry bound the stuck release is flagged for operator
        # review — still LOCKED, still never refunded.
        for _ in range(3):
            assert _escrow_sweep_once(escrow) == []
        assert entry.status == EscrowStatus.LOCKED
        assert rpc.refund_calls == []
        assert entry.metadata["unpaid_work_review"] == "attested_release_failing"
        assert entry.metadata["unpaid_work_flagged_at"]

    def test_attested_release_recovers_after_transient_failure(self, env, monkeypatch):
        """A transient release failure retries cleanly: once the chain
        answers, the attested escrow releases and the error stamps clear."""
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-attrec")]
        entry = _locked(escrow, "t-attrec", expires_in=-10)
        orig_release = rpc.release

        def _boom(job_id, **kwargs):
            raise RuntimeError("chain unreachable")

        monkeypatch.setattr(rpc, "release", _boom)
        assert _escrow_sweep_once(escrow) == []
        assert entry.status == EscrowStatus.LOCKED
        assert entry.metadata["attestation_release_attempts"] == 1

        # Restore a working release — the next sweep settles the escrow.
        monkeypatch.setattr(rpc, "release", orig_release)
        expired = _escrow_sweep_once(escrow)

        assert expired == []
        assert entry.status == EscrowStatus.RELEASED
        assert "attestation_release_error" not in entry.metadata
        assert "attestation_release_attempts" not in entry.metadata
        assert rpc.refund_calls == []

    def test_sweep_is_idempotent(self, env):
        escrow, rpc = env
        rpc.rows = [_attestation_row("t-idem")]
        _locked(escrow, "t-idem")

        _escrow_sweep_once(escrow)
        _escrow_sweep_once(escrow)

        assert len(rpc.release_calls) == 1
        entry = escrow.get_escrow_for_task("t-idem")
        assert entry.status == EscrowStatus.RELEASED


class TestEscrowEvidenceStamping:
    """The message hook records delivery/attestation evidence on LOCKED rows.

    #3435: stamping now requires a ``verified`` envelope signed by the
    escrow's bound party — ``PROVIDER`` for ``task_result``, ``BUYER`` for
    ``task_attest``.
    """

    def _req(self, message_type: str, content: dict, signer: str | None = None) -> SendMessageRequest:
        return SendMessageRequest(
            sender="buyer", recipient="provider", content=content, message_type=message_type, signer=signer
        )

    def test_task_result_stamps_delivery(self, env):
        escrow, _rpc = env
        entry = _locked(escrow, "t-ev")

        _note_task_escrow_evidence(
            self._req("task_result", {"task_id": "t-ev", "status": "success"}, signer=PROVIDER), "m1", "verified"
        )

        assert entry.metadata["result_delivered_at"]
        assert entry.metadata["result_delivered_message_id"] == "m1"

    def test_failed_result_does_not_stamp_delivery(self, env):
        escrow, _rpc = env
        entry = _locked(escrow, "t-evf")

        _note_task_escrow_evidence(
            self._req("task_result", {"task_id": "t-evf", "status": "failed"}, signer=PROVIDER), "m2", "verified"
        )

        assert "result_delivered_at" not in entry.metadata

    def test_task_attest_stamps_unverified_claim(self, env):
        """A task_attest message stamps ``attestation_claimed_*`` — audit
        evidence only. The verified ``attestation_job_tx_hash`` key (which
        suppresses the unpaid-work flag) is never written from message
        content, so a forged attest cannot hide unpaid work."""
        escrow, _rpc = env
        entry = _locked(escrow, "t-evatt")

        _note_task_escrow_evidence(
            self._req("task_attest", {"task_id": "t-evatt", "job_tx_hash": JOB_TX, "result_hash": "0xrh"}, signer=BUYER),
            "m3",
            "verified",
        )

        assert entry.metadata["attestation_claimed_job_tx_hash"] == JOB_TX
        assert entry.metadata["attestation_claimed_result_hash"] == "0xrh"
        assert "attestation_job_tx_hash" not in entry.metadata

    def test_terminal_entry_not_stamped(self, env):
        escrow, _rpc = env
        entry = _locked(escrow, "t-evt")
        escrow.refund(entry.escrow_id)

        _note_task_escrow_evidence(
            self._req("task_result", {"task_id": "t-evt", "status": "success"}, signer=PROVIDER), "m4", "verified"
        )

        assert "result_delivered_at" not in entry.metadata


class TestAdminSettleEndpoints:
    """The operator review path for the never-attest residual."""

    @pytest.fixture
    def client_env(self, env, monkeypatch):
        escrow, rpc = env
        monkeypatch.setattr(state, "task_distributor", None)
        # Auth-mode disabled keeps the admin gate a no-op so the settle
        # semantics are exercised; the enforce-mode pin below covers the gate.
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "disabled")
        app = FastAPI()
        app.include_router(tasks_router.router, prefix="/v1")
        return TestClient(app), escrow, rpc

    def test_admin_release_without_attestation(self, client_env):
        """Operator override: release a LOCKED escrow with a reason, no
        job_tx_hash — the evidence-based remedy for never-attested work."""
        client, escrow, rpc = client_env
        entry = _locked(escrow, "t-admin-rel")

        resp = client.post(
            f"/v1/tasks/escrow/{entry.escrow_id}/release",
            json={"reason": "delivered result verified off-chain; buyer never attested"},
        )

        assert resp.status_code == 200, resp.text
        assert entry.status == EscrowStatus.RELEASED
        assert entry.metadata["operator_release_reason"].startswith("delivered result")
        assert rpc.release_calls and rpc.release_calls[0]["job_id"] == "t-admin-rel"

    def test_admin_release_with_attestation_verified(self, client_env, monkeypatch):
        """job_tx_hash on the admin path runs the same verification as
        /complete — a bogus hash is refused, not released."""
        client, escrow, rpc = client_env
        entry = _locked(escrow, "t-admin-att")
        # No attestation rows → verification cannot resolve the hash.
        rpc.rows = []

        resp = client.post(
            f"/v1/tasks/escrow/{entry.escrow_id}/release",
            json={"reason": "reviewed", "job_tx_hash": JOB_TX},
        )

        # _verify_buyer_attestation uses transaction_status (returns None
        # here) → 503 retryable, and nothing is released.
        assert resp.status_code == 503, resp.text
        assert entry.status == EscrowStatus.LOCKED

    def test_admin_refund(self, client_env):
        client, escrow, rpc = client_env
        entry = _locked(escrow, "t-admin-ref")

        resp = client.post(
            f"/v1/tasks/escrow/{entry.escrow_id}/refund",
            json={"reason": "buyer abandoned; no result delivered"},
        )

        assert resp.status_code == 200, resp.text
        assert entry.status == EscrowStatus.REFUNDED
        assert entry.metadata["operator_refund_reason"].startswith("buyer abandoned")
        assert rpc.refund_calls and rpc.refund_calls[0]["reason"] == "operator_refund"

    def test_admin_release_rejects_non_locked(self, client_env):
        client, escrow, _rpc = client_env
        entry = _locked(escrow, "t-admin-term")
        escrow.refund(entry.escrow_id)

        resp = client.post(
            f"/v1/tasks/escrow/{entry.escrow_id}/release",
            json={"reason": "too late"},
        )
        assert resp.status_code == 409, resp.text

    def test_admin_endpoints_require_reason(self, client_env):
        client, escrow, _rpc = client_env
        entry = _locked(escrow, "t-admin-noreason")

        resp = client.post(f"/v1/tasks/escrow/{entry.escrow_id}/release", json={})
        assert resp.status_code == 422, resp.text

    def test_admin_gate_enforce_mode_401(self, client_env, monkeypatch):
        """In enforce mode the operator endpoints are admin-gated."""
        client, escrow, _rpc = client_env
        monkeypatch.setattr(settings, "agent_msg_signature_mode", "enforce")
        entry = _locked(escrow, "t-admin-401")

        resp = client.post(
            f"/v1/tasks/escrow/{entry.escrow_id}/release",
            json={"reason": "reviewed"},
        )
        assert resp.status_code == 401, resp.text
