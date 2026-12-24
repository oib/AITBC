"""Unix-socket server: SO_PEERCRED group check, one request shape, fail closed.

Protocol: one JSON object per connection on a unix datagram-free stream,
reply one JSON object, close. The only operation is sign_payment.
The peer is admitted when its uid is 0 or its primary gid is the
configured group's gid (the unit runs as root; group members get the
socket via the 0660 group ownership anyway -- the peercred check is the
second, code-enforced wall).
"""

from __future__ import annotations

import grp
import json
import logging
import os
import signal
import socket
import stat
import struct
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from aitbc.exceptions import AmbiguousRequestError

from .audit import audit_line
from .config import Config
from .ledger import DailyLedger
from .policy import PaymentRequest, Refused, check_amount, check_recipient, load_allowlist, parse_request
from .signer import Signer, SubmissionRejected

PeerCred = tuple[int, int, int]  # (pid, uid, gid)

log = logging.getLogger(__name__)


def peer_credentials(conn: socket.socket) -> PeerCred:
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)


def _prepare_socket_path(path: str | Path) -> None:
    """Clear the way for bind(): remove a stale socket, refuse anything else.

    A leftover socket file (previous process died without unlinking) is the
    classic EADDRINUSE-on-restart. It is stale when nothing accepts a
    connection on it (connect -> ConnectionRefusedError). A live listener
    means a second instance tried to start -- refuse. Anything that is not
    a socket (regular file, dir, ...) is never removed -- refuse too.
    """
    p = Path(path)
    try:
        st = p.stat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        raise RuntimeError(f"socket path {p} exists and is not a socket; refusing to remove it")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(p))
    except FileNotFoundError:
        return  # vanished between stat and probe
    except ConnectionRefusedError:
        p.unlink(missing_ok=True)
        return
    except OSError as e:
        raise RuntimeError(f"socket path {p} could not be probed: {e.strerror or e.errno}") from e
    finally:
        probe.close()
    raise RuntimeError(f"socket path {p} has a live listener; refusing to start a second instance")


# signal handler signature


def _sigterm_exit(signum, frame):  # noqa: ARG001
    raise SystemExit(0)


def _peer_allowed(
    peer: PeerCred,
    group_gid: int,
    groups_fn: Callable[[int, int], list[int]] | None = None,
) -> bool:
    """uid 0, or the peer's group set contains ``group_gid``.

    SO_PEERCRED reports only the process's primary gid; the runbook
    onboards callers with ``usermod -aG`` — a SUPPLEMENTARY membership
    the primary-only check refused (#3493). Supplementary groups are
    resolved with getgrouplist(uid, gid); an unresolvable group set
    fails closed.
    """
    _pid, uid, gid = peer
    if uid == 0 or gid == group_gid:
        return True
    try:
        gids = (groups_fn or os.getgrouplist)(uid, gid)
    # fail closed: nobody is admitted on an unresolvable group set
    except Exception:  # noqa: BLE001
        return False
    return group_gid in gids


def _audit_conn_event(config: Config, peer: PeerCred, *, result: str, reason: str) -> None:
    """Best-effort audit line for requests refused before handle_request.

    OPSSIGN-AUDIT-1: the peercred gate and unparseable bodies never reach
    handle_request, so without this they leave no audit record at all --
    refused/forbidden attempts are exactly what the trail exists for. The
    fields are constants plus the peer uid: no request data, no secrets.
    An audit failure must never break the refusal reply, so every error is
    swallowed here (handle_request applies the same policy to its own
    writes).
    """
    try:
        audit_line(
            config.audit_path,
            memo="-",
            to="-",
            amount_units=0,
            result=result,
            reason=reason,
            tx_hash="-",
            peer_uid=peer[1],
        )
    # audit must never break the wire reply
    except Exception:  # noqa: BLE001
        log.debug("audit emit failed", exc_info=True)


def _drain_before_close(conn: socket.socket, timeout: float = 1.0) -> None:
    """Consume whatever the peer already sent so close() is a clean FIN.

    Closing a stream socket while its receive queue still holds unread bytes
    makes the kernel RST the connection, and the RST can discard the reply we
    just wrote on the peer's side. Draining first lets the refusal reach the
    client intact. Bounded by `timeout` so an idle peer cannot hold the
    handler thread.
    """
    try:
        conn.shutdown(socket.SHUT_WR)
    except OSError:
        return
    conn.settimeout(timeout)
    try:
        while conn.recv(4096):
            pass
    except OSError:
        pass  # peer timeout or reset — either way there is nothing left to read


