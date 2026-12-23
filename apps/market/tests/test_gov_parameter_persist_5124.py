"""#5124: a market setting changed by a proposal must survive a restart.

``apply_market_parameter`` did ``setattr(settings, ...)`` and nothing else —
the value lived only in the memory of the running process, so the next
restart silently reverted to the env value while the proposal still read
``executed``. And ``matching_algorithm`` sat on the allowlist without being
a setting at all: such a proposal reported "applied" and did nothing.

Done when: a market value set by a proposal is still in effect after a
restart, and only settings that are used can be changed.
"""

import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from market_service.config import settings
from market_service.storage import get_session_context


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_session_context() as s:
        yield s


def _request(parameter_name: str, new_value, old_value=None, proposal_id: str = "prop-5124"):
    from market_service.routers.catalog import ParameterChangeRequest

    return ParameterChangeRequest(
        proposal_id=proposal_id,
        target_service="market",
        parameter_name=parameter_name,
        old_value=old_value,
        new_value=new_value,
    )


async def _apply(request):
    import inspect

    from market_service.routers.catalog import apply_market_parameter

    result = apply_market_parameter(request, {"sub": "operator"})
    if inspect.isawaitable(result):
        result = await result
    return result


@pytest.mark.asyncio
async def test_applied_value_is_persisted(session):
    """ATTACK: applying a parameter must write it durably — value AND
    proposal_id — not just setattr the running process."""
    from market_service.domain.market import MarketGovernanceParameter
    from sqlmodel import select

    original = settings.default_chain_id
    try:
        result = await _apply(_request("default_chain_id", "chain-after-gov", proposal_id="prop-5124-persist"))
        assert not isinstance(result, type(None)) and (not hasattr(result, "status_code") or result.status_code == 200)
        async with get_session_context() as s:
            row = (
                (
                    await s.execute(
                        select(MarketGovernanceParameter).where(MarketGovernanceParameter.parameter_name == "default_chain_id")
                    )
                )
                .scalars()
                .first()
            )
        assert row is not None, "no durable row — a restart loses the value"
        assert row.value == "chain-after-gov"
        assert row.proposal_id == "prop-5124-persist"
    finally:
        settings.default_chain_id = original
        async with get_session_context() as s:
            from sqlmodel import delete

            await s.execute(
                delete(MarketGovernanceParameter).where(MarketGovernanceParameter.parameter_name == "default_chain_id")
            )
            await s.commit()


@pytest.mark.asyncio
async def test_startup_reloads_governance_overrides(session):
    """ATTACK (done-when): after a restart — settings freshly loaded from
    the environment — the governance-applied value is re-applied."""
    from market_service.domain.market import MarketGovernanceParameter
    from market_service.routers.catalog import load_governance_parameter_overrides

    original = settings.default_chain_id
    try:
        # A previous process applied the override and wrote the durable row.
        async with get_session_context() as s:
            s.add(
                MarketGovernanceParameter(
                    parameter_name="default_chain_id",
                    value="chain-from-proposal",
                    proposal_id="prop-5124-restart",
                )
            )
            await s.commit()

        # The restart: env-derived settings hold the OLD value.
        settings.default_chain_id = "chain-env-original"
        await load_governance_parameter_overrides()
        assert settings.default_chain_id == "chain-from-proposal", (
            f"restart lost the governance value: {settings.default_chain_id}"
        )
    finally:
        settings.default_chain_id = original
        async with get_session_context() as s:
            from sqlmodel import delete

            await s.execute(
                delete(MarketGovernanceParameter).where(MarketGovernanceParameter.parameter_name == "default_chain_id")
            )
            await s.commit()


@pytest.mark.asyncio
async def test_matching_algorithm_is_refused():
    """ATTACK: matching_algorithm is not a setting — nothing reads it. A
    proposal changing it must be refused as unknown, not reported applied."""
    result = await _apply(_request("matching_algorithm", "closest-deadline"))
    status_code = getattr(result, "status_code", 200)
    assert status_code == 400, f"matching_algorithm answered {status_code} — a no-op apply reported as success"


@pytest.mark.asyncio
async def test_wrong_old_value_still_409():
    """CONTROL: the optimistic-concurrency guard is unchanged."""
    original = settings.default_chain_id
    try:
        result = await _apply(_request("default_chain_id", "chain-x", old_value="definitely-wrong"))
        status_code = getattr(result, "status_code", None)
        assert status_code == 409
        assert settings.default_chain_id == original
    finally:
        settings.default_chain_id = original


@pytest.mark.asyncio
async def test_valid_parameter_still_applies():
    """CONTROL: a real parameter change applies and is readable in-process."""
    original = settings.default_chain_id
    try:
        result = await _apply(_request("default_chain_id", "chain-control", proposal_id="prop-5124-control"))
        assert getattr(result, "status_code", 200) in (200, None) or result.get("applied") is True
        assert settings.default_chain_id == "chain-control"
    finally:
        settings.default_chain_id = original
        import importlib

        from sqlmodel import delete

        mod = importlib.import_module("market_service.domain.market")
        model = getattr(mod, "MarketGovernanceParameter", None)
        if model is not None:
            async with get_session_context() as s:
                await s.execute(delete(model).where(model.parameter_name == "default_chain_id"))
                await s.commit()
