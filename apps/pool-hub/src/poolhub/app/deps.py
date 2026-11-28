from __future__ import annotations

import hmac
from typing import Annotated, Any, cast

from fastapi import Depends, Header, HTTPException, Query, status
from sqlalchemy import select

from ..database import get_session
from ..models import Miner
from ..redis_cache import get_redis
from ..settings import settings


# These are direct aliases, not wrappers: get_session/get_redis are already
# async generator functions suitable for Depends(). A sync wrapper that
# returns them would inject the generator object itself (no .execute).
get_db_session = get_session

# Alias for routers that import get_db
get_db = get_db_session


get_redis_client = get_redis


def get_miner_id(miner: Annotated[Miner, Depends(get_miner_from_token)]) -> str:
    """Return the authenticated miner's ID.

    Previously returned a static configured miner_id, leaving all service config
    endpoints unauthenticated. It now resolves the real miner from the
    Authorization header.
    """
    return miner.miner_id


async def get_miner_from_token(
    session: Annotated[Any, Depends(get_session)],
    authorization: str | None = Header(default=None),
) -> Miner:
    """Resolve the authenticated miner from the Authorization header.

    Expects ``Authorization: Bearer <api_key>``.  Looks up the miner by
    matching the API key hash.  Missing, malformed, or non-matching headers
    raise 401 — no fallback to a configured or stub miner is allowed.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing or malformed Authorization header")

    import hashlib

    api_key = authorization[7:]
    key_hash = hashlib.sha256(api_key.encode()).hexdigest()
    result = await session.execute(select(Miner).where(Miner.api_key_hash == key_hash))
    miner = result.scalars().first()
    if miner is not None:
        return cast(Miner, miner)

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or unknown API key")


async def get_service_config_writer(
    session: Annotated[Any, Depends(get_session)],
    authorization: str | None = Header(default=None),
    x_poolhub_key: str | None = Header(default=None),
    miner_id: str | None = Query(default=None),
) -> str:
    """Resolve the miner_id a service-config write targets (#3215).

    Exactly one credential is required — never both:

    - ``X-PoolHub-Key`` (operator, ``POOLHUB_COORDINATOR_SHARED_SECRET`` —
      the same secret class as ``/v1/parameters/apply`` and the #3059
      miner-deregister path): may write service configs for ANY miner.
      The target is the ``miner_id`` query parameter, which is required and
      must name an existing miner. When the header is present it asserts
      the operator path, so a wrong key is a 401 — it is never silently
      downgraded to the miner path.
    - ``Authorization: Bearer <api_key>`` (miner): may write only its own
      service configs. An explicit ``miner_id`` query parameter must equal
      the authenticated miner's id (403 otherwise) — this is a privilege
      check on top of authentication, not just auth.

    With neither credential the miner path runs and ``get_miner_from_token``
    raises 401.
    """
    if x_poolhub_key is not None:
        expected = settings.coordinator_shared_secret
        if not expected:
            raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="API key not configured")
        if not hmac.compare_digest(str(x_poolhub_key), str(expected)):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid POOLHUB_COORDINATOR_SHARED_SECRET")
        if not miner_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="operator service-config writes require the miner_id query parameter",
            )
        if await session.get(Miner, miner_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="miner not found")
        return miner_id

    miner = await get_miner_from_token(session, authorization)
    if miner_id is not None and miner_id != miner.miner_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="miners may only write their own service configs",
        )
    return miner.miner_id


# FastAPI dependency wrappers — get_session and get_redis are already async
# generators suitable for direct use with Depends().  Wrapping them with
# ``async for`` on the already-resolved value crashes (AsyncSession has no
# __aiter__), so we expose them directly.
db_session_dep = get_session
redis_dep = get_redis
