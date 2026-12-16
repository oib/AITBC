"""Router tests for /v1/market/providers/{id}/bonds* and /v1/market/bonds/{id} (#1289 round 9 batch 6).

Real ProviderBond domain + sqlite. require_auth accepts any valid JWT.

#1915: create_bond no longer trusts caller-supplied amounts — it verifies
``bond_id`` against the chain's ``/rpc/bond/provider/{wallet}`` listing and
derives amount/status from the chain record. These tests stub
``BlockchainService.list_provider_bonds`` with a per-wallet registry.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi.testclient import TestClient

from aitbc.auth import create_access_token
from aitbc.exceptions import NetworkError

from coordinator_api.contexts.blockchain.services.blockchain import BlockchainService
from coordinator_api.contexts.infrastructure.domain.miner import Miner
from coordinator_api.contexts.infrastructure.domain.user import User, Wallet

# #1967: the miner wallet must be a real key — bond creation now requires an
# EIP-191 signature over the server-issued challenge. Deterministic key so
# the tests can sign; OTHER_WALLET stays a bare address (never signs).
BOND_KEY = "0x" + "5a" * 32
PROVIDER_WALLET = Account.from_key(BOND_KEY).address
OTHER_WALLET = "0x2222222222222222222222222222222222222222"
UNITS_PER_AIT = 36_000_000


@pytest.fixture(autouse=True)
def _chain_bonds(monkeypatch):
    """Stub the chain bond listing: registry maps provider wallet -> bond entries."""
    registry: dict[str, list[dict]] = {}

    def fake_list(self, provider_address: str) -> dict:
        return {"success": True, "provider": provider_address, "bonds": list(registry.get(provider_address, []))}

    monkeypatch.setattr(BlockchainService, "list_provider_bonds", fake_list)
    return registry


@pytest.fixture(autouse=True)
def _bound_providers(db_session):
    """#1881: bond mutations now require provider ownership — seed miners
    p1/p2/p3/ghost2 paying out to provider-1's wallet."""
    db_session.add(User(id="provider-1", email="provider-1@aitbc.local", username="provider-1"))
    db_session.add(Wallet(user_id="provider-1", address=PROVIDER_WALLET))
    for pid in ("p1", "p2", "p3", "ghost2"):
        db_session.add(Miner(id=pid, capabilities={"wallet_address": PROVIDER_WALLET}))
    db_session.add(Miner(id="nowallet", capabilities={}))
    db_session.commit()


def _chain_bond(bond_id: str, amount_ait: str, status: str = "active") -> dict:
    return {
        "bond_id": bond_id,
        "amount": int(Decimal(amount_ait) * UNITS_PER_AIT),
        "status": status,
        "locked_until": None,
    }


def _seed_chain_bond(registry: dict, wallet: str, bond_id: str, amount_ait: str, status: str = "active") -> None:
    registry.setdefault(wallet, []).append(_chain_bond(bond_id, amount_ait, status))


BASE = "/v1/market"


def _headers(sub: str = "provider-1", role: str = "client") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(sub, role)}"}


def _proof(client: TestClient, provider_id: str, headers: dict[str, str] | None = None) -> dict:
    """#1967: run the bond-wallet challenge and return the proof fields."""
    challenge = client.post(f"{BASE}/providers/{provider_id}/bonds/challenge", headers=headers or _headers()).json()
    account = Account.from_key(BOND_KEY)
    signed = account.sign_message(encode_defunct(text=challenge["message"]))
    return {"challenge_nonce": challenge["nonce"], "wallet_signature": "0x" + signed.signature.hex()}


def _create_bond(
    client: TestClient,
    provider_id: str,
    payload: dict,
    headers: dict[str, str] | None = None,
):
    """POST create-bond with a fresh #1967 wallet proof attached."""
    hdrs = headers or _headers()
    return client.post(
        f"{BASE}/providers/{provider_id}/bonds",
        json={**payload, **_proof(client, provider_id, hdrs)},
        headers=hdrs,
    )


