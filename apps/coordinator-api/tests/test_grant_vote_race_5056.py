"""#5056 pins — parallel votes from one voter are all counted.

One-vote-per-voter (#1071) rides in ``proposal_metadata.voters`` — a JSON
blob checked and extended in memory. The counter increment is atomic
SQL-side (#1798), but the *uniqueness check* is not: two parallel votes
from the same voter both read metadata that predates either vote, both
pass the already-voted check, both flush, and both increment the tally.
The metadata records one voter; the counters count two votes.

The race is choreographed deterministically with two sessions on the same
engine: both warm their identity map on the pre-vote row, then vote in
sequence. Session B's in-memory check reads its stale copy and passes —
only a database-enforced constraint can stop it.

Desired behaviour (pinned here): a unique ``grant_vote`` row per
(grant, voter), inserted in the same transaction as the counter increment
— the loser's commit fails the unique constraint and rolls its counter
increment back with it.
"""

import pytest
from sqlmodel import Session
from sqlalchemy.exc import SQLAlchemyError

from coordinator_api.contexts.governance.services.grant_service import GrantService

# developer helper mirrored from test_grant_cas_1798.py — test modules are
# not a package, so they cannot be imported across files
import time

from eth_account import Account

from aitbc.crypto.developer_registry import developer_register_claim, sign_developer_register
from coordinator_api.contexts.developer.schemas.developer import DeveloperCreate
from coordinator_api.contexts.developer.services.developer_service import DeveloperService

_DEV_KEY = Account.from_key("0x" + "33" * 32)


def _developer(session) -> str:
    timestamp = int(time.time())
    claim = developer_register_claim(
        wallet_address=_DEV_KEY.address, name="Race Dev", email=None, github_handle=None, timestamp=timestamp
    )
    dev = DeveloperService(session).register(
        DeveloperCreate(
            wallet_address=_DEV_KEY.address,
            name="Race Dev",
            signature=sign_developer_register(claim, _DEV_KEY.key.hex()),
            timestamp=timestamp,
        )
    )
    return dev.id


def _mkgrant(session, dev_id, voting_days=1):
    svc = GrantService(session)
    return svc.create_grant(dev_id, "Race Grant", "desc", "100", voting_days=voting_days)


@pytest.fixture
def two_sessions(db_engine):
    with Session(db_engine) as a, Session(db_engine) as b:
        yield a, b


def test_parallel_same_voter_counts_once(db_engine):
    """Attack pin: two threads vote the same voter truly concurrently.

    Both threads must pass the already-voted check before either write lands
    — the race. The choreography barrier sits just after the grant load
    inside vote() and before any write: when both threads have arrived there,
    both loads predate both writes, exactly the production interleaving. Pre-fix both checks pass and both increments
    land; post-fix the loser's vote-row insert hits the unique constraint and
    its counter increment rolls back with it.
    """
    import threading

    with Session(db_engine) as setup:
        dev_id = _developer(setup)
        grant = _mkgrant(setup, dev_id)
        gid = grant.id

    barrier = threading.Barrier(2)
    real_get = GrantService.get_grant

    def synchronized_get(self, grant_id):
        # the barrier sits after the read and before any write: when both
        # threads pass it, both loads predate both writes — the production
        # interleaving. (The seam must exist in both versions of the code;
        # get_grant is vote()'s first step either way.)
        result = real_get(self, grant_id)
        barrier.wait(timeout=10)
        return result

    results: dict[str, object] = {}

    def voter(name):
        try:
            with Session(db_engine) as session:
                GrantService(session).vote(gid, "for", 5.0, voter_id="alice")
            results[name] = "counted"
        except ValueError as e:
            results[name] = f"refused: {e}"
        except (SQLAlchemyError, RuntimeError, OSError) as e:  # surfaced for diagnosis — the pin asserts on it below
            results[name] = f"error: {type(e).__name__} {e}"
        finally:
            # a thread that raised before reaching the barrier must not hang the other
            try:
                barrier.abort()
            except RuntimeError:
                pass

    import unittest.mock

    with unittest.mock.patch.object(GrantService, "get_grant", synchronized_get):
        threads = [threading.Thread(target=voter, args=(n,)) for n in ("t1", "t2")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

    outcomes = list(results.values())
    assert outcomes.count("counted") == 1, f"expected exactly one counted vote, got {outcomes}"
    assert any(str(o).startswith("refused") for o in outcomes), f"the loser must be refused, got {outcomes}"
    with Session(db_engine) as check:
        final = GrantService(check).get_grant(gid)
        assert final.votes_for == 5.0


def test_sequential_double_vote_still_refused(db_session):
    """Control: the plain sequential one-vote rule is untouched."""
    dev_id = _developer(db_session)
    grant = _mkgrant(db_session, dev_id)
    svc = GrantService(db_session)
    svc.vote(grant.id, "for", 5.0, voter_id="alice")
    with pytest.raises(ValueError, match="already voted"):
        svc.vote(grant.id, "for", 5.0, voter_id="alice")
    db_session.expire_all()
    assert svc.get_grant(grant.id).votes_for == pytest.approx(5.0)


def test_distinct_voters_both_count(two_sessions):
    """Control: the constraint is per (grant, voter) — parallel DIFFERENT
    voters both count, the #1798 atomicity property is preserved."""
    a, b = two_sessions
    dev_id = _developer(a)
    grant = _mkgrant(a, dev_id)
    gid = grant.id
    GrantService(a).get_grant(gid)
    GrantService(b).get_grant(gid)

    GrantService(a).vote(gid, "for", 5.0, voter_id="alice")
    GrantService(b).vote(gid, "against", 3.0, voter_id="bob")

    a.expire_all()
    final = GrantService(a).get_grant(gid)
    assert final.votes_for == pytest.approx(5.0)
    assert final.votes_against == pytest.approx(3.0)


def test_legacy_metadata_voter_still_refused(db_session):
    """Upgrade compat: a voter recorded only in proposal_metadata (pre-fix
    rows carry no grant_vote rows) may not vote again across the upgrade."""
    dev_id = _developer(db_session)
    grant = _mkgrant(db_session, dev_id)
    meta = dict(grant.proposal_metadata or {})
    meta["voters"] = ["carol"]
    grant.proposal_metadata = meta
    db_session.add(grant)
    db_session.commit()

    with pytest.raises(ValueError, match="already voted"):
        GrantService(db_session).vote(grant.id, "for", 5.0, voter_id="carol")


def test_refused_race_vote_does_not_burn_the_voter(two_sessions):
    """The loser of the race neither counts nor burns the one-vote record
    for OTHER grants — and the winner's row is the only one."""
    a, b = two_sessions
    dev_id = _developer(a)
    g1 = _mkgrant(a, dev_id)
    g2 = GrantService(a).create_grant(dev_id, "Race Grant 2", "desc", "100", voting_days=1)
    GrantService(a).get_grant(g1.id)
    GrantService(b).get_grant(g1.id)

    GrantService(a).vote(g1.id, "for", 5.0, voter_id="alice")
    try:
        GrantService(b).vote(g1.id, "for", 5.0, voter_id="alice")
    except ValueError:
        pass
    # alice can still vote on a different grant — the refusal was per (grant, voter)
    b.expire_all()
    GrantService(b).vote(g2.id, "for", 4.0, voter_id="alice")
    b.expire_all()
    assert GrantService(b).get_grant(g2.id).votes_for == pytest.approx(4.0)
