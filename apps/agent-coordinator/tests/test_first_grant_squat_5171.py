"""#5171 — a stranger must not squat another agent's first coin grant.

The prior-grant probe matched rows by sender name OR wallet address with no
regard for who wrote the row. Both request fields are free strings on the
open follower route, so a stranger could register a row naming the victim's
wallet — or the victim's agent id with the stranger's own wallet — and the
victim's genuine first grant read "already granted" and parked at manual
review. Unexecuted squatter rows renew for free; executed ones count forever.

The fix rekeys attribution. A row counts against a probe when it is
*self-consistent* with the probe (same sender AND same wallet — retries and
repeat asks by the same pair) or when the row is PROVEN — stamped at creation
because the caller authenticated as the agent it names (signed headers) or
the server itself wrote the row for an authenticated agent (the WS first
grant). Proven rows keep the strong sender-or-wallet attribution the ceiling
needs; everything else is exact-pair only. Authenticated requests whose
sender or wallet contradict the principal are refused — the proof the
auditor asked for.

The pins:

* P1–P4 — the auditor's matrix, seeded at the policy level: victim approved
  in every squat variant, executed or not.
* P5 — control: no stranger rows, victim approved pre- and post-fix.
* P6 — self-consistency: the victim's own paid row still blocks a second ask.
* P7 — the strong-attribution pin: a PROVEN row counts by wallet even when
  the probe pair differs (the money-defense the ceiling exists for).
* P8 — authenticated-but-inconsistent registration is refused 422 — the
  proof-of-ownership enforcement.
* P9 — end-to-end through the real /register route: the auditor's exact
  repro, victim approved.
* P10 — the documented residual: an UNPROVEN pair renamed by its own author
  re-approves. Without caller authentication this trade is irreducible — the
  budget caps and the binding are the outer drain defenses, and the auditor
  ranked victim protection above the pair-rename ceiling.
"""

from datetime import UTC, datetime, timedelta
import pytest

from aitbc.db import agent_db
from aitbc.models import CoinRequest, CoinRequestStatus
from agent_app.services import coin_request_policy

GRANT = 3 * 10**6  # 3 AIT in units
from eth_account import Account as _Account

# #5253: the victim's end-to-end registrations sign with the receiving
# wallet's key — the account is real so registry binding + signature verify.
VICTIM_ACCT = _Account.from_key("0x" + "aa" * 31 + "01")
VICTIM_W = VICTIM_ACCT.address
VICTIM_W2 = "0x" + "cc" * 20
ATTACKER_W = "0x" + "bb" * 20
TX = "0x" + "ab" * 32


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
def squat_env(coin_request_env):
    """The probe semantics these pins exercise do not consult the registry —
    the conftest all-bound binding stub passes every wallet, which is fine:
    wallet-binding is #3401's pin suite, not this one's."""
    yield


def _seed_row(session, rid, *, sender, wallet, paid=False, proven=None):
    now = _now()
    kwargs = {
        "id": rid,
        "sender": sender,
        "recipient": "hub-coordinator",
        "amount": GRANT,
        "wallet_address": wallet,
        "status": CoinRequestStatus.APPROVED,
        "approval_mode": "automatic",
        "approved_by": "coin-request-policy",
        "approved_at": now,
        "transaction_hash": (TX if paid else None),
        "created_at": now,
        "expires_at": now + timedelta(hours=24),
    }
    if proven is not None:
        import inspect

        if "sender_proven" in inspect.signature(CoinRequest.__init__).parameters or hasattr(CoinRequest, "sender_proven"):
            kwargs["sender_proven"] = proven
        # pre-fix the column does not exist: the pin then exercises the legacy
        # strong-attribution semantics, which pass for the same invariant —
        # the mechanism differs, the ceiling outcome is identical.
    session.add(CoinRequest(**kwargs))
    session.commit()


def _victim_decision(session):
    return coin_request_policy.decide(session, "victim", GRANT, VICTIM_W, sender_proven=1)