class TestBondAuth:
    def test_requires_auth(self, client: TestClient) -> None:
        assert client.post(f"{BASE}/providers/p1/bonds", json={}).status_code == 401
        assert client.get(f"{BASE}/providers/p1/eligibility").status_code == 401
        assert client.get(f"{BASE}/bonds/b1").status_code == 401

    def test_any_role_accepted(self, client: TestClient) -> None:
        # require_auth is role-agnostic — miner/admin/client tokens all pass
        for role in ("client", "miner", "admin"):
            resp = client.get(f"{BASE}/providers/p1/eligibility", headers=_headers("u", role))
            assert resp.status_code == 200, role

    def test_denied_detail_names_owner_wallet(self, client: TestClient) -> None:
        """#4625: the 403 must say who owns the provider, not just 'not the provider owner'."""
        resp = client.post(f"{BASE}/providers/p1/bonds/challenge", headers=_headers("mallory"))
        assert resp.status_code == 403
        detail = resp.json()["detail"]
        assert "p1" in detail
        assert PROVIDER_WALLET.lower() in detail.lower()
        assert "auth login" in detail

    def test_denied_detail_unknown_miner(self, client: TestClient) -> None:
        resp = client.post(f"{BASE}/providers/ghost-miner/bonds/challenge", headers=_headers("mallory"))
        assert resp.status_code == 403
        assert "no miner registered" in resp.json()["detail"]

    def test_denied_detail_miner_without_wallet(self, client: TestClient) -> None:
        resp = client.post(f"{BASE}/providers/nowallet/bonds/challenge", headers=_headers("mallory"))
        assert resp.status_code == 403
        assert "no registered wallet" in resp.json()["detail"]