def _may_have_sent(exc: BaseException) -> bool:
    """Whether a failed sign_and_send may still have committed the payment.

    Only an AmbiguousRequestError anywhere in the cause chain means the
    request left this host and its answer was lost — the node may have
    accepted the transfer. Everything else (a node 4xx before acceptance,
    credential/signing failure before any send, exhausted pre-send retries)
    is a definite refusal and the cap reservation can be released.
    """
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, AmbiguousRequestError):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


def _sign_and_record(
    signer: Signer,
    ledger: DailyLedger,
    row_id: int,
    *,
    to: str,
    amount_units: int,
) -> str:
    """Sign and send, then record the tx hash on the ledger row.

    Releases the cap reservation only on a definite refusal. A timeout
    or lost response after the request left may still have paid: keeping
    the row spends the cap headroom a phantom commit would have used;
    deleting it lets a retry storm spend twice
    (OPS-SIGNER-CAP-RELEASE-AMBIGUOUS-1).
    """
    try:
        tx_hash = signer.sign_and_send(to=to, amount_units=amount_units)
    except Exception as e:
        if _may_have_sent(e):
            log.warning(
                "sign outcome ambiguous; cap reservation kept for ledger row %s: %s: %s",
                row_id,
                type(e).__name__,
                e,
            )
        else:
            ledger.release(row_id)
        raise
    # The send already committed; a ledger write failure must not turn
    # the answer into "error" — the client would retry a paid transfer.
    # Retry once, then scream: the spends row is the reconcile handle for
    # this tx_hash, and a hashless row blocks same-memo retries as
    # in_flight until an operator fills it in (#2827).
    try:
        ledger.record_tx_hash(row_id, tx_hash)
    # the tx is real either way
    except Exception as e:  # noqa: BLE001
        try:
            ledger.record_tx_hash(row_id, tx_hash)
        # last resort: audit + client still carry the hash
        except Exception as e2:  # noqa: BLE001
            log.critical(
                "send succeeded but ledger record failed twice for row %s: %s / %s",
                row_id,
                type(e).__name__,
                type(e2).__name__,
            )
    return tx_hash


def _admit_or_replay(config: Config, ledger: DailyLedger, req: PaymentRequest) -> tuple[int | None, dict[str, Any] | None]:
    """Admit the payment or answer a dedupe hit.

    Returns ``(row_id, None)`` to proceed to signing, or ``(None, reply)``
    when an identical payment already completed — the recorded tx_hash is
    the idempotent answer, so a client retry never pays twice (#2827).
    Raises Refused for over_cap / send_in_flight (an identical send whose
    outcome is still unknown — the caller must reconcile, not resubmit).
    """
    admit_kind, row_id, prior_hash = ledger.admit_or_find(
        req.amount_units, memo=req.memo, to_addr=req.to, max_per_day=config.max_per_day
    )
    if admit_kind == "over_cap":
        raise Refused("over_day_cap")
    if admit_kind == "replay":
        # Marked as a replay, not a fresh sign (#3492): the reply and the
        # audit line must not look like a new transfer, or a caller who
        # meant a separate payment is told it paid and reconciliation
        # counts one transfer twice.
        return None, {"ok": True, "result": "replay", "tx_hash": prior_hash or "-"}
    if admit_kind == "in_flight":
        raise Refused("send_in_flight")
    return row_id, None


def _dry_run_verdict(config: Config, ledger: DailyLedger, req: PaymentRequest) -> dict[str, Any]:
    """Answer what the real request would do, without admitting or signing.

    #3500: a dry run must surface the dedupe/in-flight verdict too, not
    # just the cap — same order as ``_admit_or_replay``: dedupe first,
    # cap second. Writes nothing: no ledger row, no audit intent line
    # beyond the caller's own result record.
    """
    dup_kind, dup_hash = ledger.lookup_duplicate(memo=req.memo, to_addr=req.to, amount_units=req.amount_units)
    if dup_kind == "in_flight":
        raise Refused("send_in_flight")
    if dup_kind == "replay":
        return {"ok": True, "result": "dry_run_replay", "tx_hash": dup_hash or "-"}
    if ledger.spent_last_24h() + req.amount_units > config.max_per_day:
        raise Refused("over_day_cap")
    return {"ok": True, "result": "dry_run_pass"}


def _replay_sealed_state(signer: Signer, tx_hash: str) -> bool | None:
    """Chain-proven sealed state of a replayed hash (#5108).

    The recorded hash proves pool admission, not payment — a dropped
    transaction leaves the row answering ok/replay with a dead hash for the
    whole retention window. True only when the tx sits in a block, False
    when it is provably unsealed (in the pool or nowhere), None when the
    chain cannot be read — the answer admits the unknown rather than assert
    either way. The probe failing must never break the idempotent answer
    itself.
    """
    try:
        chain_status = signer.tx_chain_status(tx_hash)
    except Exception:  # noqa: BLE001
        return None
    if chain_status == "sealed":
        return True
    if chain_status in ("pending", "absent"):
        return False
    return None


