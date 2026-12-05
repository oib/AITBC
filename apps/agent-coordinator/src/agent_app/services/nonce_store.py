"""One-time nonce store for agent identity attestation and message replay.

Phase A of docs/agent-coordinator/agent-signed-envelopes.md:

* ``GET /v1/agents/nonce`` issues a one-time 300 s nonce that must be covered by
  a registration ``identity_proof`` — this binds the agent_id ↔ identity_address
  claim to a live, fresh request rather than a replayed signature.
* ``POST /api/v1/agent/messages/send`` dedups ``(sender, nonce)`` so a captured
  envelope cannot be replayed inside the timestamp window.
* ``POST /api/v1/agent/auth/nonce`` + ``/login`` (Phase B1) issue/consume a
  one-time login nonce covered by the wallet-signed login claim.
* ``X-Agent-*`` signed-request headers (Phase B1) dedup ``(agent_id, nonce)``
  so a captured signed header set cannot be replayed inside the skew window.

The store prefers the shared Redis client that ``lifespan`` already wires onto
``state`` (the registry's or the message storage's — either is the same
deployment Redis) and falls back to an in-process TTL map. The fallback is
correct on the single-process coordinator and merely best-effort across
restarts, which matches the doc's replay model.
"""

from __future__ import annotations

import time
from typing import Any

from aitbc.aitbc_logging import get_logger
from aitbc.crypto import generate_nonce

from .. import state

logger = get_logger(__name__)

# Expected failure surface for the best-effort handlers below: filesystem/OS
# and transport errors, JSON/data-shape decode, lazy imports, and the
# backends noted per file. Genuine BaseExceptions (incl.
# asyncio.CancelledError) still propagate (#1865).
_OPS_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
    ImportError,
    RuntimeError,
)
_OPS_ERRORS: tuple[type[Exception], ...] = _OPS_ERRORS

_ops_error_types_cache: tuple[type[Exception], ...] | None = None


def _ops_error_types() -> tuple[type[Exception], ...]:
    """``_OPS_ERRORS`` plus ``redis.exceptions.RedisError`` when redis exists.

    The except-clause call is evaluated only when an exception propagates,
    and a real ``RedisError`` can only be raised by a call that already
    imported redis (the store only touches clients the registry/message
    storage already created) — resolving the type here keeps the redis-py
    stack out of this module's import graph (#3884). Import failure
    degrades to the base tuple.
    """
    global _ops_error_types_cache
    if _ops_error_types_cache is None:
        try:
            from redis.exceptions import RedisError
        except ImportError:
            _ops_error_types_cache = _OPS_ERRORS
        else:
            _ops_error_types_cache = _OPS_ERRORS + (RedisError,)
    return _ops_error_types_cache


REGISTRATION_NONCE_TTL_SECONDS = 300

#: Login nonces share the registration TTL — both guard a one-time proof.
LOGIN_NONCE_TTL_SECONDS = REGISTRATION_NONCE_TTL_SECONDS

#: #3430: the in-memory fallback is bounded — expired entries are swept on
#: a time check (not a background task: the store is a lazy singleton used
#: from whichever event loop is running) and the map is hard-capped.
MEMORY_NONCE_SWEEP_INTERVAL_SECONDS = 60.0
MEMORY_NONCE_MAX_ENTRIES = 50_000

#: Atomic GET+DEL for Redis < 6.2 (no GETDEL): one Lua execution means two
#: concurrent consumes cannot both observe the nonce (#3430).
_GETDEL_LUA = "local v = redis.call('GET', KEYS[1]); if v then redis.call('DEL', KEYS[1]) end; return v"

#: #4227: atomic message-nonce dedup bound to the idempotent ``message_id``.
#: First sight records the marker and returns ``new``; a repeat carrying the
#: SAME non-empty client message_id returns ``same`` (the byte-identical
#: signed retry ``/send`` promises is idempotent); anything else returns
#: ``replay``. An empty marker can never produce ``same`` — sends without a
#: client message_id stay strict one-time nonces.
_MESSAGE_DEDUP_LUA = (
    "local v = redis.call('GET', KEYS[1]) "
    "if v == false then redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2]); return 'new' "
    "elseif ARGV[1] ~= '' and v == ARGV[1] then return 'same' "
    "else return 'replay' end"
)

# Nonce keys live under agentnonce:* — NOT under agent:*, which the
# agent-discovery registry scans at startup expecting JSON agent records.
_REGISTRATION_KEY_PREFIX = "agentnonce:reg:"
_MESSAGE_KEY_PREFIX = "agentnonce:msg:"
# Phase B1: wallet-login and signed-request nonces live in their own
# namespaces so a nonce issued for one purpose cannot be consumed by another.
_LOGIN_KEY_PREFIX = "agentnonce:log:"
_REQUEST_KEY_PREFIX = "agentnonce:req:"