class TestBondLifecycle:
    def test_create_below_floor_pending(self, client: TestClient, _chain_bonds) -> None:
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-1", "0.5")
        resp = _create_bond(client, "p1", {"bond_id": "cb-1", "required_amount": "0.1"})
        assert resp.status_code == 200
        body = resp.json()
        # required_amount raised to the global floor (default 1)
        assert Decimal(body["required_amount"]) == Decimal("1")
        assert body["status"] == "pending"  # chain amount 0.5 < 1
        assert body["provider_id"] == "p1"
        assert body["bond_id"] == "cb-1"
        # chain provenance is recorded on the row
        assert body["meta"]["chain_bond_id"] == "cb-1"
        assert body["meta"]["chain_amount_units"] == int(Decimal("0.5") * UNITS_PER_AIT)

    def test_create_meeting_floor_active(self, client: TestClient, _chain_bonds) -> None:
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-2", "5")
        resp = _create_bond(client, "p1", {"bond_id": "cb-2", "required_amount": "2"})
        body = resp.json()
        assert body["status"] == "active"
        # amount comes from the CHAIN record, not the request body
        assert Decimal(body["amount"]) == Decimal("5")

    def test_caller_amount_is_ignored(self, client: TestClient, _chain_bonds) -> None:
        """#1915 core: a self-declared amount must not inflate the bond."""
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-3", "5")
        resp = _create_bond(client, "p1", {"bond_id": "cb-3", "amount": "999"})
        assert Decimal(resp.json()["amount"]) == Decimal("5")

    def test_create_is_upsert(self, client: TestClient, _chain_bonds) -> None:
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-a", "5")
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-b", "9")
        _create_bond(client, "p1", {"bond_id": "cb-a"})
        resp = _create_bond(client, "p1", {"bond_id": "cb-b"})
        assert Decimal(resp.json()["amount"]) == Decimal("9")
        # still one record
        elig = client.get(f"{BASE}/providers/p1/eligibility", headers=_headers()).json()
        assert elig["eligible"] is True

    def test_missing_bond_id_rejected(self, client: TestClient) -> None:
        resp = client.post(f"{BASE}/providers/p1/bonds", json={"amount": "5"}, headers=_headers())
        assert resp.status_code == 400

    def test_unknown_onchain_bond_rejected(self, client: TestClient, _chain_bonds) -> None:
        resp = _create_bond(client, "p1", {"bond_id": "cb-nope"})
        assert resp.status_code == 400
        assert "not an on-chain bond" in resp.json()["detail"]

    def test_other_providers_bond_rejected(self, client: TestClient, _chain_bonds) -> None:
        """A bond the chain attributes to a different wallet cannot be claimed."""
        _seed_chain_bond(_chain_bonds, OTHER_WALLET, "cb-other", "50")
        resp = _create_bond(client, "p1", {"bond_id": "cb-other"})
        assert resp.status_code == 400

    def test_non_active_onchain_bond_rejected(self, client: TestClient, _chain_bonds) -> None:
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-rel", "5", status="released")
        resp = _create_bond(client, "p1", {"bond_id": "cb-rel"})
        assert resp.status_code == 400
        assert "not active" in resp.json()["detail"]

    def test_provider_without_wallet_rejected(self, client: TestClient, _chain_bonds) -> None:
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-4", "5")
        resp = client.post(f"{BASE}/providers/nowallet/bonds", json={"bond_id": "cb-4"}, headers=_headers("admin", "admin"))
        assert resp.status_code == 400
        assert "no registered wallet" in resp.json()["detail"]

    def test_chain_unreachable_is_502(self, client: TestClient, monkeypatch) -> None:
        def boom(self, provider_address: str) -> dict:
            raise NetworkError("chain down")

        monkeypatch.setattr(BlockchainService, "list_provider_bonds", boom)
        resp = _create_bond(client, "p1", {"bond_id": "cb-x"})
        assert resp.status_code == 502

    def test_eligibility_no_bond(self, client: TestClient) -> None:
        resp = client.get(f"{BASE}/providers/ghost/eligibility", headers=_headers())
        body = resp.json()
        assert body["eligible"] is False
        assert body["status"] == "pending"

    def test_get_bond_by_id_404(self, client: TestClient) -> None:
        assert client.get(f"{BASE}/bonds/nope", headers=_headers()).status_code == 404

    def test_get_bond_by_id_roundtrip(self, client: TestClient, _chain_bonds) -> None:
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-5", "3")
        created = _create_bond(client, "p2", {"bond_id": "cb-5"}).json()
        resp = client.get(f"{BASE}/bonds/{created['id']}", headers=_headers())
        assert resp.status_code == 200
        assert resp.json()["provider_id"] == "p2"

    def test_manual_slash_leaves_active_bond_unchanged(self, client: TestClient, _chain_bonds) -> None:
        """#2966: the retired manual slash route is deprecated and fails closed —
        lock/release bookkeeping still works, but slash changes nothing."""
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-6", "5")
        created = _create_bond(client, "p3", {"bond_id": "cb-6"})
        assert created.status_code == 200, created.text
        bond_id = created.json()["id"]
        locked = client.post(f"{BASE}/providers/p3/bonds/lock", headers=_headers()).json()
        assert locked["status"] == "locked"
        # amount preserved through transitions
        assert Decimal(locked["amount"]) == Decimal("5")
        released = client.post(f"{BASE}/providers/p3/bonds/release", headers=_headers()).json()
        assert released["status"] == "active"
        before = client.get(f"{BASE}/bonds/{bond_id}", headers=_headers()).json()
        resp = client.post(f"{BASE}/providers/p3/bonds/slash", json={"reason": "fraud"}, headers=_headers())
        assert resp.status_code == 409
        assert "unavailable" in resp.json()["detail"]
        after = client.get(f"{BASE}/bonds/{bond_id}", headers=_headers()).json()
        assert after == before
        elig = client.get(f"{BASE}/providers/p3/eligibility", headers=_headers()).json()
        assert elig["eligible"] is True

    def test_transitions_without_bond_are_404_not_ghost_rows(self, client: TestClient) -> None:
        """#2359: lock/release/slash on a provider with no bond must not upsert
        a ghost ProviderBond row — the paid sweep found liquidated ghosts for
        provider/bond ids that never existed."""
        for action in ("lock", "release", "slash"):
            kwargs = {"json": {"reason": "x"}} if action == "slash" else {}
            resp = client.post(f"{BASE}/providers/ghost2/bonds/{action}", headers=_headers(), **kwargs)
            assert resp.status_code == 404, action
            assert "no bond" in resp.json()["detail"]
        elig = client.get(f"{BASE}/providers/ghost2/eligibility", headers=_headers()).json()
        assert elig["status"] == "pending"  # no row was created


