"""Wallet access, signing and submission.

Reuses the exact wire format of `cli/aitbc_cli/commands/wallet/basic.py`'s
`send` (same field set, same keccak-over-sorted-JSON signature the node
verifier expects) and the CLI's decrypt helper
(`aitbc.security.encryption.decrypt_value`). The password arrives via the
systemd credential ops-wallet-pass ($CREDENTIALS_DIRECTORY) or, on LXC
hosts where credential mounts yield nothing, via `systemd-creds decrypt`
on the sealed file: never env, never argv, never a log line.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import threading
from dataclasses import dataclass, field

from aitbc.exceptions import AmbiguousRequestError
from aitbc.utils.env import subprocess_env
from pathlib import Path
from typing import Any

from .config import CREDENTIAL_NAME, Config

_CREDENTIAL_TIMEOUT_S = 10.0

# The node's tx hash is "0x" + sha256 hex (mempool_common.compute_tx_hash).
# Anything else is not a hash this service can trust into the ledger or
# the audit line (#3500).
_TX_HASH_RE = re.compile(r"0x[0-9a-fA-F]{64}")


class CredentialMissing(Exception):
    """The systemd credential file is absent or empty -- refuse to sign."""


class SubmissionRejected(Exception):
    """The node definitively refused the transaction (HTTP 4xx before
    acceptance) — nothing was sent. Distinct from a lost response: the
    caller gets an actionable refusal, not error/internal (#3495)."""


def _check_credential_file(path: Path) -> None:
    """The sealed credential must be an absolute, root-owned 0600 file."""
    if not path.is_absolute():
        raise CredentialMissing("credential path not absolute")
    try:
        st = path.stat()
    except OSError:
        raise CredentialMissing("credential file missing or unreadable") from None
    if st.st_uid != 0:
        raise CredentialMissing("credential file not root-owned")
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise CredentialMissing("credential file mode not 0600")


def _systemd_creds_decrypt(credential_file: Path) -> str:
    """LXC fallback: decrypt the sealed credential file ourselves.

    LoadCredentialEncrypted does nothing on LXC (hub): no
    CREDENTIALS_DIRECTORY and an inaccessible /run/credentials mount, so
    the unit must run ``systemd-creds decrypt`` directly. Fixed argv, no
    shell; the password never enters argv, env, logs or exception text.
    """
    _check_credential_file(credential_file)
    argv = ["systemd-creds", "decrypt", f"--name={CREDENTIAL_NAME}", str(credential_file), "-"]
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=_CREDENTIAL_TIMEOUT_S, check=False, env=subprocess_env())
    except subprocess.TimeoutExpired:
        raise CredentialMissing("systemd-creds decrypt timed out") from None
    except OSError:
        raise CredentialMissing("systemd-creds not available") from None
    if proc.returncode != 0:
        raise CredentialMissing(f"systemd-creds decrypt failed rc={proc.returncode}")
    try:
        password = proc.stdout.decode()
    except UnicodeDecodeError:
        raise CredentialMissing("systemd-creds output undecodable") from None
    if password.endswith("\n"):
        password = password[:-1]
    if not password:
        raise CredentialMissing("systemd-creds decrypt produced empty secret")
    return password


def _credential_password(credential_file: str | Path) -> str:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        path = Path(cred_dir) / CREDENTIAL_NAME
        try:
            password = path.read_text().rstrip("\n")
        except OSError:
            password = None
        if password is not None:
            if not password:
                raise CredentialMissing(f"{path} is empty")
            return password
    return _systemd_creds_decrypt(Path(credential_file))


def _load_wallet(path: str | Path, password: str) -> dict[str, Any]:
    """Same wallet JSON the CLI reads: address + encrypted private_key.

    #3497: the private_key MUST be the encrypted dict — a bare hex string
    # would silently degrade the "password only via systemd credential"
    # design into a plaintext key file (exactly what hub1 ran). Refuse it
    # loudly instead of signing with it.
    """
    from aitbc.security.encryption import decrypt_value  # repo path

    data: dict[str, Any] = json.loads(Path(path).read_text())
    priv = data.get("private_key")
    if not isinstance(priv, dict):
        raise ValueError("wallet private_key is not encrypted — refusing plaintext key material")
    data["private_key"] = decrypt_value(priv, password)
    return data


def _private_key(wallet: dict[str, Any]) -> Any:
    from eth_keys import keys

    hexkey = str(wallet["private_key"])
    if hexkey.startswith("0x"):
        hexkey = hexkey[2:]
    return keys.PrivateKey(bytes.fromhex(hexkey))


