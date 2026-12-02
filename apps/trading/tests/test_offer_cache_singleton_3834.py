"""Pin for #3834 (MEM-TRADING-REDISCLIENT-1): one shared OfferCache.

``OfferSyncService``/``OfferSubscriptionService`` are rebuilt per HTTP
request (``get_offer_sync_service``) and per poll cycle
(``_PollingSyncWrapper``). Each default construction used to build a fresh
``OfferCache`` → ``RedisCache`` → ``redis.from_url`` client + pool +
socket that was never closed — one leaked client per request for the
process lifetime. The no-argument path must now share a single instance.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

from aitbc.trading.offer_cache import get_offer_cache


def test_get_offer_cache_returns_shared_instance() -> None:
    assert get_offer_cache() is get_offer_cache()


def test_offer_sync_service_shares_cache_across_instances() -> None:
    from trading_service.services.offer_sync_service import OfferSyncService

    svc_a = OfferSyncService(AsyncMock())
    svc_b = OfferSyncService(AsyncMock())
    assert svc_a.cache is svc_b.cache
    assert svc_a.cache is get_offer_cache()


def test_offer_subscription_service_shares_cache() -> None:
    from trading_service.services.offer_subscription_service import OfferSubscriptionService

    svc = OfferSubscriptionService()
    assert svc.cache is get_offer_cache()


def test_explicit_cache_arg_still_wins() -> None:
    from aitbc.trading.offer_cache import OfferCache
    from trading_service.services.offer_sync_service import OfferSyncService

    dedicated = OfferCache()
    svc = OfferSyncService(AsyncMock(), cache=dedicated)
    assert svc.cache is dedicated
    assert svc.cache is not get_offer_cache()


def test_get_offer_cache_explicit_args_get_dedicated_instance() -> None:
    from aitbc.trading.offer_types import OfferSyncConfig

    dedicated = get_offer_cache(config=OfferSyncConfig(cache_ttl_seconds=999))
    assert dedicated is not get_offer_cache()
