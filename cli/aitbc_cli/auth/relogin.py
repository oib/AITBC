"""Silent re-login for expired coordinator JWTs (#4508).

``aitbc auth login`` mints a 24h access token; nothing renewed it, so every
coordinator call — including the escrow-refund money path — degraded into
bare 401s a day after login, and buyer money in failed jobs read as trapped.
The wallet is the root credential and the JWT only a cache of it: when the
login was wallet-derived the CLI can re-perform the nonce+sign flow
non-interactively, because possession of the wallet file already implies
everything the token authorizes. This module is the click-free core of that
renewal; the login command reuses the same protocol helpers.

Security posture, deliberately:

- metadata is stored only for logins whose key came from a **wallet file** —
  ad-hoc ``--private-key``/``--private-key-file`` logins never persist key
  material or a usable reference to it, so they cannot silently renew
- the wallet password itself is never stored; encrypted wallets renew only
  when the password resolves non-interactively (env/file — the same gate
  the login command uses)
- renewal failure falls back to the pre-fix behavior: the expired token is
  used and the server answers 401, no worse than before
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)


def build_sign_message(wallet_address: str, nonce: str) -> str:
    """Canonical message the coordinator expects for /v1/login."""
    return f"Sign this message to log in to AITBC.\nWallet: {wallet_address.lower()}\nNonce: {nonce}"


def login_with_key(coord_url: str, raw_key: str, address: str, *, timeout: float = 10.0) -> str:
    """Perform the nonce+sign login flow; return the fresh session token.

    Raises RuntimeError on any failure — callers treat renewal as
    best-effort and fall back when this cannot complete.
    """
    # Function-local: eth_account must not tax every CLI invocation.
    from eth_account import Account
    from eth_account.messages import encode_defunct

    from ..utils.http_client import AITBCHTTPClient, NetworkError

    try:
        account = Account.from_key(raw_key)
    # Best-effort by design — any key-parse failure is a renewal failure
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"invalid private key for re-login: {exc}") from exc

    base = coord_url.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    client = AITBCHTTPClient(base_url=base, timeout=timeout)
    try:
        nonce_resp = client.post("/v1/auth/nonce", json={"wallet_address": address})
    except NetworkError as exc:
        raise RuntimeError(f"cannot reach coordinator auth endpoint: {exc}") from exc
    nonce = nonce_resp.get("nonce")
    if not nonce:
        raise RuntimeError(f"coordinator did not return a nonce: {nonce_resp}")

    signable = encode_defunct(text=build_sign_message(address, nonce))
    signed = account.sign_message(signable)
    signature = "0x" + signed.signature.hex()

    try:
        login_resp = client.post(
            "/v1/login",
            json={"wallet_address": address, "nonce": nonce, "signature": signature},
        )
    except NetworkError as exc:
        raise RuntimeError(f"login request failed: {exc}") from exc
    token = login_resp.get("session_token")
    if not token:
        raise RuntimeError(f"login failed: {login_resp.get('detail') or login_resp}")
    return str(token)


def attempt_relogin(manager: Any, name: str, environment: str = "default") -> str | None:
    """Best-effort silent renewal of an expired wallet-derived credential.

    Returns the fresh token (already re-stored) or None when renewal is
    impossible — no metadata, key not re-derivable, password unavailable,
    coordinator unreachable. Never raises: a renewal failure must not break
    the command that was about to run with the expired token anyway.
    """
    try:
        meta_raw = manager.get_relogin_metadata(name, environment)
        if not meta_raw:
            return None
        try:
            meta = json.loads(meta_raw)
        except json.JSONDecodeError:
            return None
        wallet_name = meta.get("wallet")
        address = meta.get("address")
        coord_url = meta.get("coordinator_url")
        if not (wallet_name and address and coord_url):
            return None

        from ..utils.wallet_paths import find_wallet_file
        from ..utils.wallet_secret import resolve_wallet_password
        from ..utils.wallet import decrypt_private_key

        wallet_path = find_wallet_file(wallet_name)
        if wallet_path is None:
            logger.debug("relogin: wallet %s no longer exists", wallet_name)
            return None
        wallet_data = json.loads(wallet_path.read_text())
        raw_key = wallet_data.get("private_key")
        if isinstance(raw_key, str):
            raw_key = raw_key.removeprefix("0x").strip()
        else:
            password = resolve_wallet_password(
                wallet_name,
                password=None,
                password_file=None,
                password_stdin=False,
                legacy_env_names=("WALLET_PASSWORD",),
                interactive_ok=False,
                allow_unencrypted=True,
                ctx=None,
            )
            if not password:
                logger.debug("relogin: encrypted wallet %s, no non-interactive password", wallet_name)
                return None
            raw_key = decrypt_private_key(wallet_path, password)

        token = login_with_key(coord_url, raw_key, address)
        if manager.store_credential(name, token, environment=environment, quiet=True):
            logger.info("relogin: renewed expired '%s' credential for environment '%s'", name, environment)
            return token
        return None
    # Best-effort by design — renewal is best-effort by contract
    except Exception as exc:  # noqa: BLE001
        logger.debug("relogin: renewal failed: %s", exc)
        return None


def renew_if_expired(manager: Any, token: str | None, name: str, environment: str = "default") -> str | None:
    """Return a renewed token when ``token`` is an expired renewable JWT.

    Pass-through for everything else — non-JWT credentials, unexpired
    tokens, tokens whose login cannot renew (no metadata, ad-hoc keys,
    unreachable coordinator). ``name`` must be the store slot the token was
    actually read from: renewal re-derives the login from that slot's
    metadata and re-stores into it. Never raises.
    """
    if not token:
        return token
    # Late imports: the auth package and http_client import this module lazily.
    from . import _is_token_expired
    from ..utils.http_client import looks_like_jwt

    if not looks_like_jwt(token) or not _is_token_expired(token):
        return token
    return attempt_relogin(manager, name, environment) or token