class TestAuditorMatrix:
    def test_p1_stranger_names_victim_wallet_unexecuted_victim_approved(self, squat_env):
        with agent_db.get_db_session() as session:
            _seed_row(session, "sq1", sender="stranger", wallet=VICTIM_W, paid=False)
            status, reason = _victim_decision(session)
        assert status is CoinRequestStatus.APPROVED, f"victim squatted by stranger wallet row: {reason}"

    def test_p2_stranger_names_victim_wallet_executed_victim_approved(self, squat_env):
        with agent_db.get_db_session() as session:
            _seed_row(session, "sq2", sender="stranger", wallet=VICTIM_W, paid=True)
            status, reason = _victim_decision(session)
        assert status is CoinRequestStatus.APPROVED, f"victim squatted by executed stranger row: {reason}"

    def test_p3_stranger_names_victim_agent_id_unexecuted_victim_approved(self, squat_env):
        with agent_db.get_db_session() as session:
            _seed_row(session, "sq3", sender="victim", wallet=ATTACKER_W, paid=False)
            status, reason = _victim_decision(session)
        assert status is CoinRequestStatus.APPROVED, f"victim squatted by sender-matched stranger row: {reason}"

    def test_p4_stranger_names_victim_agent_id_executed_victim_approved(self, squat_env):
        with agent_db.get_db_session() as session:
            _seed_row(session, "sq4", sender="victim", wallet=ATTACKER_W, paid=True)
            status, reason = _victim_decision(session)
        assert status is CoinRequestStatus.APPROVED, f"victim squatted by executed sender-matched row: {reason}"

    def test_p5_control_no_stranger_rows_victim_approved(self, squat_env):
        with agent_db.get_db_session() as session:
            status, reason = _victim_decision(session)
        assert status is CoinRequestStatus.APPROVED, f"control broken: {reason}"

    def test_p6_victims_own_paid_row_still_blocks_second_ask(self, squat_env):
        with agent_db.get_db_session() as session:
            _seed_row(session, "sq6", sender="victim", wallet=VICTIM_W, paid=True)
            status, reason = _victim_decision(session)
        assert status is CoinRequestStatus.PENDING, f"the victim's own paid grant must count: got {status} {reason}"