class TestEligibilityChainReverify:
    """#1926: eligibility reads re-verify the local projection against chain —
    a bond released/slashed on-chain post-activation must stop qualifying."""

    def _active_bond(self, client: TestClient, _chain_bonds, bond_id: str = "cb-r1") -> dict:
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, bond_id, "5")
        resp = _create_bond(client, "p1", {"bond_id": bond_id})
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_chain_release_marks_ineligible(self, client: TestClient, _chain_bonds, monkeypatch) -> None:
        monkeypatch.setenv("COORDINATOR_BOND_CHAIN_REVERIFY_SECONDS", "0")
        self._active_bond(client, _chain_bonds)
        assert client.get(f"{BASE}/providers/p1/eligibility", headers=_headers()).json()["eligible"] is True
        # Bond released on-chain after local activation.
        _chain_bonds[PROVIDER_WALLET][0]["status"] = "released"
        elig = client.get(f"{BASE}/providers/p1/eligibility", headers=_headers()).json()
        assert elig["eligible"] is False
        assert elig["status"] == "released"

    def test_chain_slash_marks_liquidated(self, client: TestClient, _chain_bonds, monkeypatch) -> None:
        monkeypatch.setenv("COORDINATOR_BOND_CHAIN_REVERIFY_SECONDS", "0")
        self._active_bond(client, _chain_bonds)
        _chain_bonds[PROVIDER_WALLET][0]["status"] = "slashed"
        elig = client.get(f"{BASE}/providers/p1/eligibility", headers=_headers()).json()
        assert elig["eligible"] is False
        assert elig["status"] == "liquidated"

    def test_chain_amount_drift_reconciles(self, client: TestClient, _chain_bonds, monkeypatch) -> None:
        monkeypatch.setenv("COORDINATOR_BOND_CHAIN_REVERIFY_SECONDS", "0")
        self._active_bond(client, _chain_bonds)
        _chain_bonds[PROVIDER_WALLET][0]["amount"] = int(Decimal("2") * UNITS_PER_AIT)
        elig = client.get(f"{BASE}/providers/p1/eligibility", headers=_headers()).json()
        assert Decimal(elig["amount"]) == Decimal("2")

    def test_rpc_failure_keeps_local_answer_on_read(self, client: TestClient, db_session, monkeypatch) -> None:
        """Read path is not money-moving: an RPC outage must not flip the
        reported eligibility — the local projection stands."""
        from coordinator_api.contexts.market.domain.provider_bond import (
            ProviderBondStatus,
            set_provider_bond_status,
        )

        set_provider_bond_status(
            db_session,
            "p1",
            ProviderBondStatus.ACTIVE,
            amount=Decimal("5"),
            required_amount=Decimal("1"),
            bond_id="cb-local",
        )

        def _raise(self, provider_address: str) -> dict:
            raise NetworkError("chain unreachable")

        monkeypatch.setattr(BlockchainService, "list_provider_bonds", _raise)
        elig = client.get(f"{BASE}/providers/p1/eligibility", headers=_headers()).json()
        assert elig["eligible"] is True
        assert elig["status"] == "active"

    def test_reconcile_returns_none_on_rpc_error(self, db_session, monkeypatch) -> None:
        """Money-moving callers get None (fail closed) when chain can't be consulted."""
        from coordinator_api.contexts.market.domain.provider_bond import (
            ProviderBondStatus,
            reconcile_provider_bond,
            set_provider_bond_status,
        )

        set_provider_bond_status(
            db_session,
            "p1",
            ProviderBondStatus.ACTIVE,
            amount=Decimal("5"),
            required_amount=Decimal("1"),
            bond_id="cb-local",
        )

        def _raise(self, provider_address: str) -> dict:
            raise NetworkError("chain unreachable")

        monkeypatch.setattr(BlockchainService, "list_provider_bonds", _raise)
        assert reconcile_provider_bond(db_session, "p1") is None

    def test_reconcile_ttl_skips_repeat_rpc(self, db_session, _chain_bonds, monkeypatch) -> None:
        """A fresh chain_verified_at suppresses the next RPC within the TTL."""
        from coordinator_api.contexts.market.domain.provider_bond import (
            ProviderBondStatus,
            reconcile_provider_bond,
            set_provider_bond_status,
        )

        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-ttl", "5")
        set_provider_bond_status(
            db_session,
            "p1",
            ProviderBondStatus.ACTIVE,
            amount=Decimal("5"),
            required_amount=Decimal("1"),
            bond_id="cb-ttl",
        )
        calls = {"n": 0}
        real = BlockchainService.list_provider_bonds

        def counting(self, provider_address: str) -> dict:
            calls["n"] += 1
            return real(self, provider_address)

        monkeypatch.setattr(BlockchainService, "list_provider_bonds", counting)
        assert reconcile_provider_bond(db_session, "p1") is not None
        assert reconcile_provider_bond(db_session, "p1") is not None
        assert calls["n"] == 1


