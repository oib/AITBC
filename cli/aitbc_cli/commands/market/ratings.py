"""
Rating commands: rate, ratings, sync-ratings
"""

import os
import time

import click

from aitbc.config.hub import normalize_hub_base
from aitbc.crypto.crypto import sign_transaction_data
from aitbc.market.job_request_signature import jobs_request_message

from ...config import _resolve_market_api_key, get_config
from ...utils import error, info, output, success, warning
from ...utils.http_client import (
    AITBCHTTPClient,
    NetworkError,
    get_logger,
    http_error_detail,
    http_response_status,
    server_answered_status,
)

# Initialize logger
logger = get_logger(__name__)

from ._group import market
from . import get_chain_id, get_market_wallet
from ...utils.error_handling import abort


def _market_base_url(override_url: str | None = None) -> str:
    """Return a public market service URL.

    ``override_url`` wins when given (e.g. via ``--market-url``). The
    configured ``market_service_url`` is used next when it points off the
    local box. Otherwise fall back to the hub's public market endpoint so
    ratings work from any follower.
    """
    if override_url:
        url = override_url.rstrip("/")
        if url.endswith("/v1"):
            url = url[:-3].rstrip("/")
        return url
    config = get_config()
    url = config.market_service_url or ""
    if url and "localhost" not in url and "127.0.0.1" not in url:
        return url.rstrip("/")
    hub = config.hub_discovery_url or "hub.aitbc.invalid"
    return normalize_hub_base(hub) or hub


@market.command(
    name="rate",
    epilog="""Examples:

  aitbc market rate --service-id offer-1 --rating 5

  aitbc market rate --service-id offer-1 --rating 4 --comment 'great service'""",
)
@click.option("--service-id", "service_id", required=True, help="The Service id.")
@click.option("--rating", "rating", required=True, type=float, help="The Rating.")
@click.option("--comment", help="Optional comment/review text")
@click.option("--market-url", help="Override the market service URL")
@click.pass_context
def rate(ctx, service_id: str, rating: float, comment: str, market_url: str):
    """Rate a market service offer on a 1-5 scale.

    #2508: the market requires a wallet signature proving the reviewer —
    the rating is signed by the resolved market wallet (``--wallet`` /
    ``SHOP_WALLET_ADDRESS`` / configured wallet) and ``reviewer_id`` is
    always that wallet's address. There is no self-declared reviewer id.
    """
    try:
        # Validate rating scale
        if not (1.0 <= rating <= 5.0):
            error("Rating must be between 1.0 and 5.0")
            raise click.Abort()

        reviewer_id, private_key, _wallet_name = get_market_wallet(ctx, require_private_key=True)
        if not reviewer_id or not private_key:
            abort(ctx, "market rate requires a signable wallet (pass --wallet/--wallet-path or set SHOP_WALLET_ADDRESS)")
            raise click.Abort()

        # Sign the rating request — the market recovers the signer and
        # requires it to equal reviewer_id (#2508). The binding covers the
        # rating value, comment and reviewer id so the proof cannot be
        # replayed with altered content.
        chain_id = get_chain_id()
        issued_at = int(time.time())
        route = f"/v1/market/offer/{service_id}/rate"
        binding = {"rating": rating, "comment": comment or "", "reviewer_id": reviewer_id}
        message = jobs_request_message(reviewer_id, chain_id, issued_at, route, binding=binding)

        # Call market service API
        client = AITBCHTTPClient(
            base_url=_market_base_url(market_url),
            timeout=10,
            api_key=_resolve_market_api_key(get_config()),
        )
        response = client.post(
            route,
            json={
                "rating": rating,
                "reviewer_id": reviewer_id,
                "comment": comment or "",
                "signer_address": reviewer_id,
                "chain_id": chain_id,
                "issued_at": issued_at,
                "signature": sign_transaction_data(message, private_key),
            },
        )

        if response.get("status") == "success":
            rating_data = response.get("rating", {})
            success("Service rated successfully!")
            output(
                {
                    "service_id": rating_data.get("service_id"),
                    "rating": rating_data.get("rating"),
                    "reviewer_id": rating_data.get("reviewer_id"),
                    "comment": rating_data.get("comment"),
                    "created_at": rating_data.get("created_at"),
                },
                ctx.obj.get("output_format", "table"),
            )
        else:
            error(f"Failed to rate service: {response.get('message', 'Unknown error')}")
            output(response, ctx.obj.get("output_format", "table"))
            raise click.Abort()

    except NetworkError as e:
        # `AITBCHTTPClient` calls `raise_for_status` and wraps everything, including a 4xx,
        # in `NetworkError` -- so without this branch a 404 would be reported as "service not
        # reachable, check it is running", which is a wrong diagnosis of a service that
        # answered. The route started returning 404 for an unknown service in V23-81; before
        # that it answered 200 and wrote a rating nothing would ever read.
        if http_response_status(e) == 404:
            error(f"No such service: {service_id}")
        elif server_answered_status(e) is not None:
            error(f"Market service refused the request (HTTP {server_answered_status(e)}): {http_error_detail(e) or e}")
        else:
            error(f"Market service not reachable: {e}")
            error(f"Ensure market-service is reachable at {_market_base_url(market_url)}")
        raise click.Abort() from e
    except Exception as e:
        error(f"Error rating service: {e}")
        raise click.Abort() from e