def _shared_redis() -> Any | None:
    """Return the Redis client lifespan already opened, if one is up."""
    registry = state.agent_registry
    client = getattr(registry, "redis_client", None)
    if client is not None:
        return client
    return getattr(state.message_storage, "redis", None)


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


class NonceStore:
    """Issue/consume registration nonces and dedup message nonces."""

    def __init__(self) -> None:
        # key -> (value, expiry_epoch); used only when Redis is unavailable.
        self._memory: dict[str, tuple[str, float]] = {}
        self._last_memory_sweep = 0.0

    # -- in-memory fallback ---------------------------------------------------

    def _sweep_memory_if_due(self) -> None:
        """Expire-and-cap ``_memory`` (#3430).

        Called on the write path: sweeps once the interval has elapsed, and
        always when the map exceeds the hard cap (expired entries first,
        then soonest-to-expire — the least valuable nonces).
        """
        now = time.time()
        if (
            now - self._last_memory_sweep < MEMORY_NONCE_SWEEP_INTERVAL_SECONDS
            and len(self._memory) <= MEMORY_NONCE_MAX_ENTRIES
        ):
            return
        self._last_memory_sweep = now
        for k in [k for k, (_, exp) in self._memory.items() if exp <= now]:
            del self._memory[k]
        overflow = len(self._memory) - MEMORY_NONCE_MAX_ENTRIES
        if overflow > 0:
            by_expiry = sorted(self._memory.items(), key=lambda kv: kv[1][1])
            for k, _ in by_expiry[:overflow]:
                del self._memory[k]

    def _memory_get(self, key: str) -> str | None:
        entry = self._memory.get(key)
        if entry is None:
            return None
        value, expires = entry
        if expires <= time.time():
            del self._memory[key]
            return None
        return value

    def _memory_set(self, key: str, value: str, ttl: int) -> None:
        self._sweep_memory_if_due()
        self._memory[key] = (value, time.time() + ttl)

    def _memory_pop_match(self, key: str, expected: str) -> bool:
        if self._memory_get(key) != expected:
            return False
        del self._memory[key]
        return True

    # -- shared primitives ----------------------------------------------------

    async def _issue(self, key: str, ttl: int, nonce: str | None = None) -> str:
        """Store a fresh one-time nonce under ``key`` (Redis preferred)."""
        nonce = nonce or generate_nonce(16)
        redis = _shared_redis()
        if redis is not None:
            try:
                await redis.set(key, nonce, ex=ttl)
                return nonce
            except _ops_error_types() as e:
                logger.warning("Redis nonce issue failed, using memory fallback: %s", e)
        self._memory_set(key, nonce, ttl)
        return nonce

    async def _consume(self, key: str, nonce: str) -> bool:
        """Atomically consume ``nonce`` stored under ``key``; True iff valid and unused."""
        if not nonce:
            return False
        redis = _shared_redis()
        if redis is not None:
            try:
                getdel = getattr(redis, "getdel", None)
                if getdel is not None:
                    stored = await getdel(key)
                else:
                    eval_cmd = getattr(redis, "eval", None)
                    if eval_cmd is not None:
                        # redis < 6.2: Lua GET+DEL stays atomic inside one
                        # execution — the old get-then-delete let two
                        # concurrent consumes both observe the nonce.
                        stored = await eval_cmd(_GETDEL_LUA, 1, key)
                    else:  # last resort: read-then-delete is not atomic
                        stored = await redis.get(key)
                        if stored is not None:
                            await redis.delete(key)
                if _as_str(stored) == nonce:
                    return True
            except _ops_error_types() as e:
                logger.warning("Redis nonce consume failed, trying memory fallback: %s", e)
        # #3430: a nonce issued while Redis was down lives only in memory —
        # with Redis healthy again it must still be consumable, and its
        # absence from Redis must not report failure while the nonce is
        # still valid.
        return self._memory_pop_match(key, nonce)

    async def _dedup(self, key: str, ttl: int) -> bool:
        """Record ``key`` for ``ttl`` seconds; True iff it was not already seen."""
        expiry = max(int(ttl), 1)
        # #3430: a marker written while Redis was down lives only in memory
        # — Redis being healthy again must not let the same (agent, nonce)
        # pair through a second time.
        if self._memory_get(key) is not None:
            return False
        redis = _shared_redis()
        if redis is not None:
            try:
                was_set = await redis.set(key, "1", ex=expiry, nx=True)
                return bool(was_set)
            except _ops_error_types() as e:
                logger.warning("Redis nonce dedup failed, using memory fallback: %s", e)
        if self._memory_get(key) is not None:
            return False
        self._memory_set(key, "1", expiry)
        return True

    # -- registration nonces --------------------------------------------------

    async def issue_registration_nonce(self, agent_id: str) -> str:
        """Return a fresh one-time nonce for ``agent_id`` (300 s TTL).

        #3420: the key embeds the nonce itself, so every issued nonce gets
        its own slot — a later anonymous ``GET /agents/nonce`` can no
        longer overwrite (and thereby invalidate) an earlier one.
        """
        nonce = generate_nonce(16)
        return await self._issue(
            _REGISTRATION_KEY_PREFIX + agent_id + ":" + nonce,
            REGISTRATION_NONCE_TTL_SECONDS,
            nonce=nonce,
        )

    async def consume_registration_nonce(self, agent_id: str, nonce: str) -> bool:
        """Atomically consume ``nonce`` for ``agent_id``; True iff it was valid and unused."""
        return await self._consume(_REGISTRATION_KEY_PREFIX + agent_id + ":" + nonce, nonce)

    # -- login nonces (Phase B1) ----------------------------------------------

    async def issue_login_nonce(self, agent_id: str) -> str:
        """Return a fresh one-time login nonce for ``agent_id`` (300 s TTL).

        #3420: same per-nonce keying as registration — concurrent logins
        and poll floods cannot invalidate each other's nonces.
        """
        nonce = generate_nonce(16)
        return await self._issue(
            _LOGIN_KEY_PREFIX + agent_id + ":" + nonce,
            LOGIN_NONCE_TTL_SECONDS,
            nonce=nonce,
        )

    async def consume_login_nonce(self, agent_id: str, nonce: str) -> bool:
        """Atomically consume a login ``nonce``; True iff it was valid and unused."""
        return await self._consume(_LOGIN_KEY_PREFIX + agent_id + ":" + nonce, nonce)

    async def _redis_dedup_message(self, redis: Any, key: str, marker: str, expiry: int) -> str:
        """Redis-side message dedup: ``"new"`` | ``"same"`` | ``"replay"``."""
        eval_cmd = getattr(redis, "eval", None)
        if eval_cmd is not None:
            result = _as_str(await eval_cmd(_MESSAGE_DEDUP_LUA, 1, key, marker, str(expiry)))
            return result if result in ("new", "same", "replay") else "replay"
        # redis without eval: GET → SET NX → re-GET. A marker that vanishes
        # mid-check stays strict rather than reporting an unrecorded "new".
        stored = _as_str(await redis.get(key))
        if stored is None:
            if await redis.set(key, marker, ex=expiry, nx=True):
                return "new"
            stored = _as_str(await redis.get(key))
            if stored is None:
                return "replay"
        return "same" if marker and stored == marker else "replay"

    async def _dedup_message(self, key: str, ttl: int, message_id: str | None) -> str:
        """Message-nonce dedup bound to the client ``message_id`` (#4227).

        Returns ``"new"`` | ``"same"`` | ``"replay"`` — see
        :meth:`check_message_nonce`. Mirrors :meth:`_dedup`'s memory-first,
        Redis-preferred, memory-fallback structure.
        """
        expiry = max(int(ttl), 1)
        marker = message_id or ""

        def _classify(existing: str | None) -> str:
            if existing is None:
                return "new"
            return "same" if marker and existing == marker else "replay"

        existing = self._memory_get(key)
        if existing is not None:
            return _classify(existing)
        redis = _shared_redis()
        if redis is not None:
            try:
                return await self._redis_dedup_message(redis, key, marker, expiry)
            except _ops_error_types() as e:
                logger.warning("Redis message-nonce dedup failed, using memory fallback: %s", e)
        existing = self._memory_get(key)
        if existing is not None:
            return _classify(existing)
        self._memory_set(key, marker, expiry)
        return "new"

    # -- message nonce dedup --------------------------------------------------

    async def check_message_nonce(self, sender_id: str, nonce: str, ttl: int, message_id: str | None = None) -> str:
        """Record ``(sender_id, nonce)``; ``"new"`` | ``"same"`` | ``"replay"``.

        #4227: ``POST /send`` promises idempotent retries by ``message_id``,
        but the nonce was consumed before the idempotency lookup ran, so a
        byte-identical retry died on ``nonce_replayed``. Binding the marker
        to the client ``message_id`` lets the identical retry report
        ``"same"`` and reach the stored-record lookup; a replay presenting
        a different or absent ``message_id`` still reports ``"replay"``.
        """
        if not nonce:
            return "new"
        return await self._dedup_message(_MESSAGE_KEY_PREFIX + sender_id + ":" + nonce, ttl, message_id)

    # -- signed-request nonce dedup (Phase B1) ---------------------------------

    async def check_request_nonce(self, agent_id: str, nonce: str, ttl: int) -> bool:
        """Record ``(agent_id, nonce)`` for signed-request auth; True iff unseen."""
        if not nonce:
            return False
        return await self._dedup(_REQUEST_KEY_PREFIX + agent_id + ":" + nonce, ttl)


_nonce_store = NonceStore()


def get_nonce_store() -> NonceStore:
    """Process-wide nonce store; binds to the shared Redis client on each use."""
    return _nonce_store