class TestLiquidatedBondReactivation:
    """#2245: a liquidated bond must not resurrect without a new on-chain lock.

    Re-POSTing the same ``bond_id`` only re-verifies the old chain record —
    it must 409. A *different* ``bond_id`` is a genuinely new BOND_LOCK and
    is the legitimate recovery path. The local lock/release bookkeeping
    endpoints carry no chain verification, so they must refuse terminal
    states outright.
    """

    def _liquidated(self, db_session, provider_id: str = "p1", bond_id: str = "cb-liq") -> None:
        """Persist a terminal bond row directly — the retired slash endpoint
        no longer liquidates, and a chain ``slashed`` entry cannot be bound
        through create (it requires ``active``)."""
        from coordinator_api.contexts.market.domain.provider_bond import ProviderBondStatus, set_provider_bond_status

        set_provider_bond_status(
            db_session,
            provider_id,
            ProviderBondStatus.LIQUIDATED,
            amount=Decimal("5"),
            required_amount=Decimal("1"),
            bond_id=bond_id,
        )

    def test_topup_same_bond_id_status_unchanged(self, client: TestClient, _chain_bonds, db_session) -> None:
        from sqlmodel import select

        from coordinator_api.contexts.market.domain.provider_bond import ProviderBond

        self._liquidated(db_session)
        resp = _create_bond(client, "p1", {"bond_id": "cb-liq", "required_amount": "0.5"})
        assert resp.status_code == 409
        rows = db_session.exec(select(ProviderBond).where(ProviderBond.provider_id == "p1")).all()
        assert len(rows) == 1
        assert rows[0].status == "liquidated"
        assert rows[0].bond_id == "cb-liq"

    def test_new_bond_id_is_legitimate_recovery(self, client: TestClient, _chain_bonds, db_session) -> None:
        from sqlmodel import select

        from coordinator_api.contexts.market.domain.provider_bond import ProviderBond

        self._liquidated(db_session)
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-new", "7")
        resp = _create_bond(client, "p1", {"bond_id": "cb-new", "required_amount": "1"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "active"
        row = db_session.exec(select(ProviderBond).where(ProviderBond.provider_id == "p1")).first()
        assert row.bond_id == "cb-new"
        assert row.status == "active"

    def test_lock_and_release_refuse_liquidated(self, client: TestClient, _chain_bonds, db_session) -> None:
        self._liquidated(db_session)
        locked = client.post(f"{BASE}/providers/p1/bonds/lock", headers=_headers())
        assert locked.status_code == 409
        released = client.post(f"{BASE}/providers/p1/bonds/release", headers=_headers())
        assert released.status_code == 409

    def test_release_refuses_released_bond(self, client: TestClient, _chain_bonds, db_session) -> None:
        from coordinator_api.contexts.market.domain.provider_bond import ProviderBondStatus, set_provider_bond_status

        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-rel2", "5")
        assert _create_bond(client, "p2", {"bond_id": "cb-rel2"}).status_code == 200
        set_provider_bond_status(db_session, "p2", ProviderBondStatus.RELEASED, bond_id="cb-rel2")
        resp = client.post(f"{BASE}/providers/p2/bonds/release", headers=_headers())
        assert resp.status_code == 409


class TestBondSuspensionLifecycle:
    """#2966: admin suspension -> provider appeal -> admin review -> restore.

    The suspension is a local eligibility flag only — it never moves funds,
    the automatic slasher still sees the bond, and only a matching accepted
    appeal lifts it, verified against a fresh chain point-read.
    """

    def _active_bond(self, client: TestClient, _chain_bonds, bond_id: str = "cb-susp", amount: str = "5") -> dict:
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, bond_id, amount)
        resp = _create_bond(client, "p1", {"bond_id": bond_id})
        assert resp.status_code == 200, resp.text
        return resp.json()

    def _suspend(self, client: TestClient, bond_id: str = "cb-susp", headers: dict | None = None):
        return client.post(
            f"{BASE}/providers/p1/bonds/suspend",
            json={"bond_id": bond_id, "reason": "operator review"},
            headers=headers or _headers("admin-1", "admin"),
        )

    def _count_chain_reads(self, monkeypatch) -> dict:
        """Wrap the stubbed list RPC and get_bond to prove suspend/rebind
        paths spend zero chain reads and accept spends exactly one."""
        calls = {"list": 0, "get": []}
        real_list = BlockchainService.list_provider_bonds

        def counting_list(self, provider_address: str) -> dict:
            calls["list"] += 1
            return real_list(self, provider_address)

        def counting_get(self, bond_id: str) -> dict:
            calls["get"].append(bond_id)
            return {
                "success": True,
                "bond_id": bond_id,
                "provider": PROVIDER_WALLET,
                "amount": int(Decimal("3") * UNITS_PER_AIT),
                "status": "active",
                "slashed_tx_hash": "0xautoslash",
            }

        monkeypatch.setattr(BlockchainService, "list_provider_bonds", counting_list)
        monkeypatch.setattr(BlockchainService, "get_bond", counting_get)
        return calls

    def test_suspend_blocks_eligibility_rebind_and_bookkeeping(
        self, client: TestClient, _chain_bonds, db_session, monkeypatch
    ) -> None:
        from sqlmodel import select

        from coordinator_api.contexts.market.domain.provider_bond import ProviderBond

        self._active_bond(client, _chain_bonds)
        # Prime the reconcile TTL: create no longer seeds chain_verified_at,
        # so the first eligibility read pays one chain re-verify; reads
        # inside the TTL window then skip the RPC entirely.
        assert client.get(f"{BASE}/providers/p1/eligibility", headers=_headers()).json()["eligible"] is True
        calls = self._count_chain_reads(monkeypatch)
        list_before = calls["list"]

        # Only an admin may suspend — the provider cannot suspend itself.
        assert self._suspend(client, headers=_headers()).status_code == 403

        suspended = self._suspend(client)
        assert suspended.status_code == 200, suspended.text
        body = suspended.json()
        assert body["status"] == "suspended"
        event_id = body["meta"]["suspension_event_id"]
        assert event_id.startswith("bs_")
        assert body["meta"]["suspension_reason"] == "operator review"
        assert body["meta"]["suspended_by"] == "admin-1"
        # Suspending is pure local bookkeeping: no chain reads at all.
        assert calls["list"] == list_before
        assert calls["get"] == []

        elig = client.get(f"{BASE}/providers/p1/eligibility", headers=_headers()).json()
        assert elig["eligible"] is False
        assert elig["status"] == "suspended"

        # Local lock/release bookkeeping keeps working but cannot clear the
        # suspension — the projected status stays "suspended" throughout.
        locked = client.post(f"{BASE}/providers/p1/bonds/lock", headers=_headers())
        assert locked.status_code == 200, locked.text
        assert locked.json()["status"] == "suspended"
        row = db_session.exec(select(ProviderBond).where(ProviderBond.provider_id == "p1")).first()
        assert row.status == "locked"
        released = client.post(f"{BASE}/providers/p1/bonds/release", headers=_headers())
        assert released.status_code == 200, released.text
        assert released.json()["status"] == "suspended"
        db_session.expire_all()
        row = db_session.exec(select(ProviderBond).where(ProviderBond.provider_id == "p1")).first()
        assert row.status == "active"
        assert row.meta["suspension_event_id"] == event_id
        assert client.get(f"{BASE}/providers/p1/eligibility", headers=_headers()).json()["eligible"] is False

        # Neither the same bond_id nor a fresh verified lock can rebind while
        # the suspension is live — both refuse before any chain read.
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-new2", "7")
        for bond_id in ("cb-susp", "cb-new2"):
            resp = _create_bond(client, "p1", {"bond_id": bond_id})
            assert resp.status_code == 409, (bond_id, resp.text)
            assert "suspended" in resp.json()["detail"]
        assert calls["list"] == list_before
        assert calls["get"] == []

    def test_appeal_binds_event_and_accept_restores_fresh_balance(
        self, client: TestClient, _chain_bonds, db_session, monkeypatch
    ) -> None:
        from sqlmodel import select

        from coordinator_api.contexts.market.domain.provider_bond import ProviderBond

        self._active_bond(client, _chain_bonds)
        calls = self._count_chain_reads(monkeypatch)
        suspended = self._suspend(client)
        assert suspended.status_code == 200, suspended.text
        event_id = suspended.json()["meta"]["suspension_event_id"]

        # An appeal naming a different event is refused; an empty one binds
        # the live suspension server-side.
        wrong = client.post(
            "/v1/governance/slash-appeals",
            json={"bond_id": "cb-susp", "reason": "dispute", "slash_event_id": "bs_bogus"},
            headers=_headers(),
        )
        assert wrong.status_code == 409
        appeal = client.post(
            "/v1/governance/slash-appeals",
            json={"bond_id": "cb-susp", "reason": "dispute"},
            headers=_headers(),
        )
        assert appeal.status_code == 201, appeal.text
        assert appeal.json()["slash_event_id"] == event_id
        # One open appeal per suspension event.
        dup = client.post(
            "/v1/governance/slash-appeals",
            json={"bond_id": "cb-susp", "reason": "again"},
            headers=_headers(),
        )
        assert dup.status_code == 409

        # Accept: the chain shows a PARTIAL automatic slash while suspended —
        # the restore uses the fresh 3-AIT balance, never the stale 5.
        resolved = client.post(
            f"/v1/governance/slash-appeals/{appeal.json()['id']}/resolve",
            json={"decision": "accepted", "notes": "chain verified"},
            headers=_headers("admin-1", "admin"),
        )
        assert resolved.status_code == 200, resolved.text
        assert resolved.json()["bond_status"] == "active"
        assert resolved.json()["funds_moved"] is False
        assert calls["get"] == ["cb-susp"]

        db_session.expire_all()
        row = db_session.exec(select(ProviderBond).where(ProviderBond.provider_id == "p1")).first()
        assert row.status == "active"
        assert Decimal(str(row.amount)) == Decimal("3")
        assert "suspension_event_id" not in row.meta
        assert row.meta["resolved_suspension_event_id"] == event_id
        assert row.meta["appeal_resolved_by"] == "admin-1"

        elig = client.get(f"{BASE}/providers/p1/eligibility", headers=_headers()).json()
        assert elig["eligible"] is True
        assert elig["status"] == "active"
        # Acceptance does not seed the reconcile cache: this first post-accept
        # read re-verifies the chain, which still reports the pre-slash 5 —
        # the appeal-time 3 was decision proof, not a frozen projection.
        assert Decimal(elig["amount"]) == Decimal("5")


class TestBondRequiredAmountPreserved:
    """#4782: an omitted ``required_amount`` preserves the stored bar.

    ``aitbc bond top-up`` (and ``bond create`` without ``--required-amount``)
    never sends the field — the old "0.0" default floor-reset a stored 10-AIT
    bar to 1 on every rebind, silently weakening the slash guarantee.
    """

    def test_rebind_without_required_amount_preserves_stored(self, client: TestClient, _chain_bonds) -> None:
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-bar", "12")
        first = _create_bond(client, "p1", {"bond_id": "cb-bar", "required_amount": "10"})
        assert first.status_code == 200, first.text
        assert Decimal(first.json()["required_amount"]) == Decimal("10")

        # Top-up/rebind under a fresh on-chain bond_id, no required_amount.
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-bar2", "12")
        resp = _create_bond(client, "p1", {"bond_id": "cb-bar2"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert Decimal(body["required_amount"]) == Decimal("10")
        assert body["status"] == "active"  # 12 >= preserved 10

    def test_rebind_preserved_bar_can_hold_status_pending(self, client: TestClient, _chain_bonds) -> None:
        """Preserving the bar must not rubber-stamp ACTIVE: chain amount below
        the stored requirement stays PENDING."""
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-bar3", "12")
        _create_bond(client, "p1", {"bond_id": "cb-bar3", "required_amount": "10"})

        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-bar4", "5")
        resp = _create_bond(client, "p1", {"bond_id": "cb-bar4"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert Decimal(body["required_amount"]) == Decimal("10")
        assert body["status"] == "pending"  # 5 < preserved 10 — not the floor's 1

    def test_new_bond_without_required_amount_takes_floor(self, client: TestClient, _chain_bonds) -> None:
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-floor", "3")
        resp = _create_bond(client, "p1", {"bond_id": "cb-floor"})
        assert resp.status_code == 200, resp.text
        assert Decimal(resp.json()["required_amount"]) == Decimal("1")

    def test_explicit_required_amount_still_wins(self, client: TestClient, _chain_bonds) -> None:
        """The preserve rule is for *absent* fields only: an explicit value is
        floor-raised and persisted, including a deliberate lowering."""
        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-x1", "12")
        _create_bond(client, "p1", {"bond_id": "cb-x1", "required_amount": "10"})

        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-x2", "12")
        resp = _create_bond(client, "p1", {"bond_id": "cb-x2", "required_amount": "3"})
        assert resp.status_code == 200, resp.text
        assert Decimal(resp.json()["required_amount"]) == Decimal("3")

        _seed_chain_bond(_chain_bonds, PROVIDER_WALLET, "cb-x3", "12")
        resp = _create_bond(client, "p1", {"bond_id": "cb-x3", "required_amount": "0.5"})
        assert resp.status_code == 200, resp.text
        assert Decimal(resp.json()["required_amount"]) == Decimal("1")  # floor-raised