@market.command(
    name="ratings",
    epilog="""Examples:

  aitbc market ratings --service-id offer-1

  aitbc market ratings --service-id offer-1 --limit 20""",
)
@click.option("--service-id", "service_id", required=True, help="The Service id.")
@click.option("--limit", default=50, help="Number of ratings to return")
@click.option("--offset", default=0, help="Offset for pagination")
@click.option("--market-url", help="Override the market service URL")
@click.pass_context
def ratings(ctx, service_id: str, limit: int, offset: int, market_url: str):
    """View ratings for a market service offer."""
    try:
        # Call market service API
        client = AITBCHTTPClient(base_url=_market_base_url(market_url), timeout=10)
        response = client.get(f"/v1/market/offer/{service_id}/ratings", params={"limit": limit, "offset": offset})

        service_info = response.get("service_info", {})
        ratings_list = response.get("ratings", [])

        info(f"Service: {service_id}")
        info(f"Average Rating: {service_info.get('avg_rating', 0.0):.1f}/5.0")
        info(f"Total Ratings: {service_info.get('rating_count', 0)}")
        info(f"Showing {len(ratings_list)} ratings")

        if ratings_list:
            output(ratings_list, ctx.obj.get("output_format", "table"))
        else:
            info("No ratings found for this service")

    except NetworkError as e:
        # Same wrapping as `rate` above. This one previously printed "No ratings found for
        # this service" for a service that does not exist, because the route answered 200
        # with zeros; since V23-81 it answers 404 and the two cases can be told apart.
        if http_response_status(e) == 404:
            error(f"No such service: {service_id}")
        elif server_answered_status(e) is not None:
            error(f"Market service refused the request (HTTP {server_answered_status(e)}): {http_error_detail(e) or e}")
        else:
            error(f"Market service not reachable: {e}")
            error(f"Ensure market-service is reachable at {_market_base_url(market_url)}")
        raise click.Abort() from e
    except Exception as e:
        error(f"Error getting ratings: {e}")
        raise click.Abort() from e


@market.command(
    name="sync-ratings",
    epilog="""Examples:

  aitbc market sync-ratings

  aitbc market sync-ratings --output json""",
)
# The default used to name one island's market host, which sent every
# other deployment's ratings to a stranger. There is no sensible default, so
# the URL has to be given -- by flag or by AITBC_MARKET_URL.
@click.option(
    "--remote-url",
    default=lambda: os.getenv("AITBC_MARKET_URL"),
    required=True,
    help="Remote market service URL (default: $AITBC_MARKET_URL)",
)
@click.option("--limit", default=100, help="Number of ratings to sync")
@click.pass_context
def sync_ratings(ctx, remote_url: str, limit: int):
    """Sync ratings to and from a remote market node."""
    try:
        # Get local unsynced ratings
        local_client = AITBCHTTPClient(
            base_url="http://localhost:8102",
            timeout=10,
            api_key=_resolve_market_api_key(get_config()),
        )
        unsynced_response = local_client.get("/v1/market/ratings/unsynced", params={"limit": limit})
        unsynced_ratings = unsynced_response.get("ratings", [])

        if unsynced_ratings:
            info(f"Found {len(unsynced_ratings)} unsynced ratings to push to {remote_url}")

            # Push to remote
            remote_client = AITBCHTTPClient(
                base_url=remote_url,
                timeout=30,
                api_key=_resolve_market_api_key(get_config()),
            )
            sync_response = remote_client.post("/v1/market/ratings/sync", json=unsynced_ratings)

            if sync_response.get("status") == "success":
                # #2522: only mark ratings synced when the remote accounted
                # for every sent row — failed>0 or a count shortfall means
                # some ratings did not land, and marking them synced would
                # lose them. The remote reports counts, not per-id results,
                # so acceptance is all-or-nothing for the batch.
                rating_ids = [r["id"] for r in unsynced_ratings]
                synced_n = int(sync_response.get("synced", 0))
                updated_n = int(sync_response.get("updated", 0))
                skipped_n = int(sync_response.get("skipped", 0))
                failed_n = int(sync_response.get("failed", 0))
                accepted = failed_n == 0 and synced_n + updated_n + skipped_n == len(rating_ids)
                if accepted:
                    # #2521: the route takes a bare JSON list (`list[str]`
                    # body), not an object — wrapping it 422s.
                    mark_response = local_client.post("/v1/market/ratings/mark-synced", json=rating_ids)
                    marked = mark_response.get("marked_synced", 0)
                else:
                    marked = 0

                success(
                    f"Synced {synced_n} new, {updated_n} updated, {skipped_n} already present, "
                    f"{failed_n} failed ratings on remote"
                )
                if accepted:
                    info(f"Marked {marked} local ratings as synced")
                else:
                    warning(
                        f"Remote did not accept all {len(rating_ids)} ratings "
                        f"({synced_n}+{updated_n}+{skipped_n} accounted, {failed_n} failed) — "
                        "leaving them unsynced for the next run"
                    )
            else:
                abort(None, f"Failed to sync ratings to remote: {sync_response}")
        else:
            info("No unsynced ratings found locally")

        # Pull remote ratings (optional - could be made a separate command)
        info("Rating sync complete")

    except NetworkError as e:
        status = server_answered_status(e)
        if status is not None:
            error(f"Market service refused the request (HTTP {status}): {http_error_detail(e) or e}")
        else:
            error(f"Network error during sync: {e}")
        raise click.Abort() from e
    except Exception as e:
        error(f"Error syncing ratings: {e}")
        raise click.Abort() from e
