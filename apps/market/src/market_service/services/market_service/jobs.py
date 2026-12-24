"""
MarketService market-job lifecycle, escrow and settlement mixin.
"""

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError, MultipleResultsFound
from sqlmodel import col, select

from aitbc.aitbc_logging import get_logger
from aitbc.crypto.signature_recovery import canonical_address
from aitbc.market import OfferFSM, OfferStatus
from aitbc.market.job_request_signature import verify_jobs_request_signature
from aitbc.network.url_safety import validate_fleet_outbound_url
from aitbc.utils.chain_id import resolve_chain_id
from aitbc.utils.tx_status import tx_sealed_for_money
from aitbc.utils.units import ait_to_units

from ...config import settings
from ...domain.market import Bid, IpfsRentalToken, MarketJob, MarketJobPayment, MarketOffer, SoftwareService
from ...domain.offer_status import to_offer_status
from ..escrow_lifecycle import BID_ESCROW_RELEASED, escrow_release_billed_units


logger = get_logger(__name__)

# #1996: payload keys the server owns — delivery evidence and the
# buyer-acceptance window start written only by ``_pin_payload`` on a
# provider-signed confirm. A caller seeding them at creation lets
# ``setdefault`` keep a backdated ``provider_confirmed_at`` and pass the
# #1976 release-window gate immediately. ``size`` stays caller-writable:
# it is the declared content size, overwritten by pin-confirm.
_PAYLOAD_SERVER_KEYS = frozenset(
    {
        "provider_confirmed",
        "provider_confirmed_at",
        "pinned",
        "pin_tx_hash",
        "attested_billing",
        "delivery_error",
        "delivery_error_at",
    }
)


class AccessKeyConflict(ValueError):
    """#2607: a second job tried to claim an access_key already in use."""


class ShopTokenOfferUnresolvable(ValueError):
    """#4450: a shop-gate token registration whose offer resolves no
    ``SoftwareService`` row — verify would answer ``provider_address``/
    ``service_type``/``model`` as None and the gate 403s the provider call
    after the buyer's escrow locked. Refused at registration instead."""


class JobProviderBindingError(ValueError):
    """#4458: a token job's provider_address must equal the offer's provider."""


def _provider_delivery_confirmed(job: MarketJob) -> bool:
    """#2609: the provider's signed pin attestation is on record."""
    return bool((job.payload or {}).get("provider_confirmed"))


from .shared import (
    MAX_JOB_TTL_SECONDS,
    MAX_PAYMENT_AMOUNT,
    AmbiguousOfferIdError,
    _ACCESS_TOKEN_ACTIVE_STATES,
    _HEALTH_REFUSED,
    _MAX_JOB_DISPUTES,
    _OPS_ERRORS,
    _check_health_url,
    _count_pin_lines,
    _isoformat,
    _secret_matches,
    _validated_job_ttl,
    active_rental_token_covers,
    escrow_addresses_match,
    hash_access_secret,
    is_hashed_secret,
    max_page_size,
    offer_provider_address,
)

from .core import _CoreMixin


class DisputeAlreadyResolvedError(ValueError):
    """#5182: a re-resolution attempt on an already-resolved dispute —
    distinct from a validation error so the route can answer 409 instead
    of the generic 404 mapping."""