def resolve_chain_id(http: Any) -> str:
    """Chain id from the node's /health -- same source the CLI's get_chain_id uses."""
    health = http.get("/health")
    chains = health.get("supported_chains") or []
    if len(chains) != 1:
        raise ValueError(f"cannot resolve chain id from /health: {chains!r}")
    return str(chains[0])


def fetch_nonce(http: Any, address: str) -> int:
    account = http.get(f"/rpc/account/{address}")
    nonce = account.get("nonce")
    if nonce is None:
        raise ValueError("account response carried no nonce")
    return int(nonce)


def probe_pending_nonces(http: Any, sender: str, chain_id: str | None) -> list[int]:
    """This sender's occupied mempool nonce slots (#5222).

    The same probe contract the bridge lane's ``pending_mempool_txs``
    documents: ``nonce_view=true`` so hash-rejected entries stop occupying
    their slot; ``sender=``-scoped so a chain-wide backlog cannot turn the
    probe into a cannot-classify answer — and because nodes predating the
    parameter answer the global listing, the entries are filtered locally
    regardless. Any probe miss — transport, malformed body, the node's
    explicit ``nonce_view_complete: false`` — raises: the caller degrades
    to the remembered counter rather than ever reusing a slot it cannot
    prove free (#3495).
    """
    from urllib.parse import urlencode

    params = {"chain_id": chain_id or "", "limit": 500, "nonce_view": "true", "sender": sender}
    answer = http.get(f"/rpc/mempool?{urlencode(params)}")
    if not isinstance(answer, dict):
        raise ValueError("mempool probe answer is not an object")
    if answer.get("nonce_view_complete") is False:
        raise ValueError("mempool probe cannot classify the sender's nonce view")
    txs = answer.get("transactions")
    if not isinstance(txs, list):
        raise ValueError("mempool probe answer carries no transaction list")
    sender_l = sender.lower()
    occupied: list[int] = []
    for tx in txs:
        if not isinstance(tx, dict):
            continue
        if str(tx.get("from") or tx.get("sender") or "").lower() != sender_l:
            continue
        nonce = tx.get("nonce")
        if isinstance(nonce, int) and not isinstance(nonce, bool):
            occupied.append(nonce)
    return occupied


def build_transfer(*, chain_id: str, sender: str, to: str, amount_units: int, nonce: int, fee_units: int) -> dict[str, Any]:
    """Identical field set to cli basic.py send()."""
    return {
        "type": "TRANSFER",
        "chain_id": chain_id,
        "from": sender,
        "to": to,
        "amount": amount_units,
        "nonce": nonce,
        "fee": fee_units,
        "payload": {"amount": amount_units},
    }


def sign_transaction(tx: dict[str, Any], private_key: Any) -> dict[str, Any]:
    from eth_utils import keccak

    signed_fields = {k: v for k, v in tx.items() if k != "signature"}
    message = json.dumps(signed_fields, sort_keys=True, separators=(",", ":")).encode()
    tx["signature"] = private_key.sign_msg_hash(keccak(message)).to_bytes().hex()
    return tx


def _http_rejection_status(exc: BaseException) -> int | None:
    """HTTP status of a definitive node refusal anywhere in the cause
    chain (the sync client wraps requests.HTTPError in NetworkError),
    else None."""
    seen: BaseException | None = exc
    while seen is not None:
        status = getattr(getattr(seen, "response", None), "status_code", None)
        if isinstance(status, int):
            return status
        seen = seen.__cause__ or seen.__context__
    return None


def _has_ambiguous_cause(exc: BaseException) -> bool:
    """Whether ``exc`` carries an AmbiguousRequestError anywhere in its
    cause chain — the same rule ``server._may_have_sent`` uses: only a
    post-send failure with a lost answer may have taken the nonce slot.
    Everything else is a definite refusal and the slot was never offered.
    """
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, AmbiguousRequestError):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