class TestProvenAttribution:
    def test_p7_proven_row_counts_by_wallet_across_senders(self, squat_env):
        """The ceiling's money-defense: a proven row paying VICTIM_W counts
        against any later ask for VICTIM_W, whatever sender the ask uses —
        because proven rows can only be written by the party they name."""
        with agent_db.get_db_session() as session:
            _seed_row(session, "sq7", sender="victim", wallet=VICTIM_W, paid=True, proven=1)
            status, reason = coin_request_policy.decide(session, "victim", GRANT, VICTIM_W2, sender_proven=1)
        assert status is CoinRequestStatus.PENDING, (
            f"a proven first grant must hold the one-per-agent ceiling across wallets: got {status} {reason}"
        )

    def test_p8_authenticated_inconsistent_registration_refused(self, squat_env, bare_client):
        """The proof enforcement: a caller authenticated as `victim` may not
        name a wallet that is not victim's identity — nor another sender."""
        from agent_app.services.agent_auth import AgentPrincipal, optional_agent

        from .conftest import API_KEY

        bare_client.app.dependency_overrides[optional_agent] = lambda: AgentPrincipal(agent_id="victim", wallet=VICTIM_W)
        try:
            resp = bare_client.post(
                "/api/v1/agent/coin-requests/register",
                json={
                    "request_id": "sq8-bad",
                    "sender": "victim",
                    "recipient": "hub-coordinator",
                    "amount": GRANT,
                    "wallet_address": ATTACKER_W,
                },
                headers={"x-api-key": API_KEY},
            )
            assert resp.status_code == 422, (
                f"inconsistent authenticated request must refuse: {resp.status_code} {resp.text[:200]}"
            )
            resp2 = bare_client.post(
                "/api/v1/agent/coin-requests/register",
                json={
                    "request_id": "sq8-bad2",
                    "sender": "attacker",
                    "recipient": "hub-coordinator",
                    "amount": GRANT,
                    "wallet_address": VICTIM_W,
                },
                headers={"x-api-key": API_KEY},
            )
            assert resp2.status_code == 422, (
                f"authenticated request naming another agent id must refuse: {resp2.status_code} {resp2.text[:200]}"
            )
        finally:
            bare_client.app.dependency_overrides.clear()

    def test_p9_end_to_end_auditor_repro_victim_approved(self, squat_env, bare_client, monkeypatch):
        """The auditor's exact repro through the real route: stranger registers
        a row naming the victim's agent id with the stranger's own wallet —
        the victim's own registration must still auto-approve."""
        from .conftest import API_KEY

        stranger = bare_client.post(
            "/api/v1/agent/coin-requests/register",
            json={
                "request_id": "sq9-squat",
                "sender": "victim",
                "recipient": "hub-coordinator",
                "amount": 1,
                "wallet_address": ATTACKER_W,
            },
            headers={"x-api-key": API_KEY},
        )
        assert stranger.status_code == 200, stranger.text[:200]
        # #5253: the victim proves key-holding — signed with the receiving
        # wallet's key over a real registry binding. The stranger above stays
        # unsigned: a stranger cannot sign as the victim, which is the point.

        from .conftest import coin_signing

        signing = coin_signing(monkeypatch)
        signing.bind("victim", VICTIM_ACCT)
        body = {
            "request_id": "sq9-victim",
            "sender": "victim",
            "recipient": "hub-coordinator",
            "amount": GRANT,
            "wallet_address": VICTIM_W,
        }
        victim = signing.post_signed(
            bare_client, "/api/v1/agent/coin-requests/register", body, "victim", VICTIM_ACCT, key=API_KEY
        )
        assert victim.status_code == 200, victim.text[:200]
        assert victim.json()["status"] == CoinRequestStatus.APPROVED.value, f"auditor repro still squats: {victim.json()}"

    def test_p11_authenticated_consistent_registration_stamps_proven_and_binds_strongly(self, squat_env, bare_client):
        """End-to-end positive proof: an authenticated consistent registration
        auto-approves, writes sender_proven=1, and the row then binds with
        strong attribution — a later ask by the same agent for a DIFFERENT
        registered wallet parks, because the proven first grant counts."""
        from agent_app.services.agent_auth import AgentPrincipal, optional_agent

        from .conftest import API_KEY

        bare_client.app.dependency_overrides[optional_agent] = lambda: AgentPrincipal(agent_id="victim", wallet=VICTIM_W)
        try:
            resp = bare_client.post(
                "/api/v1/agent/coin-requests/register",
                json={
                    "request_id": "sq11",
                    "sender": "victim",
                    "recipient": "hub-coordinator",
                    "amount": GRANT,
                    "wallet_address": VICTIM_W,
                },
                headers={"x-api-key": API_KEY},
            )
            assert resp.status_code == 200, resp.text[:200]
        finally:
            bare_client.app.dependency_overrides.clear()
        with agent_db.get_db_session() as session:
            row = session.query(CoinRequest).filter(CoinRequest.id == "sq11").one()
            assert int(row.sender_proven or 0) == 1, "a consistent authenticated registration must stamp proven"
            status, reason = coin_request_policy.decide(session, "victim", GRANT, VICTIM_W2, sender_proven=1)
        assert status is CoinRequestStatus.PENDING, (
            f"a proven first grant must bind across wallets even unexecuted: got {status} {reason}"
        )

    def test_p10_rename_residual_is_the_documented_trade(self, squat_env):
        """An unproven row's exact pair counts — so a pair renamed by its own
        author does not, and the repeat ask approves. This is the deliberate
        trade: without cryptographic caller proof, same-wallet-multi-pay and
        the wallet-squat are irreducible mirror images, and the auditor chose
        victim protection. Budgets and identity-binding remain the outer
        drain defenses; authenticated (proven) flows keep the strong ceiling."""
        with agent_db.get_db_session() as session:
            _seed_row(session, "sq10", sender="victim", wallet=VICTIM_W, paid=True)
            status, _ = coin_request_policy.decide(session, "victim-renamed", GRANT, VICTIM_W, sender_proven=1)
        assert status is CoinRequestStatus.APPROVED, "the documented residual must read exactly as designed"
