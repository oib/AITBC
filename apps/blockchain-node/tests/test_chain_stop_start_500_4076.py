"""#4076 — chain stop/start refusals must not crash ChainActionResponse.

The manager refuses the default chain and already-known chains by returning
``False`` without setting ``error_message`` (it stays ``None``). The endpoint
then built ``ChainActionResponse(success=False, message=None)`` — pydantic
rejected it and the caller saw a 503 that looked like an outage. Deterministic
refusals are now 4xx before the response model runs, and the failure path can
never emit ``message=None``.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from aitbc_chain.network.multi_chain_manager import ChainInstance, ChainStatus, ChainType
from aitbc_chain.rpc.chains import ChainActionRequest, start_chain, stop_chain


def _chain(chain_id: str, status: ChainStatus = ChainStatus.RUNNING) -> ChainInstance:
    return ChainInstance(
        chain_id=chain_id,
        chain_type=ChainType.MICRO,
        status=status,
        db_path=Path("/tmp") / chain_id / "chain.db",
        rpc_port=1,
        p2p_port=2,
    )


def _mgr(
    *,
    chains: dict[str, ChainInstance] | None = None,
    default: str = "default-chain",
) -> MagicMock:
    mgr = MagicMock()
    mgr.default_chain_id = default
    mgr._chains = chains or {}
    mgr.get_chain_status = MagicMock(side_effect=lambda cid: mgr._chains.get(cid))
    mgr.start_chain = AsyncMock(return_value=False)
    mgr.stop_chain = AsyncMock(return_value=False)
    return mgr


def _patch_mgr(mgr: MagicMock):
    return patch("aitbc_chain.rpc.chains.get_multi_chain_manager", return_value=mgr)


class TestStopRefusals:
    @pytest.mark.asyncio
    async def test_stop_default_chain_is_409(self):
        mgr = _mgr(chains={"default-chain": _chain("default-chain")})
        with _patch_mgr(mgr), pytest.raises(HTTPException) as exc:
            await stop_chain(ChainActionRequest(chain_id="default-chain"))
        assert exc.value.status_code == 409
        assert "default chain" in exc.value.detail
        mgr.stop_chain.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stop_unknown_chain_is_404(self):
        mgr = _mgr()
        with _patch_mgr(mgr), pytest.raises(HTTPException) as exc:
            await stop_chain(ChainActionRequest(chain_id="ghost-chain"))
        assert exc.value.status_code == 404
        assert "ghost-chain" in exc.value.detail
        mgr.stop_chain.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stop_refused_without_error_message_still_responds(self):
        """The residual path: manager returns False with error_message=None —
        the response must carry a real message, never None (the 503 crash)."""
        mgr = _mgr(chains={"stopped-chain": _chain("stopped-chain", ChainStatus.STOPPED)})
        with _patch_mgr(mgr):
            resp = await stop_chain(ChainActionRequest(chain_id="stopped-chain"))
        assert resp.success is False
        assert resp.message
        assert "stopped" in resp.message

    @pytest.mark.asyncio
    async def test_stop_failure_surfaces_error_message(self):
        mgr = _mgr(chains={"bad-chain": _chain("bad-chain")})
        mgr._chains["bad-chain"].error_message = "consensus shutdown timed out"
        with _patch_mgr(mgr):
            resp = await stop_chain(ChainActionRequest(chain_id="bad-chain"))
        assert resp.success is False
        assert resp.message == "consensus shutdown timed out"

    @pytest.mark.asyncio
    async def test_stop_success_unchanged(self):
        mgr = _mgr(chains={"ok-chain": _chain("ok-chain")})
        mgr.stop_chain = AsyncMock(return_value=True)
        with _patch_mgr(mgr):
            resp = await stop_chain(ChainActionRequest(chain_id="ok-chain"))
        assert resp.success is True
        assert resp.message == "Chain stopped successfully"


class TestStartRefusals:
    @pytest.mark.asyncio
    async def test_start_default_chain_is_409(self):
        mgr = _mgr(chains={"default-chain": _chain("default-chain")})
        with _patch_mgr(mgr), pytest.raises(HTTPException) as exc:
            await start_chain(ChainActionRequest(chain_id="default-chain"))
        assert exc.value.status_code == 409
        assert "default chain" in exc.value.detail
        mgr.start_chain.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_start_existing_running_chain_is_409(self):
        mgr = _mgr(chains={"live-chain": _chain("live-chain", ChainStatus.RUNNING)})
        with _patch_mgr(mgr), pytest.raises(HTTPException) as exc:
            await start_chain(ChainActionRequest(chain_id="live-chain"))
        assert exc.value.status_code == 409
        assert "already exists" in exc.value.detail
        mgr.start_chain.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_start_error_chain_is_not_refused(self):
        """ERROR rows are evictable — the manager retries them, so no 409."""
        mgr = _mgr(chains={"err-chain": _chain("err-chain", ChainStatus.ERROR)})
        mgr.start_chain = AsyncMock(return_value=True)
        with _patch_mgr(mgr):
            resp = await start_chain(ChainActionRequest(chain_id="err-chain"))
        assert resp.success is True
        mgr.start_chain.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_start_failure_without_error_message_still_responds(self):
        mgr = _mgr()
        with _patch_mgr(mgr):
            resp = await start_chain(ChainActionRequest(chain_id="new-chain"))
        assert resp.success is False
        assert resp.message == "Chain start failed"

    @pytest.mark.asyncio
    async def test_start_success_unchanged(self):
        mgr = _mgr()
        mgr.start_chain = AsyncMock(return_value=True)
        with _patch_mgr(mgr):
            resp = await start_chain(ChainActionRequest(chain_id="new-chain"))
        assert resp.success is True
        assert resp.message == "Chain started successfully"