@dataclass
class Signer:
    config: Config
    http_factory: Any = None  # injectable for tests: () -> http client
    # #3495: sign_and_send is serialized and the nonce tracked locally —
    # every payment used to sign with the CONFIRMED account nonce, so a
    # second payment while the first was pending reused its slot and the
    # node refused it. _next_nonce survives across calls in-process;
    # after a restart it resets to the confirmed nonce, and a still-
    # pending pre-restart tx surfaces as a node_rejected refusal (the
    # 4xx mapping below) instead of error/internal.
    _send_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    _next_nonce: int | None = field(default=None, repr=False, compare=False)

    def _http(self) -> Any:
        if self.http_factory is not None:
            return self.http_factory()
        from aitbc.network.client import AITBCHTTPClient

        return AITBCHTTPClient(base_url=self.config.rpc_url, timeout=30)

    def tx_chain_status(self, tx_hash: str) -> str | None:
        """Read-only chain probe for one recorded hash (#5108).

        Returns ``"sealed"`` when the transaction sits in a block (the only
        shape that means paid), ``"pending"`` when the node still carries it
        live in the pool, ``"absent"`` when the chain provably has it nowhere
        — the dropped-payment shape — and ``None`` when the lookup itself
        fails or answers ambiguously, so the caller can admit the unknown
        instead of guessing either way.
        """
        try:
            http = self._http()
            try:
                tx = http.get(f"/rpc/transaction/{tx_hash}")
            except Exception as e:  # noqa: BLE001
                status = _http_rejection_status(e)
                if status == 404:
                    return "absent"
                return None
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(tx, dict):
            return None
        block_height = tx.get("block_height")
        if tx.get("status") == "confirmed" and isinstance(block_height, int) and not isinstance(block_height, bool):
            return "sealed"
        return "pending"

    def sign_and_send(self, *, to: str, amount_units: int) -> str:
        """Sign a TRANSFER and submit it. Returns the transaction hash only.

        The private key and password exist only inside this call frame.
        """
        with self._send_lock:
            password = _credential_password(self.config.credential_file)
            wallet = _load_wallet(self.config.wallet_path, password)
            key = _private_key(wallet)
            http = self._http()
            sender = wallet["address"]
            chain_id = self.config.chain_id or resolve_chain_id(http)
            # #5222: the mempool probe decides which slots are occupied —
            # the remembered counter alone ratchets past a dropped or lost
            # payment's hole forever, and every later payment signs into a
            # gap the chain cannot seal through until restart. The first
            # free slot at or above the confirmed nonce both lands
            # immediately and seals in order (#5136); a still-waiting
            # payment occupies its slot in the pool view, so it is never
            # reused (#3495). A successful probe makes the counter
            # irrelevant: an accepted tx is visible in the pool by
            # construction, and a lost one leaves a slot that SHOULD be
            # reused. Only a probe miss degrades to the counter —
            # conservative, never a reuse the probe could not rule out.
            sealed_nonce = fetch_nonce(http, sender)
            try:
                occupied = probe_pending_nonces(http, sender, chain_id)
            except Exception as probe_exc:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).warning(
                    "mempool nonce probe failed (%s) — degrading to the remembered counter", probe_exc
                )
                nonce = max(sealed_nonce, self._next_nonce or 0)
            else:
                from aitbc.crypto.nonce_selection import first_free_nonce

                nonce = first_free_nonce(sealed_nonce, occupied)
            tx = build_transfer(
                chain_id=chain_id,
                sender=sender,
                to=to,
                amount_units=amount_units,
                nonce=nonce,
                fee_units=self.config.fee_units,
            )
            sign_transaction(tx, key)
            # The counter advances only once a signed tx is actually about
            # to be offered — a signing/build failure above never took a
            # slot. prev_next_nonce is the rollback point for a definite
            # refusal below (#4435).
            prev_next_nonce = self._next_nonce
            self._next_nonce = nonce + 1
            try:
                result = http.post("/rpc/transaction", json=tx)
            except Exception as e:
                if not _has_ambiguous_cause(e):
                    # Definite refusal (node 4xx, pre-send transport
                    # error): the nonce slot was never offered, so roll
                    # back — otherwise every later payment signs past a
                    # gap the chain cannot seal through until restart.
                    self._next_nonce = prev_next_nonce
                status = _http_rejection_status(e)
                if status is not None and 400 <= status < 500:
                    raise SubmissionRejected(f"node refused transaction (HTTP {status})") from e
                raise
        tx_hash = result.get("transaction_hash")
        if tx_hash is None:
            # The node answered 2xx but gave no hash: the request arrived,
            # its outcome is unknown — treat it like a lost response, never
            # a clean refusal.
            raise AmbiguousRequestError("submission returned no transaction_hash")
        tx_hash = str(tx_hash)
        if not _TX_HASH_RE.fullmatch(tx_hash):
            # #3500: a malformed hash (e.g. carrying a line break) must not
            # reach the ledger row or the audit line — and the transfer may
            # still have committed, so this is ambiguous, not a refusal.
            raise AmbiguousRequestError("submission returned a malformed transaction_hash")
        return tx_hash
