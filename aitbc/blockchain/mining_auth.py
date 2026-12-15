"""Signed-request proof for chain mining bookkeeping routes (#4761).

``CLI-MINING-STATUS-UNTRUSTED-WALLET-HEADER-1``: the ``/rpc/mining/*``
routes authenticated on a bare ``X-Wallet-Address`` header trusted verbatim
under ``TRUST_X_WALLET_ADDRESS=true`` from loopback — on a hardened node
(the flag unset, #3052) every ``aitbc mining`` command 401s, so the Game 2
miner-start/status step could not be played without weakening the node.

The routes now also accept a secp256k1 signature over
``mining_sign_data`` — the same canonical-JSON + keccak envelope the
dispute writes use (``aitbc.blockchain.dispute_auth``): the claimed
address, the route action, the business payload, a fresh ``issued_at``
and a single-use ``nonce``, all bound to the serving node's ``chain_id``
(#3073 domain separation).

Transport differs by method because the GETs have no body:

* ``POST /rpc/mining/start`` and ``POST /rpc/mining/stop`` carry
  ``signature``/``issued_at``/``nonce`` as JSON body fields, exactly like
  the dispute mutations; ``X-Wallet-Address`` stays the claimed-identity
  hint the signature is verified against.
* ``GET /rpc/mining/status`` and ``GET /rpc/mining/miners`` carry the
  proof as ``X-Wallet-Signature`` / ``X-Wallet-Issued-At`` /
  ``X-Wallet-Nonce`` headers; their signed payload is ``{}``.

A request presenting no proof at all still falls through to the legacy
``get_authenticated_address`` path (trusted header / bearer credential),
so dev nodes keep working; a request presenting a partial or bad proof is
rejected rather than downgraded.

This module is the single place both sides build the signed dict, so the
CLI and the node cannot drift on the field set. The server adds the
replay guard (``issued_at`` skew + nonce spend) on top; the nonce itself
is stored node-side, so clients only mint a fresh random value per
request.
"""

from __future__ import annotations

import time
from typing import Any

from aitbc.crypto.crypto import sign_transaction_data

#: Route actions bound into the signature. One per endpoint so a proof
#: minted for ``status`` cannot be replayed against ``start``.
ACTION_MINING_START = "rpc/mining/start"
ACTION_MINING_STOP = "rpc/mining/stop"
ACTION_MINING_STATUS = "rpc/mining/status"
ACTION_MINING_MINERS = "rpc/mining/miners"

#: Request-body fields carrying the proof on the POST routes. Everything
#: else in the body is business payload and is covered by the signature.
SIGNATURE_FIELD = "signature"
ISSUED_AT_FIELD = "issued_at"
NONCE_FIELD = "nonce"
AUTH_FIELDS = frozenset({SIGNATURE_FIELD, ISSUED_AT_FIELD, NONCE_FIELD})

#: Header names carrying the proof on the GET routes (no body to hold it).
#: ``X-Wallet-Address`` is shared with the POSTs as the claimed identity.
SIGNATURE_HEADER = "X-Wallet-Signature"
ISSUED_AT_HEADER = "X-Wallet-Issued-At"
NONCE_HEADER = "X-Wallet-Nonce"


def mining_sign_data(
    *,
    action: str,
    address: str,
    payload: dict[str, Any],
    issued_at: int,
    nonce: str,
    chain_id: str,
) -> dict[str, Any]:
    """Canonical dict a mining request signature covers.

    ``payload`` is the request's business fields exactly as posted (the
    server reconstructs it from the fields the client actually sent, so
    defaults the client omitted are not signed); ``{}`` for the GETs.
    ``action`` binds the proof to one endpoint; ``address`` is the claimed
    ``X-Wallet-Address`` the recovered signer must equal. ``chain_id`` is
    the *serving* node's chain id (#3073): the client learns it from
    ``GET /rpc/info`` and the server resolves its own when verifying.
    """
    return {
        "action": action,
        "address": address,
        "payload": payload,
        "issued_at": issued_at,
        "nonce": nonce,
        "chain_id": chain_id,
    }


def new_mining_proof_fields() -> dict[str, Any]:
    """Fresh ``issued_at``/``nonce`` pair for one signed mining request."""
    import secrets

    return {"issued_at": int(time.time()), "nonce": secrets.token_hex(16)}


def sign_mining_request(
    private_key: str,
    *,
    action: str,
    address: str,
    payload: dict[str, Any],
    issued_at: int,
    nonce: str,
    chain_id: str,
) -> str:
    """Sign ``mining_sign_data`` with a secp256k1 private key (CLI side)."""
    return sign_transaction_data(
        mining_sign_data(action=action, address=address, payload=payload, issued_at=issued_at, nonce=nonce, chain_id=chain_id),
        private_key,
    )