def handle_request(
    payload: dict,
    *,
    config: Config,
    ledger: DailyLedger,
    signer: Signer,
    peer: PeerCred,
    peer_gid: int,
) -> dict[str, Any]:
    """Validate, enforce policy, optionally sign. Always answers; never raises."""
    memo = "-"
    to = "-"
    amount = 0
    result = "error"
    reason = "internal"
    tx_hash = "-"
    try:
        req: PaymentRequest = parse_request(payload)
        memo, to, amount = req.memo, req.to, req.amount_units
        check_amount(req, max_per_tx=config.max_per_tx)
        check_recipient(req, load_allowlist(config.allow_file))
        if req.dry_run:
            verdict = _dry_run_verdict(config, ledger, req)
            tx_hash = str(verdict.get("tx_hash", "-"))
            result = str(verdict["result"])
            reason = "-"
            return verdict
        row_id, replay = _admit_or_replay(config, ledger, req)
        if replay is not None:
            tx_hash = str(replay["tx_hash"])
            replay["sealed"] = _replay_sealed_state(signer, tx_hash)
            result, reason = "replay", "-"
            return replay
        # The intent line must exist before the send — a payment with no
        # audit record is worse than a refused one, so refuse when it
        # cannot be written.
        try:
            audit_line(
                config.audit_path,
                memo=req.memo,
                to=req.to,
                amount_units=req.amount_units,
                result="intent",
                reason="-",
                tx_hash="-",
                peer_uid=peer[1],
            )
        except (OSError, ValueError):
            ledger.release(row_id)
            raise Refused("audit_unwritable") from None
        tx_hash = _sign_and_record(signer, ledger, row_id, to=req.to, amount_units=req.amount_units)
        result = "signed"
        reason = "-"
        return {"ok": True, "result": result, "tx_hash": tx_hash}
    except Refused as e:
        log.warning("sign request refused: %s: %s", type(e).__name__, e.reason)
        result, reason = "refused", e.reason
        return {"ok": False, "result": result, "reason": reason}
    except SubmissionRejected as e:
        # The node answered 4xx before acceptance — a definite refusal the
        # caller can act on, not error/internal (#3495). The cap row was
        # already released by _sign_and_record (not ambiguous).
        log.warning("sign request refused by node: %s", e)
        result, reason = "refused", "node_rejected"
        return {"ok": False, "result": result, "reason": reason}
    # fail closed: the wire answer never leaks internals
    except Exception as e:  # noqa: BLE001
        # refuse with a generic reason, never leak internals --
        # but the journal needs the failure cause (class + message only;
        # our exception types carry controlled, secret-free text).
        log.warning("sign request failed: %s: %s", type(e).__name__, e)
        if _may_have_sent(e):
            # The request left the host and its answer was lost — the
            # transfer may have committed. Answer distinctly so the caller
            # reconciles (the memo dedupes the retry) instead of treating
            # it as a clean failure and resubmitting (#2827). The cap
            # reservation stays, matching _sign_and_record.
            result, reason = "ambiguous", "send_outcome_unknown"
        else:
            result, reason = "error", "internal"
        return {"ok": False, "result": result, "reason": reason}
    finally:
        try:
            audit_line(
                config.audit_path,
                memo=memo,
                to=to,
                amount_units=amount,
                result=result,
                reason=reason,
                tx_hash=tx_hash,
                peer_uid=peer[1],
            )
        except (OSError, ValueError):
            pass


