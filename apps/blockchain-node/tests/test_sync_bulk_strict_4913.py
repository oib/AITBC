"""#4913: `aitbc sync bulk` printed "Bulk sync completed." and exited 0 when
the remote head fetch failed — a false success. bulk_import_from now takes
``strict=True`` for the one-shot sync_cli path: failures to reach the source
raise BulkSyncSourceError (message carries the URL) instead of silently
returning 0, and sync_cli exits 1. The daemon's periodic sync keeps the
swallow-and-retry behaviour (strict defaults to False).
"""

import hashlib
from contextlib import contextmanager
from datetime import datetime

import httpx
import pytest
from aitbc_chain.metadata import chain_metadata
from aitbc_chain.models import Block
from aitbc_chain.sync import ChainSync
from aitbc_chain.sync_bulk import BulkSyncSourceError
from aitbc_chain.sync_cli import _bulk_import_or_exit
from sqlmodel import Session, create_engine

CHAIN = "test-chain"
PEER = "https://hub.example.invalid"


@pytest.fixture
def session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'strict.db'}", echo=False)
    chain_metadata.create_all(engine)

    @contextmanager
    def _factory():
        with Session(engine) as session:
            yield session

    try:
        yield _factory
    finally:
        engine.dispose()


def _sync(session_factory, client):
    sync = ChainSync(session_factory, chain_id=CHAIN, validate_signatures=False)
    sync._client = client  # type: ignore[assignment]
    return sync


class _UnreachableClient:
    """Every request fails the way a dead/wrong-port source does."""

    async def get(self, url, **kwargs):
        raise httpx.ConnectError(f"connection refused: {url}")

    async def aclose(self):
        return None


class TestStrictSourceFailure:
    @pytest.mark.asyncio
    async def test_failed_head_fetch_raises_with_url(self, session_factory):
        sync = _sync(session_factory, _UnreachableClient())
        with pytest.raises(BulkSyncSourceError) as excinfo:
            await sync.bulk_import_from(PEER, strict=True)
        assert PEER in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_default_mode_still_returns_zero(self, session_factory):
        """The daemon's periodic sync must keep swallow-and-retry: the same
        failure without strict returns 0, not an exception."""
        sync = _sync(session_factory, _UnreachableClient())
        assert await sync.bulk_import_from(PEER) == 0

    @pytest.mark.asyncio
    async def test_strict_unusable_source_raises(self, session_factory):
        sync = _sync(session_factory, _UnreachableClient())
        with pytest.raises(BulkSyncSourceError):
            await sync.bulk_import_from("", strict=True)

    @pytest.mark.asyncio
    async def test_strict_up_to_date_is_a_legit_zero(self, session_factory):
        """A reachable peer we already match is success-with-nothing-to-do,
        not a failure — strict must not turn it into an error."""

        def _h(height):
            return "0x" + hashlib.sha256(f"ours|{height}".encode()).hexdigest()

        parent = "0x00"
        with session_factory() as session:
            for height in range(5):
                block_hash = _h(height)
                session.add(
                    Block(
                        chain_id=CHAIN,
                        height=height,
                        hash=block_hash,
                        parent_hash=parent,
                        proposer="proposer-a",
                        timestamp=datetime(2026, 1, 1, 0, 0, height),
                        tx_count=0,
                    )
                )
                parent = block_hash
            session.commit()

        class _HeadClient:
            async def get(self, url, **kwargs):
                class _Resp:
                    def raise_for_status(self):
                        return None

                    def json(self):
                        return {"height": 4, "hash": _h(4)}

                return _Resp()

            async def aclose(self):
                return None

        sync = _sync(session_factory, _HeadClient())
        assert await sync.bulk_import_from(PEER, strict=True) == 0


class _FakeLogger:
    def __init__(self):
        self.errors = []

    def error(self, msg, *args, **kwargs):
        self.errors.append(msg % args if args else msg)


class _RaisingSync:
    def __init__(self, exc):
        self._exc = exc
        self.calls = []

    async def bulk_import_from(self, source, **kwargs):
        self.calls.append((source, kwargs))
        raise self._exc


class _OkSync:
    def __init__(self, imported):
        self._imported = imported
        self.calls = []

    async def bulk_import_from(self, source, **kwargs):
        self.calls.append((source, kwargs))
        return self._imported


class TestSyncCliWiring:
    @pytest.mark.asyncio
    async def test_source_error_exits_nonzero_and_logs_url(self):
        sync = _RaisingSync(BulkSyncSourceError(f"bulk sync could not fetch remote head from {PEER}"))
        logger = _FakeLogger()
        with pytest.raises(SystemExit) as excinfo:
            await _bulk_import_or_exit(sync, PEER, logger)
        assert excinfo.value.code == 1
        assert PEER in logger.errors[0]
        # strict must actually be requested — without it the daemon path
        # returns 0 and the CLI prints a false "complete" again.
        assert sync.calls == [(PEER, {"strict": True})]

    @pytest.mark.asyncio
    async def test_success_returns_imported_count(self):
        sync = _OkSync(7)
        assert await _bulk_import_or_exit(sync, PEER, _FakeLogger()) == 7
        assert sync.calls == [(PEER, {"strict": True})]