class _JobsMixin(_CoreMixin):
    if TYPE_CHECKING:
        # Provided by _OffersMixin/_JobsSettlementMixin via MarketService MRO; declared for mypy.
        async def get_offer(self, offer_id: str) -> MarketOffer | None: ...
        # Provided by _JobsSettlementMixin via MarketService MRO; declared for mypy.
        async def _cas_payment_status(
            self, payment_id: str, from_statuses: frozenset[str] | str, values: dict[str, Any]
        ) -> bool: ...
        # Provided by _JobsSettlementMixin via MarketService MRO; declared for mypy.
        async def _job_token_escrow_verified(self, job: MarketJob, payment: MarketJobPayment | None) -> bool: ...

    async def complete_bid(
        self,
        bid_id: str,
        tx_hash: str,
        chain_id: str | None = None,
    ) -> dict[str, Any]:
        """Complete a market bid after confirming the on-chain payment."""
        try:
            logger.info("complete_bid called with bid_id=%s, tx_hash=%s", bid_id, tx_hash)
            stmt = select(Bid).where(Bid.id == bid_id)
            result = (await self.session.execute(stmt)).first()
            bid = result[0] if result else None
            if not bid:
                raise ValueError(f"Bid not found: {bid_id}")

            offer = await self.get_offer(bid.offer_id)
            if not offer:
                raise ValueError(f"Offer not found: {bid.offer_id}")
            offer_id = offer.id  # read pre-commit; later commits expire it (#820)

            if bid.status == "completed":
                return {
                    "bid_id": bid_id,
                    "offer_id": offer.id,
                    "tx_hash": tx_hash,
                    "status": "completed",
                    "message": "Bid already completed",
                }

            # Spent-hash check (#817): the tx must not already settle another
            # bid — verification proves payment, not that it was paid for THIS
            # bid, so the hash is recorded on completion and reuse refused.
            await self._ensure_bid_tx_hash_unspent(bid_id, tx_hash)

            resolved_chain_id = chain_id or settings.default_chain_id or resolve_chain_id()
            tx = await self._rpc_client.get_transaction(tx_hash, chain_id=resolved_chain_id)
            self._verify_bid_payment_tx(bid, offer, tx, tx_hash, resolved_chain_id)
            is_escrow_release = bool(tx and tx.get("type") == "ESCROW_RELEASE")

            if not is_escrow_release:
                await self._enforce_direct_payment_window(bid)

            bid.status = "completed"
            bid.tx_hash = tx_hash
            if is_escrow_release:
                bid.escrow_status = BID_ESCROW_RELEASED
            self.session.add(bid)

            transition_offer = self._prepare_offer_for_bid_completion(offer, is_escrow_release)
            await self._commit_bid_completion(offer, bid_id, tx_hash, transition_offer=transition_offer)

            logger.info("Bid %s completed; offer %s delisted", bid_id, offer_id)
            return {
                "bid_id": bid_id,
                "offer_id": offer_id,
                "tx_hash": tx_hash,
                "status": "completed",
                "message": "Bid completed successfully",
            }
        except ValueError:
            raise
        except Exception as e:
            logger.error("Error in complete_bid: %s: %s", type(e).__name__, str(e))
            raise

    async def _enforce_direct_payment_window(self, bid: Any) -> None:
        """Expire/refuse a stale direct-payment completion.

        A sealed ESCROW_RELEASE is exempted by the caller because it proves
        money already moved on the escrow rail; direct buyer→provider payment
        after the unpaid reservation lapsed must not re-open it.
        """
        expires_at = bid.expires_at
        if expires_at is not None and expires_at.tzinfo is not None:
            expires_at = expires_at.replace(tzinfo=None)
        expired = bid.status == "expired" or (
            bid.status == "pending" and expires_at is not None and expires_at < datetime.now(UTC).replace(tzinfo=None)
        )
        if not expired:
            return
        if bid.status == "pending":
            bid.status = "expired"
            self.session.add(bid)
            await self.session.commit()
        raise ValueError(f"Bid {bid.id} has expired")

    def _prepare_offer_for_bid_completion(self, offer: Any, is_escrow_release: bool) -> bool:
        """Move a still-held offer toward completion; false when chain truth is adopted late.

        Late escrow releases can arrive after expiry already returned the
        offer to available/expired. The bid completion is still valid chain
        bookkeeping, but the offer must not be stolen from its new lifecycle
        merely to satisfy the old FSM.
        """
        current = to_offer_status(offer.status)
        if current == OfferStatus.IN_USE:
            return True
        if current != OfferStatus.RESERVED and is_escrow_release:
            return False
        fsm1 = OfferFSM(current)
        fsm1.transition(OfferStatus.IN_USE)
        offer.status = "in_use"
        self.session.add(offer)
        return True

    async def _commit_bid_completion(self, offer: Any, bid_id: str, tx_hash: str, *, transition_offer: bool = True) -> None:
        """Commit a completed bid and, when still applicable, delist its offer.

        #2848: the spent-hash SELECT in complete_bid is select-then-write —
        a concurrent complete can commit the same tx_hash between our check
        and our commit. The ux_bids_tx_hash unique index makes the loser
        fail here; translate the IntegrityError into the same refusal the
        pre-check would have raised.
        """
        try:
            await self.session.commit()

            if transition_offer:
                fsm2 = OfferFSM(OfferStatus.IN_USE)
                fsm2.transition(OfferStatus.DELISTED)
                offer.status = "delisted"
                self.session.add(offer)
                await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            winner = (
                (await self.session.execute(select(Bid).where(Bid.tx_hash == tx_hash, Bid.id != bid_id))).scalars().first()
            )
            if winner is not None:
                raise ValueError(f"Transaction {tx_hash} already settled bid {winner.id}") from None
            raise

    async def _ensure_bid_tx_hash_unspent(self, bid_id: str, tx_hash: str) -> None:
        """Refuse a payment hash already recorded as settling another bid."""
        stmt = select(Bid).where(Bid.tx_hash == tx_hash)
        spent = (await self.session.execute(stmt)).scalars().first()
        if spent is not None and spent.id != bid_id:
            raise ValueError(f"Transaction {tx_hash} already settled bid {spent.id}")

    def _verify_bid_payment_tx(
        self,
        bid: Any,
        offer: Any,
        tx: dict[str, Any] | None,
        tx_hash: str,
        resolved_chain_id: str,
    ) -> None:
        """Raise ValueError unless the tx confirms the bid payment to the provider."""
        if not tx:
            raise ValueError(f"Transaction {tx_hash} not found on chain {resolved_chain_id}")
        if tx.get("status") != "confirmed":
            raise ValueError(f"Transaction {tx_hash} is not confirmed")

        tx_sender = self._canonical_address(str(tx.get("sender", "")))
        tx_recipient = self._canonical_address(str(tx.get("recipient", "")))
        expected_sender = self._canonical_address(bid.buyer)
        expected_recipient = self._canonical_address(offer.provider or "")
        is_escrow_release = tx.get("type") == "ESCROW_RELEASE"
        if is_escrow_release and not tx_sealed_for_money(tx):
            raise ValueError(f"ESCROW_RELEASE transaction {tx_hash} is not sealed for money")

        # #4553: a post-fix booking is escrow-intended from the same commit
        # that creates the bid. A direct buyer→provider transfer must not
        # complete it while the escrow is missing/failed — that bypasses the
        # recovery path and can strand or duplicate locked funds. Legacy rows
        # with no escrow marker keep the old direct-payment rail; new rows can
        # complete on the settlement-signed ESCROW_RELEASE leg instead.
        if not is_escrow_release and bid.escrow_status is not None:
            raise ValueError(f"Bid {bid.id} is escrow-backed; direct payment cannot complete it")
        if not is_escrow_release and expected_sender and tx_sender != expected_sender:
            raise ValueError(f"Transaction sender {tx_sender} does not match buyer {expected_sender}")
        if expected_recipient and tx_recipient != expected_recipient:
            raise ValueError(f"Transaction recipient {tx_recipient} does not match provider {expected_recipient}")

        self._verify_bid_payment_amount(bid, tx)
        self._verify_bid_payment_binding(bid, offer, tx, tx_hash)

    @staticmethod
    def _verify_bid_payment_amount(bid: Any, tx: dict[str, Any]) -> None:
        """Require payment evidence to cover the persisted fixed bid price."""
        # price is stored in AIT; on-chain value/billed evidence is in
        # compute-units (1 AIT = 36_000_000)
        required_value = ait_to_units(bid.price)
        # #1914: fail closed on non-positive bid prices — _create_bid now
        # rejects them, but a legacy/corrupt row must not skip the minimum.
        if required_value <= 0:
            raise ValueError(f"Bid {bid.id} has no positive price to verify against")
        try:
            tx_value = int(tx.get("value", 0) or 0)
        except (TypeError, ValueError):
            raise ValueError(f"Transaction value {tx.get('value')!r} is not integer compute-units") from None
        if tx_value <= 0:
            raise ValueError(f"Transaction value {tx_value} compute-units is not positive")
        if tx.get("type") == "ESCROW_RELEASE":
            billed = escrow_release_billed_units(tx)
            # A fixed-price booking locks exactly its bid price. The release
            # leg's value is net of the chain escrow fee, so the signed gross
            # billing is the only amount comparable with the price. Fixed-price
            # completion requires the whole lock to be billed; partial/metered
            # releases stay pending for the rest of the lifecycle to resolve.
            if billed != required_value:
                raise ValueError(
                    f"ESCROW_RELEASE billed gross {billed} compute-units does not equal required {required_value}"
                )
            return
        if tx_value < required_value:
            raise ValueError(f"Transaction value {tx_value} compute-units is less than required {required_value}")

    @staticmethod
    def _verify_bid_payment_binding(bid: Any, offer: Any, tx: dict[str, Any], tx_hash: str) -> None:
        """Require the payment transaction payload to name this bid or offer."""
        # #1914: sender/recipient/value alone do not bind the tx to THIS bid —
        # any confirmed buyer→provider payment of sufficient size used to
        # complete it. The sealed tx must reference the bid or its offer in
        # the payload. Accepted refs: bid_id/offer_id/order_id (the chain's
        # order_id index convention) plus job_id — the escrow convention
        # keys payload.job_id to the same id the market registers escrows
        # under, so existing escrow-flow payments already carry it.
        payload = tx.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        refs = {str(payload.get(k)) for k in ("bid_id", "offer_id", "order_id", "job_id") if payload.get(k) is not None}
        if bid.id not in refs and offer.id not in refs:
            raise ValueError(f"Transaction {tx_hash} is not bound to bid {bid.id} or offer {offer.id}")

    async def get_service_by_offer_id(self, offer_id: str) -> dict[str, Any] | None:
        """Get a software service by offer_id"""
        from sqlalchemy import select

        try:
            stmt = select(SoftwareService).where(SoftwareService.offer_id == offer_id)  # type: ignore[arg-type]
            result = await self.session.execute(stmt)
            try:
                service = result.scalar_one_or_none()
            except MultipleResultsFound as e:
                # #2610: duplicate offer_id rows (pre-fix data or a bypassed
                # registration) must not 500 every by-offer-id caller —
                # surface a typed ambiguity the routes map to 409.
                raise AmbiguousOfferIdError(f"offer_id {offer_id} matches multiple services") from e
            if not service:
                return None
            return {
                "plugin_id": service.plugin_id,
                "service_type": service.service_type,
                "model": service.model,
                "price": str(service.price),
                "price_unit": service.price_unit,
                "offer_id": service.offer_id,
                "endpoint": service.endpoint,
                "public_endpoint": service.public_endpoint,
                "health_url": service.health_url,
                "provider_address": service.provider_address,
                "node_id": service.node_id,
                "gpu_name": service.gpu_name,
                "gpu_device": service.gpu_device,
                "gpu_uuid": service.gpu_uuid,
                "gpu_offer_id": service.gpu_offer_id,
                "gpu_model": service.gpu_model,
                "gpu_memory_gb": service.gpu_memory_gb,
                "compute_capability": service.compute_capability,
                "description": service.description,
                "status": service.status,
                "registered_at": service.registered_at.isoformat() if service.registered_at else None,
                "updated_at": service.updated_at.isoformat() if service.updated_at else None,
                "avg_rating": service.avg_rating,
                "rating_count": service.rating_count,
                "disk_quota_mb": service.disk_quota_mb,
            }
        except Exception as e:
            logger.error("Error in get_service_by_offer_id: %s: %s", type(e).__name__, str(e))
            raise

    async def _offer_provider_address(self, offer_id: Any) -> str | None:
        """#2365 respin-2: the billing signer is the offer-listed provider.

        ``MarketJob.provider_address`` is caller-writable at creation, so it
        cannot authorize a billing report. The offer's ``SoftwareService``
        row is the authority. A lookup failure or missing row yields None:
        the daemon then skips the report and the job settles full-lock —
        a lookup hiccup must never break paid work at the access gate.
        """
        if not offer_id:
            return None
        try:
            service = await self.get_service_by_offer_id(str(offer_id))
        except _OPS_ERRORS as e:
            logger.warning("Billing provider lookup failed for offer %s: %s", offer_id, e)
            return None
        return (service or {}).get("provider_address") or None

    def _parse_iso_dt(self, value: Any) -> Any:
        """Parse an ISO 8601 datetime string into a naive UTC datetime."""
        from datetime import UTC, datetime

        if value is None:
            return None
        if isinstance(value, datetime):
            if value.tzinfo is not None:
                # Convert aware datetimes to naive UTC for consistent storage.
                return value.astimezone(UTC).replace(tzinfo=None)
            return value
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(UTC).replace(tzinfo=None)
            return parsed
        raise ValueError(f"Invalid datetime value: {value!r}")

    async def register_ipfs_rental_token(self, data: dict[str, Any]) -> dict[str, Any]:
        """Register an access token for a paid IPFS rental."""
        from datetime import UTC, datetime

        from sqlalchemy import select

        try:
            # #2491: the signature fields are not token columns — capture them
            # before the writable allowlist strips them.
            sig = {k: data.get(k) for k in ("signer_address", "chain_id", "issued_at", "signature")}
            access_key, data = self._normalize_ipfs_token_data(data)

            stmt = select(IpfsRentalToken).where(IpfsRentalToken.access_key == access_key)  # type: ignore[arg-type]
            result = await self.session.execute(stmt)
            existing = result.scalar_one_or_none()
            if existing:
                # #2514: an update is authorized against the STORED token's
                # job — the request's ``rental_id`` is a claim, not
                # authority, and a differing one is refused outright.
                await self._authorize_ipfs_token_update(existing, data, sig)
                for k, v in data.items():
                    if k in {"access_key", "rental_id"} or v is None:
                        continue
                    setattr(existing, k, v)
                existing.updated_at = datetime.now(UTC).replace(tzinfo=None)
                await self.session.commit()
                await self.session.refresh(existing)
                logger.info("Updated IPFS rental token: %s", access_key)
                return self._ipfs_token_to_dict(existing)

            # #2348: derive the settlement clock from the market job. The
            # writable allowlist strips ``expires_at`` (service-owned), but
            # a token without it never expires and the rental sweeper can
            # never settle the escrow. ``rental_id`` is the market job id —
            # look it up and inherit its expiry. ``escrow_contract_id``
            # stays unset on purpose: the sweeper falls back to
            # ``rental_id`` (the on-chain escrow key for market jobs), and
            # accepting a caller-supplied escrow id would let a provider
            # steer settlement at a foreign escrow (#815).
            rental_id = data.get("rental_id")
            # #2623: standalone tokens (no job binding) carried no proof and
            # never expired — every new token must bind to a resolvable
            # market job, which requires the provider's wallet signature
            # via the job-bound rules below.
            if not rental_id:
                raise ValueError("rental_id is required — IPFS rental tokens must bind to a market job")
            await self._apply_job_bound_token_rules(str(rental_id), data, sig)
            # #2623: a token must expire. Job-bound tokens inherit the job's
            # settlement clock; a job without one gets a bounded fallback so
            # no token can live forever.
            if data.get("expires_at") is None:
                data["expires_at"] = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7)
            token = IpfsRentalToken(**data)
            if not token.created_at:
                token.created_at = datetime.now(UTC).replace(tzinfo=None)
            if not token.updated_at:
                token.updated_at = datetime.now(UTC).replace(tzinfo=None)
            self.session.add(token)
            await self.session.commit()
            await self.session.refresh(token)
            logger.info("Registered IPFS rental token: %s", access_key)
            return self._ipfs_token_to_dict(token)
        except ValueError:
            raise
        except Exception as e:
            logger.error("Error in register_ipfs_rental_token: %s: %s", type(e).__name__, str(e))
            raise

    async def _authorize_ipfs_token_update(self, existing: IpfsRentalToken, data: dict[str, Any], sig: dict[str, Any]) -> None:
        """#2514: authorize an upsert against the stored token, not the request.

        Before this gate the provider signature was only checked when the
        *request* carried ``rental_id`` — an update that omitted it (or
        named a different job the caller controls) skipped verification
        entirely and rewrote ``access_secret``/``cid``/parties on a
        provider-signed token while the stored ``rental_id`` kept the
        escrow binding. Now:

        - a request ``rental_id`` that differs from the stored one is
          refused (``rental_id`` is immutable on update anyway — the
          upsert loop skips it — so a mismatch is always a confused or
          hostile claim);
        - when the stored ``rental_id`` resolves to a market job, every
          update needs that job provider's signature and the job-bound
          fields (parties, CID, settlement clock) are re-derived from the
          stored job, exactly like registration;
        - #2623: tokens with no resolvable job binding are immutable after
          first write — there is no provider to authorize an update.
        """
        stored = existing.rental_id
        claimed = data.get("rental_id")
        if claimed is not None and str(claimed) != str(stored or ""):
            raise ValueError("rental_id does not match the registered token")
        if not stored:
            # #2623: a token with no job binding is unsigned — it is
            # immutable after first write.
            raise ValueError("token is not bound to a market job and cannot be updated")
        job = await self.session.get(MarketJob, str(stored))
        if job is None:
            raise ValueError("token is not bound to a market job and cannot be updated")
        if job.expires_at is not None:
            data["expires_at"] = job.expires_at
        await self._verify_ipfs_rental_token_signature(job, sig)
        self._bind_ipfs_token_to_job(data, job)

    async def _apply_job_bound_token_rules(self, rental_id: str, data: dict[str, Any], sig: dict[str, Any]) -> None:
        """#2348/#2491/#2623: job-bound token rules — inherit the settlement
        clock, require the provider's wallet signature, bind parties/CID to
        the job. The rental_id must resolve to a real market job."""
        job = await self.session.get(MarketJob, rental_id)
        if job is None:
            raise ValueError(f"rental_id does not resolve to a market job: {rental_id}")
        if job.expires_at is not None:
            data["expires_at"] = job.expires_at
        # #2491: a token bound to a market job's escrow may only be
        # registered by that job's provider — the market API key alone must
        # not let a third party attach a token that flips the expired-job
        # refund into a release.
        await self._verify_ipfs_rental_token_signature(job, sig)
        self._bind_ipfs_token_to_job(data, job)

    async def _verify_ipfs_rental_token_signature(self, job: MarketJob, sig: dict[str, Any]) -> None:
        """#2491: prove the registrant controls the job provider's wallet.

        The provider signs the canonical jobs-request message over the
        rental-token route and a job-authoritative binding (``rental_id``,
        ``cid``, ``buyer_address``, ``provider_address`` — all read from the
        stored job, never from the request). The recovered signer must be
        the job's provider: the offer-listed ``SoftwareService`` provider
        when the job is offer-bound (#2365 — ``provider_address`` is
        caller-writable at creation), else the job's provider address.
        Fails closed on any missing or mismatched piece.
        """
        payload = job.payload or {}
        binding = {
            "rental_id": str(job.id),
            "cid": str(payload.get("cid") or ""),
            "buyer_address": str(job.buyer_address or ""),
            "provider_address": str(job.provider_address or ""),
        }
        error, signer = verify_jobs_request_signature(
            signer_address=sig.get("signer_address"),
            chain_id=sig.get("chain_id"),
            issued_at=sig.get("issued_at"),
            route="/v1/market/ipfs/rental-token",
            signature=sig.get("signature"),
            expected_chain_id=settings.default_chain_id or resolve_chain_id(),
            binding=binding,
        )
        if error or not signer:
            raise ValueError(error or "provider signature required")
        expected = job.provider_address
        if job.offer_id:
            offer_provider = await self._offer_provider_address(job.offer_id)
            if not offer_provider:
                raise ValueError("cannot resolve the offer's provider for this job")
            expected = offer_provider
        if canonical_address(signer) != canonical_address(str(expected or "")):
            raise ValueError("signer is not this job's provider")

    @staticmethod
    def _bind_ipfs_token_to_job(data: dict[str, Any], job: MarketJob) -> None:
        """#2491: a job-bound token inherits the job's parties and CID.

        The on-chain escrow settles to the job's recorded parties, so
        caller-supplied ``buyer_address``/``provider_address``/``cid`` on a
        job-bound registration are claims, not authority — overwrite them
        with the stored job values (canonicalized like the normalizer).
        """
        payload = job.payload or {}
        for field in ("buyer_address", "provider_address"):
            value = getattr(job, field)
            if value:
                data[field] = canonical_address(str(value))
        if payload.get("cid"):
            data["cid"] = str(payload["cid"])

    def _normalize_ipfs_token_data(self, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Validate and normalize caller-supplied token fields; returns
        ``(access_key, writable_data)`` with settlement-owned columns
        stripped."""
        access_key = data.get("access_key")
        if not access_key:
            raise ValueError("access_key is required")

        # Store only the digest — a DB leak must not hand out working credentials.
        if data.get("access_secret") and not is_hashed_secret(data["access_secret"]):
            data["access_secret"] = hash_access_secret(data["access_secret"])

        # v0.25.x: canonicalize secp256k1/EVM addresses at registration so
        # the market DB always stores 0x EIP-55 addresses, regardless
        # of what the CLI or offer data sent.
        for addr_field in ("buyer_address", "provider_address"):
            if addr_field in data and data[addr_field]:
                data[addr_field] = canonical_address(str(data[addr_field]))

        # A token is only registered after the provider successfully pins the CID.
        # Default to pinned=True so that normal rentals pay the provider at expiration.
        data["pinned"] = bool(data.get("pinned", True))

        # Normalize string timestamps into datetime objects for SQLite.
        for field in ("created_at", "updated_at", "expires_at"):
            if field in data:
                data[field] = self._parse_iso_dt(data[field])

        # #2623: the stored URLs are fetched by the rental sweeper/shop gate —
        # refuse loopback/link-local/metadata targets at write time.
        for url_field in ("ipfs_api", "public_endpoint"):
            raw_url = data.get(url_field)
            if raw_url:
                try:
                    validate_fleet_outbound_url(str(raw_url))
                except ValueError as exc:
                    raise ValueError(f"{url_field}: {exc}") from exc

        # Column allowlist: settlement state (status, pinned, expires_at,
        # tx_hash, timestamps) is service-owned — a caller writing it could
        # steer the rental sweeper at a victim escrow (#815).
        _TOKEN_WRITABLE = {
            "access_key",
            "access_secret",
            "rental_id",
            "offer_id",
            "cid",
            "buyer_address",
            "provider_address",
            "ipfs_api",
            "public_endpoint",
            "disk_quota_mb",
            "size",
        }
        return access_key, {k: v for k, v in data.items() if k in _TOKEN_WRITABLE}

    async def get_ipfs_rental_token(self, access_key: str, access_secret: str) -> dict[str, Any] | None:
        """Validate an IPFS rental token and return its details."""
        from datetime import UTC, datetime

        from sqlalchemy import select

        try:
            stmt = select(IpfsRentalToken).where(IpfsRentalToken.access_key == access_key)  # type: ignore[arg-type]
            result = await self.session.execute(stmt)
            token = result.scalar_one_or_none()
            if not token:
                return None
            if not _secret_matches(token.access_secret, access_secret):
                return None
            if token.status != "active":
                return None
            # Compare naive UTC datetimes; SQLite returns naive values.
            if token.expires_at and token.expires_at < datetime.now(UTC).replace(tzinfo=None):
                token.status = "expired"
                await self.session.commit()
                return None
            return self._ipfs_token_to_dict(token)
        except Exception as e:
            logger.error("Error in get_ipfs_rental_token: %s: %s", type(e).__name__, str(e))
            raise

    def _ipfs_token_to_dict(self, token: Any) -> dict[str, Any]:
        """Serialize an IpfsRentalToken."""
        return {
            "access_key": token.access_key,
            "rental_id": token.rental_id,
            "offer_id": token.offer_id,
            "cid": token.cid,
            "buyer_address": token.buyer_address,
            "provider_address": token.provider_address,
            "escrow_contract_id": token.escrow_contract_id,
            "ipfs_api": token.ipfs_api,
            "public_endpoint": token.public_endpoint,
            "disk_quota_mb": token.disk_quota_mb,
            "size": token.size,
            "pinned": token.pinned,
            "status": token.status,
            "tx_hash": token.tx_hash,
            "created_at": token.created_at.isoformat() if token.created_at else None,
            "expires_at": token.expires_at.isoformat() if token.expires_at else None,
        }

    # -------------------------------------------------------------------------
    # MarketJob / MarketJobPayment (v0.25.7 first-class IPFS)
    # -------------------------------------------------------------------------

    @staticmethod
    def _fmt_amount(value: Decimal | None) -> str | None:
        """Fixed 8dp AIT rendering for job/payment amounts (#2442).

        ``payment_amount`` is a Numeric(36,18) denormalization of
        ``payment.amount`` (Numeric(20,8)) — raw ``str()`` echoed 18dp and
        float noise (``0.100000000000000006``) next to the payment row's
        ``0.10000000``. Quantizing to the ledger's 8dp makes one row read
        one precision.
        """
        if value is None:
            return None
        try:
            return str(value.quantize(Decimal("0.00000001")))
        except InvalidOperation:
            # Astronomical values exceed decimal-context precision — show
            # them verbatim rather than fail the whole job listing.
            return str(value)

    def _job_to_dict(self, job: MarketJob) -> dict[str, Any]:
        """Serialize a MarketJob."""
        return {
            "job_id": job.id,
            "client_id": job.client_id,
            "client_ref": job.client_ref,
            "offer_id": job.offer_id,
            "plugin_id": job.plugin_id,
            "service_type": job.service_type,
            "model": job.model,
            "buyer_address": job.buyer_address,
            "provider_address": job.provider_address,
            "state": job.state,
            "payload": job.payload,
            "constraints": job.constraints,
            "ttl_seconds": job.ttl_seconds,
            "requested_at": _isoformat(job.requested_at),
            "expires_at": _isoformat(job.expires_at),
            "completed_at": _isoformat(job.completed_at),
            "error": job.error,
            "result": job.result,
            "receipt": job.receipt,
            "access_key": job.access_key,
            "payment_id": job.payment_id,
            "payment_status": job.payment_status,
            "payment_amount": self._fmt_amount(job.payment_amount),
            "payment_token": job.payment_token,
            "escrow_contract_id": job.escrow_contract_id,
            # ``or None``: legacy rows hold "" where the column is nullable —
            # hash or null, never empty string (#2442).
            "tx_hash": job.tx_hash or None,
            "refund_tx_hash": job.refund_tx_hash or None,
            "disputed_at": _isoformat(job.disputed_at),
            "dispute_reason": job.dispute_reason,
            "dispute_cleared_at": _isoformat(job.dispute_cleared_at),
            "created_at": _isoformat(job.created_at),
            "updated_at": _isoformat(job.updated_at),
        }

    def _payment_to_dict(self, payment: MarketJobPayment) -> dict[str, Any]:
        """Serialize a MarketJobPayment."""
        return {
            "payment_id": payment.id,
            "job_id": payment.job_id,
            "amount": self._fmt_amount(payment.amount),
            "currency": payment.currency,
            "status": payment.status,
            "payment_method": payment.payment_method,
            "escrow_address": payment.escrow_address,
            "refund_address": payment.refund_address,
            "transaction_hash": payment.transaction_hash or None,
            "refund_transaction_hash": payment.refund_transaction_hash or None,
            "created_at": _isoformat(payment.created_at),
            "updated_at": _isoformat(payment.updated_at),
            "escrowed_at": _isoformat(payment.escrowed_at),
            "released_at": _isoformat(payment.released_at),
            "refunded_at": _isoformat(payment.refunded_at),
            "expires_at": _isoformat(payment.expires_at),
            "meta_data": payment.meta_data,
        }

    # Reuse _parse_iso_dt from the IPFS rental token helpers above.

    async def _require_known_offer(self, offer_id: str) -> None:
        """#1564: a job may only reference an offer the market actually lists.

        Resolution mirrors what buyers see in ``list_software_services``: a
        local ``SoftwareService`` row matched on its live ``offer_id`` or
        ``plugin_id``, else an on-chain GPU offer via ``GET /rpc/gpu/info/{id}``.
        Anything else raises — previously ``create_market_job`` persisted any
        caller-supplied ``offer_id`` unchecked.
        """
        from ...domain.market import SoftwareService

        stmt = select(SoftwareService).where((SoftwareService.offer_id == offer_id) | (SoftwareService.plugin_id == offer_id))
        if (await self.session.execute(stmt)).scalars().first() is not None:
            return
        # On-chain fallbacks, same sources the listing merges: a GPU offer by
        # id, then a software offer anchored as a sealed GPU_MARKET tx whose
        # payload carries this offer_id.
        try:
            if await self._rpc_client.get_offer(offer_id):
                return
        except _OPS_ERRORS as e:
            logger.warning("GPU offer lookup for %s failed on chain RPC: %s", offer_id, e)
        try:
            txs = await self._rpc_client.query_transactions(transaction_type="GPU_MARKET", order_id=offer_id, limit=1)
            if txs:
                return
        except _OPS_ERRORS as e:
            logger.warning("GPU_MARKET anchor lookup for %s failed on chain RPC: %s", offer_id, e)
        raise ValueError(f"Unknown offer_id: {offer_id}")

    async def _offer_price_floor(self, job: MarketJob) -> Decimal | None:
        """#2608: the listed minimum a job's payment/escrow must cover.

        Resolves the job's offer to its local ``SoftwareService`` row (the
        same lookup ``_require_known_offer`` accepts) and returns the listed
        price scaled by the billed quantity where the unit is derivable —
        ``per_day`` reads ``payload.days``; every other unit floors at one
        unit price. On-chain-only offers have no local price to check and
        return None. Non-positive or unreadable prices return None.
        """
        offer_id = job.offer_id
        if not offer_id:
            return None
        service = (
            (
                await self.session.execute(
                    select(SoftwareService).where(
                        (SoftwareService.offer_id == offer_id) | (SoftwareService.plugin_id == offer_id)
                    )
                )
            )
            .scalars()
            .first()
        )
        if service is None:
            return None
        try:
            unit_price = Decimal(str(service.price))
        except (InvalidOperation, ValueError):
            return None
        if not unit_price.is_finite() or unit_price <= 0:
            return None
        quantity = Decimal("1")
        if (service.price_unit or "") == "per_day":
            quantity = self._per_day_billed_days(job)
        return unit_price * quantity

    @staticmethod
    def _per_day_billed_days(job: MarketJob) -> Decimal:
        """#4386: the billed day count is the job's actual lifetime, not the
        buyer-written ``payload.days``.

        ``payload.days`` and ``expires_at`` are independent buyer inputs —
        ``days=1`` with ``expires_at=+365d`` used to floor the escrow at one
        day of price while the pin (and the shop token) lived a year. The
        lifetime is ``expires_at - requested_at`` rounded up to whole days.
        When no expiry was ever set there is no derivable lifetime and the
        legacy ``payload.days`` claim is the only quantity left to floor
        against.
        """
        expires_at = job.expires_at
        requested_at = job.requested_at
        if expires_at is not None and requested_at is not None:
            try:
                seconds = (expires_at - requested_at).total_seconds()
            except TypeError:
                seconds = -1.0
            if seconds > 0:
                return max(Decimal("1"), Decimal(math.ceil(seconds / 86400)))
        try:
            return max(Decimal("1"), Decimal(str((job.payload or {}).get("days"))))
        except (InvalidOperation, ValueError):
            return Decimal("1")

    async def create_market_job(self, data: dict[str, Any]) -> dict[str, Any]:
        """Create a MarketJob and MarketJobPayment for a software job."""
        try:
            # Canonicalize addresses at creation so the DB always stores 0x EIP-55.
            for addr_field in ("buyer_address", "provider_address"):
                if data.get(addr_field):
                    data[addr_field] = canonical_address(str(data[addr_field]))

            job_id = data.get("id") or uuid4().hex
            if not job_id:
                raise ValueError("job_id is required")

            replay = await self._market_job_replay(data, job_id)
            if replay is not None:
                return replay

            job = await self._prepare_market_job(data, job_id)
            payment = self._build_market_job_payment(data.get("payment") or {}, job)
            await self._validate_job_claims(job, payment)
            job.payment_id = payment.id
            job.payment_amount = payment.amount
            job.payment_status = payment.status

            self.session.add(job)
            self.session.add(payment)
            await self.session.commit()
            await self.session.refresh(job)
            await self.session.refresh(payment)

            logger.info("Created market job %s", job.id)
            return {
                **self._job_to_dict(job),
                "payment": self._payment_to_dict(payment),
            }
        except IntegrityError as e:
            await self.session.rollback()
            # Match the DBAPI message, not str(e) — str(e) embeds the INSERT
            # column list, so every violation "contains" every column name.
            detail = str(getattr(e, "orig", None) or e).lower()
            # #2607: on databases where the unique index exists, a race that
            # slips past the pre-check still surfaces as a conflict, not a 500.
            if "access_key" in detail:
                raise AccessKeyConflict(f"access_key already in use: {job.access_key}") from e
            # #2859: the client_ref partial unique indexes make the DB the
            # arbiter for concurrent same-ref creates — the loser replays
            # the winner's in-flight job instead of 500ing or duplicating.
            if "clientref" in detail or "client_ref" in detail:
                replay = await self._market_job_replay(data, job_id)
                if replay is not None:
                    return replay
            raise
        except Exception as e:
            await self.session.rollback()
            logger.error("Error in create_market_job: %s: %s", type(e).__name__, e)
            raise

    async def _validate_job_claims(self, job: MarketJob, payment: MarketJobPayment) -> None:
        """#2607/#2608 pre-insert checks on a prepared job.

        ``access_key``: the access lookup resolves by key alone — a second
        job reusing it made GET /v1/market/access/{key} ambiguous (500)
        for the first job's holder. ``payment.amount``: the declared
        payment (and later the locked escrow) must cover the offer's
        listed minimum — a dust amount used to mint a valid shop access
        token against a priced offer.
        """
        job.access_key = (job.payload or {}).get("access_key")
        if job.access_key:
            clash = (
                await self.session.execute(
                    select(col(MarketJob.id))
                    .where(col(MarketJob.access_key) == job.access_key, col(MarketJob.id) != job.id)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if clash is not None:
                raise AccessKeyConflict(f"access_key already in use: {job.access_key}")
        # #4458: a token record bound to an offer must name the offer's
        # provider — job.provider_address is caller-writable and every
        # escrow proof now binds the lock's payee to the offer's
        # SoftwareService provider, so a missing or different column could
        # only ever produce a job whose escrow can never verify (and whose
        # settlement would pay the wrong party).
        if job.access_key and job.offer_id:
            offer_provider, offer_status = await offer_provider_address(self.session, job.offer_id)
            if offer_status in ("ambiguous", "error"):
                # #4465: an ambiguous or failed authority lookup must fail
                # closed — accepting the caller-writable column here is the
                # self-dealt escrow bypass (plugin_id == offer_id collision
                # degrades the resolver and the column names the attacker).
                raise JobProviderBindingError(
                    f"offer provider authority for {job.offer_id} is {offer_status} — cannot bind provider_address"
                )
            if offer_provider and (
                not job.provider_address or not escrow_addresses_match(job.provider_address, offer_provider)
            ):
                raise JobProviderBindingError(
                    f"provider_address must match the offer's provider {offer_provider} for token jobs"
                )
        floor = await self._offer_price_floor(job)
        if floor is not None and payment.amount < floor:
            raise ValueError(f"payment amount {payment.amount} is below the offer's listed minimum {floor}")
        if job.service_type == "ipfs":
            await self._enforce_member_ipfs_quota(job)

    async def _enforce_member_ipfs_quota(self, job: MarketJob, *, size_bytes: int | None = None) -> None:
        """#5189: a member may not store more on the island's nodes than booked.

        The booked quota is the sum of the member's unexpired subscription
        rows in the chain database; usage is every active ipfs job the buyer
        holds across all offers. A buyer with no subscription rows is not a
        member and the check is inert (documented residual); a present-but-
        unreadable store refuses — never guess resource accounting. The
        per-offer ``disk_quota_mb`` caps continue to apply independently.
        ``size_bytes`` is the size being applied — the declared payload size
        at creation (read from the payload when omitted) or the attested size
        at pin-confirm (the gates-side check there discounts the job's
        own previously-counted size).
        """
        from aitbc.utils.chain_id import resolve_chain_id
        from market_service.config import settings
        from market_service.services.island_subscription_quota import (
            SubscriptionStateInconclusive,
            member_ipfs_quota_bytes,
        )

        buyer = job.buyer_address
        if not buyer:
            return
        chain_id = settings.default_chain_id or resolve_chain_id()
        try:
            quota = member_ipfs_quota_bytes(chain_id, canonical_address(buyer))
        except SubscriptionStateInconclusive as e:
            raise ValueError(f"ipfs storage subscription state inconclusive — refusing the write: {e}") from e
        if quota is None:
            return
        usage = await self.get_member_ipfs_usage_bytes(buyer)
        if size_bytes is None:
            payload = job.payload if isinstance(job.payload, dict) else {}
            try:
                size_bytes = max(int(payload.get("size", 0) or 0), 0)
            except (TypeError, ValueError):
                size_bytes = 0
        projected = usage + size_bytes
        if projected > quota:
            raise ValueError(
                f"ipfs storage of {projected} bytes would exceed the member's booked subscription quota of {quota} bytes"
            )

    async def _require_resolvable_shop_token_offer(self, offer_id: Any, payload: dict[str, Any]) -> None:
        """#4450: a shop-gate token record must name a resolvable offer.

        ``token_only`` rows and ``payload.escrow_job_id`` aliases exist only
        to vend ``GET /v1/market/access/{key}`` credentials — but only when
        they carry ``access_key``; the same markers without a credential are
        plain escrow-alias claims (sweeper/verdict rows) that never reach the
        gate. Verify answers ``provider_address`` from
        ``get_service_by_offer_id(job.offer_id)`` (exact ``offer_id`` match
        only) and ``service_type``/``model`` from ``_find_software_service``,
        which prefers that same row. An empty, unknown or on-chain-only
        ``offer_id`` — or a service row missing any of the three answers —
        mints a token the gate 403s at the provider after the buyer's escrow
        locked; refuse it here so the caller learns at registration.
        Ordinary market jobs are unaffected — they settle through the job
        path, not the shop gate.
        """
        if not payload.get("access_key") or not (payload.get("token_only") or payload.get("escrow_job_id")):
            return
        service = await self.get_service_by_offer_id(str(offer_id)) if offer_id else None
        if not service or not all(service.get(k) for k in ("provider_address", "service_type", "model")):
            raise ShopTokenOfferUnresolvable(
                "shop access token requires an offer_id that resolves to a listed "
                "software service — register the provider's offer (offer_id/plugin_id) "
                "or the token cannot be verified at the gated endpoint"
            )

    async def _market_job_replay(self, data: dict[str, Any], job_id: str) -> dict[str, Any] | None:
        """Idempotent-replay lookups for ``create_market_job``; returns the
        replay response dict or None when this is a genuinely new job."""
        # #1553/#1634: a caller-supplied job id is a natural idempotency
        # key for clients that do not use client_ref — a retry replays the
        # existing row instead of dying on the PK. The replay is scoped to
        # the same buyer/client so one tenant cannot probe another's job
        # id; an id held by a different party is a conflict, not a replay.
        if data.get("id"):
            existing = await self.session.get(MarketJob, job_id)
            if existing is not None:
                same_buyer = bool(data.get("buyer_address")) and existing.buyer_address == data.get("buyer_address")
                same_client = bool(data.get("client_id")) and existing.client_id == data.get("client_id")
                if not (same_buyer or same_client):
                    raise ValueError(f"Job id already exists: {job_id}")
                logger.info("Replaying existing market job %s (caller-supplied id)", existing.id)
                return await self._replay_market_job_response(existing)

        # #1553: client_ref is the caller's idempotency handle — a retry
        # of the same creation must replay the in-flight job, not stack a
        # duplicate MarketJob+MarketJobPayment pair. Scoped to the buyer
        # (or client_id when no buyer address is given) so two customers
        # may reuse the same ref string. Only QUEUED/RUNNING jobs replay:
        # a finished job under the same ref is a new job, not a retry.
        client_ref = data.get("client_ref")
        if client_ref:
            replay = await self._find_inflight_job_by_client_ref(str(client_ref), data)
            if replay is not None:
                logger.info("Replaying existing market job %s for client_ref %s", replay.id, client_ref)
                return await self._replay_market_job_response(replay)
        return None

    async def _replay_market_job_response(self, job: MarketJob) -> dict[str, Any]:
        """Serialized replay response for an already-existing job."""
        payment = await self.session.get(MarketJobPayment, job.payment_id) if job.payment_id else None
        return {
            **self._job_to_dict(job),
            "payment": self._payment_to_dict(payment) if payment else None,
            "deduplicated": True,
        }

    async def _prepare_market_job(self, data: dict[str, Any], job_id: str) -> MarketJob:
        """Validate, normalize and allow-list ``data`` into a MarketJob with
        its lifecycle defaults applied (pre-payment fields only)."""
        # #4450: a shop-gate token record must name a resolvable offer —
        # checked BEFORE _require_known_offer so token jobs get the typed
        # refusal for every unresolvable shape (empty offer_id, unknown id,
        # on-chain-only offer with no SoftwareService row). Ordinary jobs
        # skip this entirely.
        raw_payload = data.get("payload")
        await self._require_resolvable_shop_token_offer(
            data.get("offer_id"),
            raw_payload if isinstance(raw_payload, dict) else {},
        )
        # #1564: a job may only reference an offer the market actually
        # lists — the old code persisted any caller-supplied offer_id.
        offer_id = data.get("offer_id")
        if offer_id:
            await self._require_known_offer(str(offer_id))

        # #1673: bound ttl_seconds before it reaches timedelta() below —
        # 1e18 used to OverflowError into a 500.
        if data.get("ttl_seconds") is not None:
            data["ttl_seconds"] = _validated_job_ttl(data["ttl_seconds"])

        # Normalize timestamps
        for field in ("requested_at", "expires_at", "created_at", "updated_at"):
            if field in data:
                data[field] = self._parse_iso_dt(data[field])

        # Store only the digest of the payload access secret.
        payload = data.get("payload")
        if isinstance(payload, dict):
            secret = payload.get("access_secret")
            if secret and not is_hashed_secret(secret):
                payload["access_secret"] = hash_access_secret(secret)
            data["payload"] = {k: v for k, v in payload.items() if k not in _PAYLOAD_SERVER_KEYS}

        # Column allowlist: lifecycle/settlement columns (state, escrow ids,
        # tx hashes, payment denormalization, service timestamps) are
        # service-owned — a caller writing them seeds the job sweeper
        # against a victim escrow (#815).
        _JOB_WRITABLE = {
            "client_id",
            "client_ref",
            "offer_id",
            "plugin_id",
            "service_type",
            "model",
            "buyer_address",
            "provider_address",
            "payload",
            "constraints",
            "ttl_seconds",
            "expires_at",
            "payment",
        }
        job_data = {k: v for k, v in data.items() if k in _JOB_WRITABLE}
        job = MarketJob(**job_data)
        job.id = job_id
        # #1634: the column was write-never — persist the chain escrow
        # binding at creation. The on-chain escrow for a market job is
        # keyed by the market job id itself, so that is the linkage value
        # (release/refund/sweeper all resolve /rpc/escrow/{job.id}).
        job.escrow_contract_id = job.id
        self._apply_job_defaults(job)
        # #2326 MARKET-ESCROW-SQUAT-1: a caller-supplied expires_at reached
        # year 2100 unchecked — an active-state job holds its escrow-key
        # claim until expiry, so an unbounded value squats the key forever.
        # ttl_seconds is already capped; expires_at gets the same ceiling,
        # anchored at the server-set requested_at (not caller-writable).
        if job.expires_at is not None and job.expires_at > job.requested_at + timedelta(seconds=MAX_JOB_TTL_SECONDS):
            raise ValueError(f"expires_at must not exceed {MAX_JOB_TTL_SECONDS} seconds after requested_at")
        self._clamp_expires_to_hire_duration(job)
        return job

    @staticmethod
    def _clamp_expires_to_hire_duration(job: MarketJob) -> None:
        """#4524: bound escrow exposure by the declared hire duration.

        ``payload.days`` and ``expires_at`` are independent buyer inputs and
        the incident shape is their incoherence: ``days=1`` with
        ``expires_at=+365d`` — the buyer means a one-day job, yet the escrow
        stays locked until expiry because refund of a still-open job requires
        ``expires_at`` to have passed (escrow_refund_relay fails closed by
        design, and correctly so for genuinely live hires). A dead job then
        holds buyer money for the better part of a year with no recourse.

        Resolution: contradictory inputs are clamped toward the explicitly
        declared service duration. The expiry ceiling becomes
        ``requested_at + days + max(24h, 2 × days)`` — the window keeps its
        delivery-late purpose (a hired provider can still deliver late, with
        a conservative margin) while exposure scales with the job instead of
        the buyer's keyboard. Buyer input *shorter* than the ceiling passes
        through unmodified — the clamp is a ceiling, never a floor. Since
        #4386 derives the billed lifetime from ``expires_at``, clamping also
        keeps the charged amount coherent with the declared duration.

        When ``payload.days`` is absent or unparseable there is no declared
        duration to scale to and the input passes through unclamped — the
        #2326 absolute ceiling remains the outer bound either way.
        """
        if job.expires_at is None or job.requested_at is None:
            return
        payload = job.payload if isinstance(job.payload, dict) else {}
        try:
            days = Decimal(str(payload.get("days"))) if payload.get("days") is not None else None
        except (InvalidOperation, ValueError):
            days = None
        if days is None or not days.is_finite() or days <= 0:
            return
        margin_seconds = max(Decimal("86400"), days * 2 * Decimal("86400"))
        ceiling = job.requested_at + timedelta(seconds=int(days * Decimal("86400") + margin_seconds))
        if job.expires_at > ceiling:
            logger.info(
                "Market job %s: expires_at clamped from %s to %s (days=%s hire-duration ceiling, #4524)",
                job.id,
                job.expires_at,
                ceiling,
                days,
            )
            job.expires_at = ceiling

    @staticmethod
    def _apply_job_defaults(job: MarketJob) -> None:
        """Fill server-owned timestamp/expiry defaults on a fresh job."""
        if not job.requested_at:
            job.requested_at = datetime.now(UTC).replace(tzinfo=None)
        # Derive expires_at from ttl_seconds when the caller did not set
        # one (#1554): ttl was stored but never enforced, so jobs without
        # an explicit expiry could hold escrowed funds forever.
        if job.expires_at is None and job.ttl_seconds:
            job.expires_at = job.requested_at + timedelta(seconds=int(job.ttl_seconds))
        if not job.created_at:
            job.created_at = datetime.now(UTC).replace(tzinfo=None)
        if not job.updated_at:
            job.updated_at = datetime.now(UTC).replace(tzinfo=None)

    @staticmethod
    def _build_market_job_payment(payment_data: dict[str, Any], job: MarketJob) -> MarketJobPayment:
        """Build the pending MarketJobPayment for ``job``; validates the
        caller-supplied amount (lifecycle fields are never taken from the
        request — a caller-set "escrowed" row is what the sweeper steering
        relied on, #815)."""
        try:
            payment_amount = Decimal(str(payment_data.get("amount", payment_data.get("payment_amount", 0))))
        except Exception as e:
            raise ValueError("payment amount must be a valid number") from e
        if not payment_amount.is_finite() or payment_amount < 0:
            raise ValueError("payment amount must be a finite non-negative number")
        if payment_amount > MAX_PAYMENT_AMOUNT:
            raise ValueError(f"payment amount must not exceed {MAX_PAYMENT_AMOUNT}")
        return MarketJobPayment(
            id=payment_data.get("id") or uuid4().hex,
            job_id=job.id,
            amount=payment_amount,
            currency=payment_data.get("currency", "AITBC"),
            status="pending",
            payment_method=payment_data.get("payment_method", "aitbc_token"),
            escrow_address=payment_data.get("escrow_address"),
            refund_address=payment_data.get("refund_address"),
            meta_data=payment_data.get("meta_data"),
            created_at=datetime.now(UTC).replace(tzinfo=None),
            updated_at=datetime.now(UTC).replace(tzinfo=None),
            expires_at=job.expires_at,
        )

    async def _find_inflight_job_by_client_ref(self, client_ref: str, data: dict[str, Any]) -> MarketJob | None:
        """Return the in-flight job a ``client_ref`` retry refers to (#1553).

        The natural key is ``client_ref`` scoped to the caller's identity —
        ``buyer_address`` when present (canonicalised, since addresses are
        stored EIP-55), else ``client_id``. With neither identity field the
        ref is too weak to dedup on and ``None`` is returned.
        """
        from sqlmodel import col

        buyer = data.get("buyer_address")
        client_id = data.get("client_id")
        if not buyer and not client_id:
            return None
        stmt = (
            select(MarketJob)
            .where(col(MarketJob.client_ref) == client_ref)
            .where(col(MarketJob.state).in_({"QUEUED", "RUNNING"}))
            .order_by(col(MarketJob.created_at).desc())
            .limit(20)
        )
        candidates = (await self.session.execute(stmt)).scalars().all()
        if buyer:
            canonical = canonical_address(str(buyer))
            for job in candidates:
                if job.buyer_address and canonical_address(str(job.buyer_address)) == canonical:
                    return job
            return None
        for job in candidates:
            if job.client_id == client_id:
                return job
        return None

    async def get_market_job(self, job_id: str) -> dict[str, Any] | None:
        """Get a MarketJob by ID, including its payment."""
        try:
            job = await self.session.get(MarketJob, job_id)
            if not job:
                return None

            payment: MarketJobPayment | None = None
            if job.payment_id:
                payment = await self.session.get(MarketJobPayment, job.payment_id)

            return {
                **self._job_to_dict(job),
                "payment": self._payment_to_dict(payment) if payment else None,
            }
        except Exception as e:
            logger.error("Error in get_market_job: %s: %s", type(e).__name__, e)
            raise

    async def list_market_jobs(
        self,
        buyer_address: str | None = None,
        provider_address: str | None = None,
        service_type: str | None = None,
        state: str | None = None,
        offer_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
        owner_address: str | None = None,
    ) -> list[dict[str, Any]]:
        """List market jobs with optional filters.

        ``owner_address`` scopes to jobs where the address is a party (buyer
        or provider); it is the verified-signer path for authenticated
        owner/provider views, not a public filter.
        """
        try:
            from sqlmodel import col, or_

            stmt = select(MarketJob)
            if owner_address:
                owner = canonical_address(owner_address)
                stmt = stmt.where(
                    or_(
                        col(MarketJob.buyer_address) == owner,
                        col(MarketJob.provider_address) == owner,
                    )
                )
            if buyer_address:
                stmt = stmt.where(col(MarketJob.buyer_address) == canonical_address(buyer_address))
            if provider_address:
                stmt = stmt.where(col(MarketJob.provider_address) == canonical_address(provider_address))
            if service_type:
                stmt = stmt.where(col(MarketJob.service_type) == service_type)
            if state:
                stmt = stmt.where(col(MarketJob.state) == state)
            if offer_id:
                stmt = stmt.where(col(MarketJob.offer_id) == offer_id)
            # Floor at 1: SQLite treats LIMIT < 0 as unlimited. OFFSET is
            # floored at 0 for the same reason (negative offsets error).
            stmt = (
                stmt.order_by(col(MarketJob.created_at).desc())
                .offset(max(offset, 0))
                .limit(min(max(limit, 1), max_page_size()))
            )

            result = await self.session.execute(stmt)
            jobs = list(result.scalars().all())

            payment_ids = [job.payment_id for job in jobs if job.payment_id]
            payments: dict[str, MarketJobPayment] = {}
            if payment_ids:
                pres = await self.session.execute(select(MarketJobPayment).where(col(MarketJobPayment.id).in_(payment_ids)))
                payments = {p.id: p for p in pres.scalars().all()}

            return [
                {
                    **self._job_to_dict(job),
                    "payment": self._payment_to_dict(payments[job.payment_id]) if job.payment_id in payments else None,
                }
                for job in jobs
            ]
        except Exception as e:
            logger.error("Error in list_market_jobs: %s: %s", type(e).__name__, e)
            raise

    async def cancel_market_job(self, job_id: str, reason: str = "") -> dict[str, Any]:
        """Cancel a market job and mark its payment for refund."""
        try:
            job = await self.session.get(MarketJob, job_id)
            if not job:
                raise ValueError(f"Job not found: {job_id}")

            if job.state in {"CANCELED", "REFUNDED", "RELEASED", "COMPLETED"}:
                return self._job_to_dict(job)

            # #5176: a dispute freezes the lifecycle too, not just settlement —
            # pre-fix the buyer cancelled mid-dispute and the payment flipped
            # to refund_pending before the operator ever ruled, voiding any
            # provider ruling in advance. The dispute must resolve first.
            if job.disputed_at is not None and job.dispute_cleared_at is None:
                raise ValueError(f"Cannot cancel job {job_id}: a dispute is open — resolve the dispute first")
            # #2609: once the provider attested delivery (signed pin-confirm),
            # a buyer cancel would skip the acceptance window and the dispute
            # path — resolution is dispute or expiry only.
            if _provider_delivery_confirmed(job):
                raise ValueError(f"Cannot cancel job {job_id}: provider confirmed delivery; use dispute or let it expire")

            now = datetime.now(UTC).replace(tzinfo=None)

            # #1790: payment flip is a CAS too — only an escrowed payment
            # moves to refund_pending; rowcount is the truth, not the read.
            payment_flipped = False
            # #5176: a stored provider ruling binds the payment to the
            # release rail — the cancel may proceed (lifecycle), but the
            # money stays escrowed for the provider the operator ruled for.
            ruled_provider = (job.receipt or {}).get("_dispute_resolution") == "provider"
            if job.payment_id and not ruled_provider:
                payment_flipped = await self._cas_payment_status(
                    job.payment_id, "escrowed", {"status": "refund_pending", "updated_at": now}
                )

            # #1790: CAS the lifecycle write — the state predicate in WHERE
            # is the compare-and-swap. A concurrent cancel/settle that
            # committed first makes rowcount 0; roll back (reverting the
            # payment flip) and report the state that actually won.
            claim = await self.session.execute(
                update(MarketJob)
                .where(
                    col(MarketJob.id) == job_id,
                    col(MarketJob.state).notin_({"CANCELED", "REFUNDED", "RELEASED", "COMPLETED"}),
                )
                .values(
                    state="CANCELED",
                    receipt={"reason": reason or "buyer_requested"},
                    error=None,
                    payment_status="refund_pending" if payment_flipped else job.payment_status,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if getattr(claim, "rowcount", 0) != 1:
                await self.session.rollback()
                job = await self.session.get(MarketJob, job_id)
                return self._job_to_dict(job) if job else {}

            await self.session.commit()
            await self.session.refresh(job)

            return self._job_to_dict(job)
        except Exception as e:
            await self.session.rollback()
            logger.error("Error in cancel_market_job: %s: %s", type(e).__name__, e)
            raise

    async def dispute_market_job(self, job_id: str, reason: str = "") -> dict[str, Any]:
        """#1783: open a dispute freeze on a market job's escrow settlement.

        While ``disputed_at`` is set and ``dispute_cleared_at`` is not, the
        sweeper skips both the release and refund passes for this job.
        """
        try:
            job = await self.session.get(MarketJob, job_id)
            if not job:
                raise ValueError(f"Job not found: {job_id}")
            # #1835 F7: a dispute only freezes live escrow — a paymentless or
            # already-settled job has nothing to freeze, so disputing it is
            # pure griefing. Re-arms after resolve are capped so dispute/
            # resolve cycles cannot freeze settlement forever.
            payment = await self.session.get(MarketJobPayment, job.payment_id) if job.payment_id else None
            if payment is None or payment.status not in {"escrowed", "refund_pending"}:
                raise ValueError(f"Job {job_id} has no escrowed payment to dispute")
            now = datetime.now(UTC).replace(tzinfo=None)
            if job.disputed_at is None or job.dispute_cleared_at is not None:
                receipt = dict(job.receipt or {})
                dispute_count = int(receipt.get("_dispute_count", 0) or 0)
                if dispute_count >= _MAX_JOB_DISPUTES:
                    raise ValueError(f"Job {job_id} has reached the dispute limit ({_MAX_JOB_DISPUTES})")
                receipt["_dispute_count"] = dispute_count + 1
                job.disputed_at = now
                job.dispute_reason = (reason or "")[:500] or None
                job.dispute_cleared_at = None
                job.receipt = receipt
                job.updated_at = now
                self.session.add(job)
                await self.session.commit()
                await self.session.refresh(job)
            return self._job_to_dict(job)
        except Exception as e:
            await self.session.rollback()
            logger.error("Error in dispute_market_job: %s: %s", type(e).__name__, e)
            raise

    async def write_off_pending_payment(self, payment_id: str, *, reason: str, operator: str) -> dict[str, Any]:
        """#5150: ledger-first operator resolution for an unresolvable pending row.

        A pending payment whose lock lookup stays inconclusive past the
        escalation bound is money-truth caution with no resolution path —
        the sweep stamps ``operator_resolution_needed`` and stops probing,
        and this command is the way out. Ledger-first: the write-off record
        (operator, reason, time) lands in the payment meta in the SAME
        transaction as the status flip — never a raw db edit, never one
        without the other. The row flips to ``expired``, the same terminal
        state the proven-phantom path uses: no funds provably moved, so
        expiry rewrites no money.

        Refusals: anything but a ``pending`` row is not write-off-able —
        an escrowed payment is real locked money and a terminal row is
        already resolved. A missing reason is refused: the ledger entry
        is the point of the command.
        """
        if not reason or not reason.strip():
            raise ValueError("write-off requires a reason — the ledger entry is the point of the command")
        payment = await self.session.get(MarketJobPayment, payment_id)
        if payment is None:
            raise ValueError(f"Payment not found: {payment_id}")
        if payment.status != "pending":
            raise ValueError(f"write-off applies only to pending payments (never locked money); got status {payment.status!r}")
        now = datetime.now(UTC).replace(tzinfo=None)
        meta = dict(payment.meta_data or {})
        meta["write_off"] = {
            "operator": operator,
            "reason": reason.strip(),
            "written_off_at": datetime.now(UTC).isoformat(),
        }
        meta.pop("operator_resolution_needed", None)
        payment.meta_data = meta
        payment.status = "expired"
        payment.updated_at = now
        self.session.add(payment)
        job = await self.session.get(MarketJob, payment.job_id) if payment.job_id else None
        if job is not None and job.payment_status == "pending":
            job.payment_status = "expired"
            job.updated_at = now
            self.session.add(job)
        await self.session.commit()
        logger.warning(
            "Operator %s wrote off pending payment %s as expired: %s",
            operator,
            payment_id,
            reason.strip(),
        )
        return {"payment_id": payment_id, "status": "expired", "write_off": meta["write_off"]}

    async def resolve_market_job_dispute(self, job_id: str, resolution: str) -> dict[str, Any]:
        """#1783: clear the dispute freeze so the sweeper can settle/refund.

        #2852: ``resolution`` adjudicates the payout — ``provider`` (default)
        leaves the escrowed payment for the release pass as before;
        ``buyer`` flips it to ``refund_pending`` so the refund pass pays the
        buyer even on a COMPLETED job (previously unrefundable for every
        caller, so a cleared dispute could only ever delay the provider
        payout, never reroute it).
        """
        if resolution not in {"provider", "buyer"}:
            raise ValueError(f"Unknown dispute resolution: {resolution!r} (expected 'provider' or 'buyer')")
        try:
            job = await self.session.get(MarketJob, job_id)
            if not job:
                raise ValueError(f"Job not found: {job_id}")
            if job.disputed_at is not None and job.dispute_cleared_at is None:
                now = datetime.now(UTC).replace(tzinfo=None)
                # #5176: a ruling that cannot be carried out must not answer
                # 200 — pre-fix the provider ruling silently meant nothing
                # once the payment had left the escrowed rail. Terminal-
                # opposite states are refused outright; the matching
                # terminal state is the ruling already satisfied.
                payment = await self.session.get(MarketJobPayment, job.payment_id) if job.payment_id else None
                pstatus = payment.status if payment is not None else None
                if resolution == "provider" and pstatus == "refunded":
                    raise ValueError(
                        f"Cannot adjudicate job {job_id} for the provider: the payment is already refunded to the buyer"
                    )
                if resolution == "buyer" and pstatus == "released":
                    raise ValueError(
                        f"Cannot adjudicate job {job_id} for the buyer: the payment is already released to the provider"
                    )
                job.dispute_cleared_at = now
                job.updated_at = now
                if resolution == "buyer":
                    await self._adjudicate_dispute_refund(job, now)
                else:
                    await self._adjudicate_dispute_release(job, payment, now)
                # #5182: the resolution is recorded in either direction — a
                # later correction attempt must be able to say what was
                # ruled, and the buyer path's own marker can no longer be
                # the only witness.
                receipt = dict(job.receipt or {})
                receipt["_dispute_resolution"] = resolution
                job.receipt = receipt
                self.session.add(job)
                await self.session.commit()
                await self.session.refresh(job)
            elif job.disputed_at is not None and job.dispute_cleared_at is not None:
                # #5182: re-resolving a resolved dispute was a silent no-op
                # answering 200 — a correction posted before the money moved
                # changed nothing and the answer did not say so. The ruling
                # is one-shot: refuse honestly and say what was ruled.
                prior = str((job.receipt or {}).get("_dispute_resolution") or "provider")
                raise DisputeAlreadyResolvedError(
                    f"Job {job_id} dispute is already resolved as {prior!r} — a correction here changes nothing"
                )
            return self._job_to_dict(job)
        except Exception as e:
            await self.session.rollback()
            logger.error("Error in resolve_market_job_dispute: %s: %s", type(e).__name__, e)
            raise

    async def _adjudicate_dispute_release(self, job: MarketJob, payment: MarketJobPayment | None, now: datetime) -> None:
        """#5176: operator adjudicated for the provider — store the ruling
        so the expiry/cancel flips and the sweeper's release pass follow it
        (the buyer half already stored ``_dispute_resolution``; the provider
        half stored nothing, which is exactly why the ruling meant nothing).

        A payment already flipped to refund_pending — the dispute was opened
        on an expired/cancelled job, or predates the lifecycle freeze — is
        reversed back onto the escrowed rail: the refund has not executed,
        so the ruling can still be carried out. The CAS is the truth — if
        the refund pass won the race in between, the row is no longer
        refund_pending and the reversal is a no-op; the terminal-state
        refusal above already answered for a completed refund."""
        receipt = dict(job.receipt or {})
        receipt["_dispute_resolution"] = "provider"
        job.receipt = receipt
        if payment is None or payment.status != "refund_pending":
            return
        claim = await self.session.execute(
            update(MarketJobPayment)
            .where(col(MarketJobPayment.id) == payment.id, col(MarketJobPayment.status) == "refund_pending")
            .values(status="escrowed", updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if getattr(claim, "rowcount", 0) == 1:
            payment.status = "escrowed"
            job.payment_status = "escrowed"

    async def _adjudicate_dispute_refund(self, job: MarketJob, now: datetime) -> None:
        """#2852: operator adjudicated for the buyer — CAS the escrowed
        payment to refund_pending so the sweeper's refund pass (not the
        release pass) settles it. Only 'escrowed' flips; an already
        refund_pending payment is the same adjudication."""
        if not job.payment_id:
            return
        claim = await self.session.execute(
            update(MarketJobPayment)
            .where(col(MarketJobPayment.id) == job.payment_id, col(MarketJobPayment.status) == "escrowed")
            .values(status="refund_pending", updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if getattr(claim, "rowcount", 0) == 1:
            job.payment_status = "refund_pending"
            receipt = dict(job.receipt or {})
            receipt["_dispute_resolution"] = "buyer"
            job.receipt = receipt

    async def _lazy_expire_job(self, job: MarketJob) -> None:
        """#2854: expire an overdue QUEUED/RUNNING job via CAS.

        The ORM write this replaces committed ``state=EXPIRED``
        unconditionally, so a settle that landed between the SELECT and the
        commit was regressed (RELEASED -> EXPIRED, payment released ->
        refund_pending). The state predicate makes the loser a no-op; the
        payment flip is likewise conditional on the row still being
        escrowed."""
        # #5176: the dispute freeze covers the lifecycle — expiring under an
        # open dispute flipped the payment to refund_pending and voided any
        # provider ruling before it landed. The job simply stays overdue
        # while the operator decides; expiry resumes once the dispute clears.
        if job.disputed_at is not None and job.dispute_cleared_at is None:
            return
        now = datetime.now(UTC).replace(tzinfo=None)
        claim = await self.session.execute(
            update(MarketJob)
            .where(col(MarketJob.id) == job.id, col(MarketJob.state).in_({"QUEUED", "RUNNING"}))
            # updated_at deliberately untouched — the sweeper's refund
            # min_age gate reads it, and the pre-CAS ORM path never bumped it.
            .values(state="EXPIRED")
            .execution_options(synchronize_session=False)
        )
        if getattr(claim, "rowcount", 0) != 1:
            await self.session.rollback()
            return
        payment_flipped = False
        # Mirror _expire_stale_jobs: an escrowed payment on an expired
        # (unfinished) job must go to the buyer, not sit escrowed where the
        # sweeper's release pass could pay the provider. #2348: except when
        # an active IpfsRentalToken covers the job — the rental sweeper owns
        # that escrow's settlement.
        if job.payment_id:
            payment = await self.session.get(MarketJobPayment, job.payment_id)
            covered = (
                payment is not None and payment.status == "escrowed" and await active_rental_token_covers(self.session, job.id)
            )
            # #5176: a stored provider ruling binds the payment to the
            # release rail — expiry must not reroute it to the buyer.
            ruled_provider = (job.receipt or {}).get("_dispute_resolution") == "provider"
            if payment is not None and payment.status == "escrowed" and not covered and not ruled_provider:
                flip = await self.session.execute(
                    update(MarketJobPayment)
                    .where(
                        col(MarketJobPayment.id) == payment.id,
                        col(MarketJobPayment.status) == "escrowed",
                    )
                    .values(status="refund_pending", updated_at=now)
                    .execution_options(synchronize_session=False)
                )
                payment_flipped = getattr(flip, "rowcount", 0) == 1
        if payment_flipped:
            await self.session.execute(
                update(MarketJob)
                .where(col(MarketJob.id) == job.id)
                .values(payment_status="refund_pending")
                .execution_options(synchronize_session=False)
            )
        await self.session.commit()

    async def get_market_job_access_token(self, access_key: str, access_secret: str) -> dict[str, Any] | None:
        """Validate an access token and return the job details."""
        from sqlmodel import col

        try:
            stmt = select(MarketJob).where(col(MarketJob.access_key) == access_key)
            result = await self.session.execute(stmt)
            # #2607: legacy rows may share an access_key — pick the row whose
            # secret actually matches instead of crashing on multiple rows.
            job = next(
                (
                    candidate
                    for candidate in result.scalars().all()
                    if _secret_matches((candidate.payload or {}).get("access_secret") or "", access_secret)
                ),
                None,
            )
            if not job:
                return None

            if job.state not in _ACCESS_TOKEN_ACTIVE_STATES:
                return None

            if job.expires_at and job.expires_at < datetime.now(UTC).replace(tzinfo=None):
                # Only unfinished jobs expire — mirror _expire_stale_jobs.
                # A COMPLETED job past its TTL keeps its terminal state:
                # flipping it to EXPIRED would flip its escrowed payment to
                # refund_pending and pay the buyer for finished work (and a
                # RELEASED job would regress to EXPIRED). Access is still
                # denied past expiry either way (#v11 item 6).
                if job.state in {"QUEUED", "RUNNING"}:
                    await self._lazy_expire_job(job)
                return None

            # #2322 MARKET-TOKEN-ESCROW-BIND-1: the token buys shop work only
            # while the job's escrow is locked on-chain. payment.status
            # "pending" — every freshly registered job — used to pass, so any
            # market-key holder could mint shop tokens with no escrow at all.
            payment = await self.session.get(MarketJobPayment, job.payment_id) if job.payment_id else None
            if not await self._job_token_escrow_verified(job, payment):
                return None

            # #2365 respin-2: provider_address is caller-writable on the job
            # row (_JOB_WRITABLE), so it cannot name the billing signer —
            # resolve the offer-listed provider instead.
            # #3766: the gated service also needs the locked amount and the
            # offer's unit price so it can refuse decoded work that costs
            # more than the escrow covers — the CLI sizes that lock from a
            # buyer-controlled container header.
            from .billing import _find_software_service

            service = await _find_software_service(self.session, job)
            return {
                "job_id": job.id,
                "cid": job.payload.get("cid"),
                "ipfs_api": job.payload.get("ipfs_api"),
                "public_endpoint": job.payload.get("public_endpoint"),
                "expires_at": _isoformat(job.expires_at),
                "size": job.payload.get("size"),
                "provider_address": await self._offer_provider_address(job.offer_id),
                # The paid model — shop gates bind the request body's model
                # to it (APIGW-OLLAMA-DEPTH2-1, #1613). Resolved from the
                # offer's SoftwareService row — the same row that priced the
                # job — NOT the job row: ``job.model`` is caller-writable, so
                # reading it let a job minted for a cheap offer run any model
                # ollama holds at that offer's price (#4042). A job whose
                # offer resolves no service row gets None; the gate fails
                # closed rather than binding nothing.
                "model": (service.model or None) if service is not None else None,
                # #4384: the offer's service_type, same source rule as
                # ``model`` — the shop gate binds the token to the unit's
                # service allowlist, so a caller-writable job column must
                # never answer this. No priced row -> None -> gate refuses.
                "service_type": service.service_type if service is not None else None,
                "escrow_amount": str(payment.amount) if payment is not None else None,
                "unit_price": str(service.price) if service is not None else None,
                "price_unit": service.price_unit if service is not None else None,
            }
        except Exception as e:
            logger.error("Error in get_market_job_access_token: %s: %s", type(e).__name__, e)
            raise

    async def record_job_billing(
        self,
        job_id: str,
        metrics: dict[str, Decimal],
        *,
        final: bool = False,
    ) -> dict[str, Any]:
        """Store provider-attested billing metrics on a metered job (#2365).

        The route has already authenticated the job's access credential and
        bound ``X-Job-Id``; this method owns the state rules: reports are
        accepted only while the job is QUEUED/RUNNING, metrics merge
        last-writer-wins per key, and ``final=True`` CASes the job to
        COMPLETED so the settlement passes can release the escrow against
        the attested actuals. Metrics are stored as strings — the payload
        is a JSON column and Decimal is not JSON-serializable.
        """
        from .billing import PAYLOAD_BILLING_KEY, billing_report_state_error

        try:
            # Lock the row for the read-modify-write: concurrent reports must
            # merge onto the latest payload, not each other's stale copy.
            # SQLite ignores FOR UPDATE; Postgres serializes the reports.
            stmt = select(MarketJob).where(col(MarketJob.id) == job_id).with_for_update()
            job = (await self.session.execute(stmt)).scalar_one_or_none()
            if not job:
                raise ValueError(f"Job not found: {job_id}")
            state_error = billing_report_state_error(job.state)
            if state_error:
                raise ValueError(state_error)

            now = datetime.now(UTC).replace(tzinfo=None)
            payload = dict(job.payload or {})
            billing = payload.get(PAYLOAD_BILLING_KEY)
            billing = dict(billing) if isinstance(billing, dict) else {}
            existing = billing.get("metrics")
            merged = dict(existing) if isinstance(existing, dict) else {}
            merged.update({name: str(value) for name, value in metrics.items()})
            billing["metrics"] = merged
            billing["reported_at"] = now.isoformat()
            billing["reports"] = int(billing.get("reports") or 0) + 1
            if final:
                billing["final"] = True
            payload[PAYLOAD_BILLING_KEY] = billing

            job_values: dict[str, Any] = {"payload": payload, "updated_at": now}
            if final:
                job_values["state"] = "COMPLETED"
                job_values["completed_at"] = now
            claim = await self.session.execute(
                update(MarketJob)
                .where(col(MarketJob.id) == job_id, col(MarketJob.state).in_(_ACCESS_TOKEN_ACTIVE_STATES))
                .values(**job_values)
                .execution_options(synchronize_session=False)
            )
            if getattr(claim, "rowcount", 0) != 1:
                # A concurrent transition (cancel/expire/dispute-settle) won —
                # report the state that actually stands instead of overwriting.
                await self.session.rollback()
                job = await self.session.get(MarketJob, job_id)
                return {"job_id": job_id, "state": job.state if job else None, "accepted": False}

            await self.session.commit()
            await self.session.refresh(job)
            logger.info("Recorded billing report for market job %s (final=%s, metrics=%s)", job_id, final, sorted(metrics))
            return {
                "job_id": job_id,
                "state": job.state,
                "accepted": True,
                "metrics": merged,
            }
        except Exception as e:
            await self.session.rollback()
            logger.error("Error in record_job_billing: %s: %s", type(e).__name__, e)
            raise

    async def get_member_ipfs_usage_bytes(self, buyer_address: str) -> int:
        """#5189: total bytes of active IPFS storage for a buyer across ALL offers.

        The island subscription books storage per member, not per offer — the
        enforcement aggregate is the same scan as ``get_market_job_usage``
        without the offer constraint.
        """
        from sqlmodel import col

        stmt = (
            select(MarketJob)
            .where(col(MarketJob.buyer_address) == canonical_address(buyer_address))
            .where(col(MarketJob.service_type) == "ipfs")
            .where(col(MarketJob.state).in_({"QUEUED", "RUNNING"}))
            .limit(max_page_size())
        )
        result = await self.session.execute(stmt)
        jobs = list(result.scalars().all())
        total = 0
        for j in jobs:
            payload = j.payload if isinstance(j.payload, dict) else {}
            try:
                size = int(payload.get("size", 0) or 0)
            except (TypeError, ValueError):
                continue
            total += max(size, 0)
        return total

    async def get_market_job_usage(self, buyer_address: str, offer_id: str) -> int:
        """Return the total bytes of active IPFS storage for a buyer/offer pair."""
        from sqlmodel import col

        try:
            stmt = (
                select(MarketJob)
                .where(col(MarketJob.buyer_address) == canonical_address(buyer_address))
                .where(col(MarketJob.offer_id) == offer_id)
                .where(col(MarketJob.service_type) == "ipfs")
                .where(col(MarketJob.state).in_({"QUEUED", "RUNNING"}))
                # Bounded scan: the endpoint returns a scalar but still
                # materialises every matching row (#1543). A buyer/offer pair
                # with more active jobs than the page ceiling under-reports —
                # accepted trade-off vs an unbounded read.
                .limit(max_page_size())
            )
            result = await self.session.execute(stmt)
            jobs = list(result.scalars().all())
            # payload.size is caller-influenced (pin-confirm) and legacy rows
            # predate the non-negative-int validation (#1449): a non-numeric
            # or negative value must not 500 or corrupt the usage total.
            total = 0
            for j in jobs:
                payload = j.payload if isinstance(j.payload, dict) else {}
                try:
                    size = int(payload.get("size", 0) or 0)
                except (TypeError, ValueError):
                    continue
                total += max(size, 0)
            return total
        except Exception as e:
            logger.error("Error in get_market_job_usage: %s: %s", type(e).__name__, e)
            raise

    async def check_software_offer_health(self, plugin_id: str) -> dict[str, Any]:
        """Check the health of a software offer."""
        try:
            from sqlmodel import col

            stmt = select(SoftwareService).where(col(SoftwareService.plugin_id) == plugin_id)
            result = await self.session.execute(stmt)
            service = result.scalar_one_or_none()
            if not service:
                raise ValueError(f"Service not found: {plugin_id}")

            health_url = service.health_url or ""
            if not health_url:
                return {"healthy": False, "reason": "no health_url configured"}

            try:
                await _check_health_url(health_url)
            except ValueError as e:
                # The detail stays in the log: a resolved address in the reply
                # would turn this route into an internal-DNS oracle.
                logger.warning("Refused health_url of %s: %s", plugin_id, e)
                return dict(_HEALTH_REFUSED)

            if service.service_type == "ipfs" and "api/v0/version" in health_url:
                try:
                    import httpx

                    async with httpx.AsyncClient(timeout=10.0) as client:
                        resp = await client.post(health_url)
                        resp.raise_for_status()
                        data = resp.json()

                    peer_id = data.get("ID") or data.get("PeerID") or data.get("id") or ""
                    version = data.get("Version") or data.get("version") or ""

                    pinned_count = None
                    try:
                        pin_url = health_url.replace("/api/v0/version", "/api/v0/pin/ls")
                        async with httpx.AsyncClient(timeout=10.0) as client:
                            pin_resp = await client.post(pin_url, params={"stream": "true"}, timeout=10.0)
                            if pin_resp.status_code == 200:
                                pinned_count = await _count_pin_lines(pin_resp)
                    except _OPS_ERRORS:
                        logger.debug("IPFS pin listing for %s failed", health_url, exc_info=True)

                    return {
                        "healthy": True,
                        "service_type": "ipfs",
                        "version": version,
                        "peer_id": peer_id,
                        "pinned_count": pinned_count,
                        "disk_usage_bytes": None,
                        "quota_mb": service.disk_quota_mb,
                    }
                except _OPS_ERRORS as e:
                    return {"healthy": False, "service_type": "ipfs", "reason": str(e)}

            # Generic HTTP health for other services
            try:
                import httpx

                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(health_url)
                    resp.raise_for_status()
                return {"healthy": True, "service_type": service.service_type, "status_code": resp.status_code}
            except _OPS_ERRORS as e:
                return {"healthy": False, "service_type": service.service_type, "reason": str(e)}
        except _OPS_ERRORS as e:
            logger.error("Error in check_software_offer_health: %s: %s", type(e).__name__, e)
            raise