class OpsSignerServer:
    def __init__(
        self,
        config: Config,
        *,
        creds_fn: Callable[[socket.socket], PeerCred] = peer_credentials,
        group_gid_fn: Callable[[str], int] | None = None,
        groups_fn: Callable[[int, int], list[int]] | None = None,
    ) -> None:
        self.config = config
        self._creds_fn = creds_fn
        self._group_gid_fn = group_gid_fn or (lambda name: grp.getgrnam(name).gr_gid)
        self._groups_fn = groups_fn
        self.ledger = DailyLedger(config.ledger_path)
        self.signer = Signer(config)
        self._sock: socket.socket | None = None
        self._stopping = False
        # Bounds concurrent handler threads (#3499): each accepted conn
        # used to spawn an unbounded daemon thread, so stalled peers
        # pinned threads without limit.
        self._handler_slots = threading.BoundedSemaphore(config.max_handlers)

    def _serve_conn_slot(self, conn: socket.socket) -> None:
        try:
            self._serve_conn(conn)
        finally:
            self._handler_slots.release()

    def _serve_conn(self, conn: socket.socket) -> None:
        with conn:
            # Per-connection deadline (#3499): an idle or stalled peer
            # must not hold the handler thread open indefinitely.
            conn.settimeout(self.config.conn_timeout)
            try:
                peer = self._creds_fn(conn)
                gid = self._group_gid_fn(self.config.peer_group)
                if not _peer_allowed(peer, gid, self._groups_fn):
                    _audit_conn_event(self.config, peer, result="refused", reason="peer_not_in_group")
                    conn.sendall(b'{"ok":false,"result":"refused","reason":"peer_not_in_group"}\n')
                    _drain_before_close(conn)
                    return
                chunks: list[bytes] = []
                try:
                    while sum(len(c) for c in chunks) <= self.config.max_request_bytes:
                        data = conn.recv(4096)
                        if not data:
                            break
                        chunks.append(data)
                        if b"\n" in data:
                            break
                except socket.timeout:
                    # Idle past conn_timeout — audited like every other
                    # connection outcome, then the thread exits (#3499).
                    _audit_conn_event(self.config, peer, result="error", reason="read_timeout")
                    return
                try:
                    payload = json.loads(b"".join(chunks).strip() or b"{}")
                except ValueError:
                    # Unparseable bytes (incl. oversized/truncated bodies)
                    # still get an audit record -- the connection attempt is
                    # not invisible (OPSSIGN-AUDIT-1).
                    _audit_conn_event(self.config, peer, result="error", reason="malformed_request")
                    conn.sendall(b'{"ok":false,"result":"error","reason":"malformed_request"}\n')
                    _drain_before_close(conn)
                    return
                reply = handle_request(
                    payload,
                    config=self.config,
                    ledger=self.ledger,
                    signer=self.signer,
                    peer=peer,
                    peer_gid=gid,
                )
                conn.sendall(json.dumps(reply).encode() + b"\n")
            # per-connection fail closed: a bad request must not kill the listener
            except Exception:  # noqa: BLE001
                try:
                    conn.sendall(b'{"ok":false,"result":"error","reason":"internal"}\n')
                except OSError:
                    pass

    def stop(self) -> None:
        """Graceful shutdown for tests/admin: flag + wake the blocked accept."""
        self._stopping = True
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wake:
                wake.connect(self.config.socket_path)
        except OSError:
            pass

    def serve_forever(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock = sock
        bound = False
        try:
            try:
                _prepare_socket_path(self.config.socket_path)
            except RuntimeError as e:
                log.error("not starting: %s", e)
                raise
            sock.bind(self.config.socket_path)
            bound = True
            import os

            os.chmod(self.config.socket_path, self.config.socket_mode)
            try:
                os.chown(self.config.socket_path, 0, self._group_gid_fn(self.config.peer_group))
            except (OSError, KeyError):
                pass  # group may not exist pre-provisioning; root still owns it
            sock.listen(16)
            try:
                signal.signal(signal.SIGTERM, _sigterm_exit)
            except ValueError:
                pass  # not the main thread (tests) -- callers use stop()
            while not self._stopping:
                conn, _ = sock.accept()
                if not self._handler_slots.acquire(blocking=False):
                    # All handler slots busy — refuse fast instead of
                    # pinning another unbounded thread (#3499). The
                    # client sees a normal refused reply and can retry.
                    try:
                        conn.sendall(b'{"ok":false,"result":"refused","reason":"busy"}\n')
                    except OSError:
                        pass
                    _drain_before_close(conn)
                    conn.close()
                    continue
                threading.Thread(target=self._serve_conn_slot, args=(conn,), daemon=True).start()
        finally:
            sock.close()
            if bound:
                try:
                    Path(self.config.socket_path).unlink(missing_ok=True)
                except OSError:
                    pass


def request(sock_path: str, payload: dict, timeout: float = 15.0, max_reply_bytes: int = 65_536) -> dict:
    """Client helper for the runbook's canary/dry-run commands.

    The reply is one small JSON line; ``max_reply_bytes`` bounds the read
    so a wedged or hostile peer cannot stream an unbounded body into the
    caller (#3500).
    """
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(sock_path)
        s.sendall(json.dumps(payload).encode() + b"\n")
        out = b""
        while chunk := s.recv(4096):
            out += chunk
            if len(out) > max_reply_bytes:
                raise ValueError(f"ops-signer reply exceeded {max_reply_bytes} bytes")
        result: dict = json.loads(out)
        return result
