"""IPFS commands for AITBC CLI backed by a local Kubo daemon.

When a Kubo daemon is not reachable on `127.0.0.1:5001`, the CLI falls back to
a minimal filesystem shim so the surface still works on a node without a running
daemon. Cross-node retrieval requires the real daemon and the IPFS network.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from eth_keys.datatypes import PrivateKey

import click
import requests
from eth_keys.datatypes import PrivateKey
from eth_utils import keccak

from aitbc.config.hub import normalize_hub_base
from aitbc.crypto.crypto import sign_transaction_hash
from aitbc.utils.units import DEFAULT_TX_FEE_AIT

from ..config import _resolve_api_key, _resolve_market_api_key, get_config
from ..utils import DECIMAL, error, info, success, warning
from ..utils.error_handling import abort
from ..utils.fee_guard import ALLOW_HIGH_FEE_OPTION, validate_tx_fee
from ..utils.chain_id import get_chain_id
from ..utils.http_client import AITBCHTTPClient, get_logger
from ..utils.wallet import decrypt_private_key
from ..utils.wallet_paths import (
    ambiguous_wallet_note,
    find_wallet_file_report,
    service_dir_wallet_note,
    wallet_not_found_message,
)
from ..utils.wallet_secret import resolve_wallet_password, wallet_password_options
from .transactions import _send_transaction_impl

from aitbc.constants import DATA_DIR

IPFS_DIR = Path(os.environ.get("AITBC_IPFS_DIR") or str(DATA_DIR / "ipfs"))
IPFS_API = os.environ.get("IPFS_API_URL", "http://127.0.0.1:5001")

# Expected failure surface for the best-effort Kubo API helpers below (#1860):
# filesystem errors, JSON/parse and data-shape builtins, and requests transport.
_IPFS_API_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    AttributeError,
    requests.RequestException,
)
TIMEOUT = 120

logger = get_logger(__name__)


def _ensure_ipfs_dir() -> None:
    """Create the IPFS directory on demand; imports must not fail on fresh runners."""
    IPFS_DIR.mkdir(parents=True, exist_ok=True)


def _cid_for(data: bytes) -> str:
    """Deterministic fallback CID for the filesystem shim."""
    digest = hashlib.sha256(data).hexdigest()
    return f"Qm{digest[:44]}"


def _index_path() -> Path:
    return IPFS_DIR / "index.json"


def _load_index() -> list[dict[str, Any]]:
    path = _index_path()
    if not path.exists():
        return []
    try:
        return cast(list, json.loads(path.read_text()))
    except (json.JSONDecodeError, OSError):
        return []


def _save_index(items: list[dict[str, Any]]) -> None:
    _ensure_ipfs_dir()
    _index_path().write_text(json.dumps(items, indent=2))


def _make_cid_path(cid: str) -> Path:
    return IPFS_DIR / cid


def _hub_market_client(timeout: int = 15, api_key: str | None = None) -> AITBCHTTPClient:
    """Return an HTTP client for the hub market service (shared with market commands).

    ``api_key`` is an explicit per-invocation override (the ``market`` group's
    ``--api-key``); when omitted the usual env/config resolution applies.
    """
    config = get_config()
    if api_key is None:
        api_key = _resolve_market_api_key(config)
    if config.market_service_url and not config.market_service_url.startswith("http://127.0.0.1"):
        return AITBCHTTPClient(base_url=config.market_service_url, timeout=timeout, api_key=api_key)
    hub_host = config.hub_discovery_url or "hub.aitbc.invalid"
    return AITBCHTTPClient(base_url=normalize_hub_base(hub_host) or hub_host, timeout=timeout, api_key=api_key)


def _daemon_available(ipfs_api: str = IPFS_API) -> bool:
    try:
        response = requests.post(f"{ipfs_api}/api/v0/id", timeout=2)
        return response.status_code == 200
    except requests.RequestException:
        return False


def resolve_ipfs_api() -> str | None:
    """First reachable Kubo API endpoint, or None when no daemon answers.

    ``IPFS_API_URL`` wins outright; otherwise probe the island daemon port
    (:5002) BEFORE the stock Kubo port (``IPFS_API``, :5001). On an
    island-topology node both daemons answer, and the market commands pin
    against the island daemon — content uploaded to the public Kubo is
    invisible to the island swarm, so every island-dependent flow downstream
    breaks (#4496). Nodes without an island daemon fall through to :5001
    exactly as before.
    """
    island_api = "http://127.0.0.1:5002"
    if os.environ.get("IPFS_API_URL"):
        # Explicit operator override keeps first priority; the island daemon
        # stays the fallback exactly as before (#2263).
        candidates = [IPFS_API] if IPFS_API == island_api else [IPFS_API, island_api]
    else:
        candidates = [island_api, IPFS_API] if IPFS_API != island_api else [IPFS_API]
    for candidate in candidates:
        if _daemon_available(candidate):
            return candidate
    return None


def _api_post(path: str, **kwargs: Any) -> requests.Response:
    ipfs_api = kwargs.pop("ipfs_api", IPFS_API)
    timeout = kwargs.pop("timeout", TIMEOUT)
    return requests.post(f"{ipfs_api}{path}", timeout=timeout, **kwargs)


def _is_cid(value: str) -> bool:
    """Return True if value looks like an IPFS CID (v0 or v1)."""
    value = value.strip()
    if not value:
        return False
    # CIDv0 starts with Qm and is base58 (roughly 46 chars).
    if value.startswith("Qm") and len(value) >= 46:
        return True
    # CIDv1 starts with bafy, bafk, bafz, etc.
    if value.startswith("baf") and len(value) >= 59:
        return True
    return False


def _ipfs_add_file(ipfs_api: str, file_path: Path) -> str | None:
    """Add a file to an IPFS API and return the CID."""
    try:
        with open(file_path, "rb") as f:
            response = requests.post(
                f"{ipfs_api.rstrip('/')}/api/v0/add",
                files={"file": (file_path.name, f)},
                timeout=TIMEOUT,
            )
        response.raise_for_status()
        result = response.json()
        return cast(str | None, result.get("Hash") or result.get("cid"))
    except _IPFS_API_ERRORS as e:
        warning(f"IPFS add failed: {e}")
        return None


def _ipfs_pin_cid(ipfs_api: str, cid: str, timeout: float = TIMEOUT) -> bool:
    """Pin a CID on an IPFS API.

    ``timeout`` is the only deadline on kubo's internal bitswap fetch when
    the block is absent from the swarm — pin/add itself has no fetch bound,
    so callers pinning content that should already be local pass a shorter
    one (#4496)."""
    try:
        response = requests.post(
            f"{ipfs_api.rstrip('/')}/api/v0/pin/add",
            params={"arg": cid},
            timeout=timeout,
        )
        response.raise_for_status()
        return True
    except _IPFS_API_ERRORS as e:
        warning(f"IPFS pin failed: {e}")
        return False


def _kubo_error_message(resp: requests.Response | None) -> str:
    """Best-effort lowercase Kubo ``{"Message": ...}`` extraction."""
    if resp is None:
        return ""
    try:
        data = resp.json()
        msg = str(data.get("Message") or "") if isinstance(data, dict) else ""
    except (ValueError, AttributeError):
        msg = getattr(resp, "text", "") or ""
    return msg.lower()


def _kubo_invalid_path(resp: requests.Response | None) -> bool:
    """Kubo refused the argument itself — 'invalid path'/'invalid cid'.

    pin/rm resolves ``arg`` as an IPFS path; an unparsable string answers
    500 ``invalid path ...`` (e.g. ``path does not have enough
    components``). A syntactically valid CID always resolves far enough
    to reach the pin-state checks, so this shape can only mean the
    argument is malformed (#4780).
    """
    msg = _kubo_error_message(resp)
    return "invalid path" in msg or "invalid cid" in msg


class _KuboInvalidCIDError(Exception):
    """Kubo rejected the CID argument itself — raised only by
    ``_ipfs_unpin_cid``; ``ipfs unpin`` renders it as a clean error.
    Never raised for a parseable CID, so market cleanup callers (which
    only ever pass self-generated CIDs) cannot hit it."""


def _ipfs_is_pinned(ipfs_api: str, cid: str) -> bool:
    """Return True if the CID already carries a pin on the daemon.

    Used before pin/add so an abort cleanup never removes a pin this run did
    not create (IPFS-PIN-LEAK-1, #1687).
    """
    try:
        response = requests.post(
            f"{ipfs_api.rstrip('/')}/api/v0/pin/ls",
            params={"arg": cid},
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        keys = (response.json() or {}).get("Keys") or {}
        return cid in keys or any(k.endswith(cid) or cid in k for k in keys)
    except requests.HTTPError as e:
        # Kubo >=0.43 answers pin/ls?arg=<unpinned cid> with HTTP 500
        # {"Message": "path '<cid>' is not pinned"} — a positive
        # not-pinned answer, not an unknown state (#4768). Other error
        # bodies — including 'invalid path' — stay conservative (#4780).
        if "is not pinned" in _kubo_error_message(e.response):
            return False
        return True
    except (requests.RequestException, RecursionError, OverflowError, ValueError, TypeError, AttributeError):
        # Unknown pin state: treat as pinned so cleanup stays conservative.
        return True


def _ipfs_unpin_cid(ipfs_api: str, cid: str) -> bool | None:
    """Unpin a CID on an IPFS API.

    Returns ``True`` when the daemon removed the pin, ``None`` when the
    daemon confirms the CID is not pinned — Kubo answers ``pin/rm`` on an
    unpinned CID with a raw HTTP 500, which is a user-state answer, not a
    daemon failure (#4762) — and ``False`` on transport/daemon errors.
    """
    try:
        response = requests.post(
            f"{ipfs_api.rstrip('/')}/api/v0/pin/rm",
            params={"arg": cid},
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        return True
    except requests.HTTPError as e:
        # Kubo refusing the arg itself ('invalid path ...') means the CID
        # is malformed — a clean invalid-CID answer, checked before the
        # pin/ls confirm so a parseable CID can never take this branch
        # (#4780). The conservative pin-state path below is untouched.
        if _kubo_invalid_path(e.response):
            raise _KuboInvalidCIDError(cid) from e
        # Confirm via pin/ls before downgrading the failure: only a CID the
        # daemon positively reports absent earns the clean not-pinned path;
        # a still-pinned CID means rm genuinely failed.
        if e.response is not None and not _ipfs_is_pinned(ipfs_api, cid):
            return None
        warning(f"IPFS unpin failed: {e}")
        return False
    except _IPFS_API_ERRORS as e:
        warning(f"IPFS unpin failed: {e}")
        return False


def _ipfs_object_size(ipfs_api: str, cid: str) -> int | None:
    """Return the dag cumulative size in bytes for a CID, or None if unreachable.

    Newer Kubo removed ``object/stat`` — it answers HTTP 200 with an error
    envelope (``{"Type": "error"}``), which ``raise_for_status`` cannot see,
    so every daemon-held CID read as absent (#2339 residual). Probe
    ``dag/stat`` first and keep ``object/stat`` as the older-daemon
    fallback; an error envelope or missing size field means "not here".
    """
    for path, size_key in (("/api/v0/dag/stat", "TotalSize"), ("/api/v0/object/stat", "CumulativeSize")):
        try:
            response = requests.post(
                f"{ipfs_api.rstrip('/')}{path}",
                params={"arg": cid},
                timeout=30,
            )
            response.raise_for_status()
            try:
                data = response.json()
            except ValueError:
                # Kubo 0.43 dag/stat can emit a second JSON document after
                # the first — response.json() rejects the trailing data, so
                # parse the first newline-delimited document instead
                # (#2339 live repro on node2).
                first = response.text.split("\n", 1)[0].strip()
                data = json.loads(first) if first else None
            if not isinstance(data, dict) or data.get("Type") == "error":
                continue
            size = data.get(size_key)
            if size is not None:
                return int(size)
        except (requests.RequestException, RecursionError, OverflowError, ValueError, TypeError, AttributeError):
            continue
    return None


def _ipfs_swarm_connect(ipfs_api: str, multiaddr: str) -> bool:
    """Attempt to connect the local IPFS daemon to a provider multiaddr."""
    try:
        response = requests.post(
            f"{ipfs_api.rstrip('/')}/api/v0/swarm/connect",
            params={"arg": multiaddr},
            timeout=30,
        )
        response.raise_for_status()
        return True
    except _IPFS_API_ERRORS as e:
        warning(f"Could not swarm connect to {multiaddr}: {e}")
        return False


@click.group(
    epilog="""Examples:

  aitbc ipfs upload --file /tmp/data.txt

  aitbc ipfs download --cid Qm..."""
)
@click.pass_context
def ipfs(ctx):
    """Upload, download, pin, and rent IPFS content via the Kubo daemon or filesystem fallback."""
    ctx.ensure_object(dict)


@ipfs.command(
    epilog="""Examples:

  aitbc ipfs upload --file /tmp/data.txt

  aitbc ipfs upload --file /tmp/data.txt --name 'my file' --pin"""
)
@click.option("--file", required=True, type=click.Path(exists=True, readable=True), help="File to upload")
@click.option("--pin", is_flag=True, default=True, help="Pin uploaded content")
@click.option("--name", default=None, help="Human-readable name for the upload")
@click.pass_context
def upload(ctx, file: str, pin: bool, name: str | None):
    """Upload a file to IPFS and return its CID."""
    file_path = Path(file)
    data = file_path.read_bytes()
    _ensure_ipfs_dir()

    ipfs_api = resolve_ipfs_api()
    if ipfs_api:
        try:
            response = _api_post(
                "/api/v0/add",
                params={"pin": "true" if pin else "false", "wrap-with-directory": "false"},
                files={"file": (file_path.name, data)},
                timeout=120,
                ipfs_api=ipfs_api,
            )
            response.raise_for_status()
            result = response.json()
            cid = result.get("Hash") or result.get("cid")
            # Kubo's ``Size`` is the dag cumulative size — UnixFS framing adds
            # ~8 bytes on small files, so it does not match the stored bytes
            # (36-byte file reported 44, #4762). Report the file size like
            # download and the filesystem fallback do.
            size = len(data)
            click.echo(
                json.dumps(
                    {
                        "success": True,
                        "data": {
                            "cid": cid,
                            "size": size,
                            "name": name or file_path.name,
                            "pinned": pin,
                        },
                    }
                )
            )
            return
        except requests.RequestException as e:
            click.echo(
                json.dumps({"success": False, "warning": f"Kubo upload failed: {e}; falling back to filesystem"}), err=True
            )

    # Filesystem fallback
    cid = _cid_for(data)
    cid_path = _make_cid_path(cid)
    cid_path.write_bytes(data)

    items = _load_index()
    items = [i for i in items if i.get("cid") != cid]
    items.append(
        {
            "cid": cid,
            "name": name or file_path.name,
            "size": len(data),
            "pinned": pin,
            "uploaded_at": datetime.now(UTC).isoformat(),
        }
    )
    _save_index(items)

    click.echo(json.dumps({"success": True, "data": {"cid": cid, "size": len(data), "name": name or file_path.name}}))


@ipfs.command(
    epilog="""Examples:

  aitbc ipfs download --cid Qm...

  aitbc ipfs download --cid Qm... --output /tmp/data.txt --wait"""
)
@click.option("--cid", "cid", required=False, help="The Cid.")
@click.option("--output", "output_path", type=click.Path(), help="Write retrieved content to this path")
@click.option("--wait", is_flag=True, default=False, help="Wait for the CID to become available on the network")
@click.option("--access-key", help="Deprecated; use `aitbc market download` instead")
@click.option("--access-secret", help="Deprecated; use `aitbc market download` instead")
@click.option("--rental-id", help="Deprecated; use `aitbc market download` instead")
@click.pass_context
def download(
    ctx,
    cid: str | None,
    output_path: str | None,
    wait: bool,
    access_key: str | None,
    access_secret: str | None,
    rental_id: str | None,
):
    """Download content by CID and optionally write it to a file."""
    if rental_id or access_key or access_secret:
        warning("Paid IPFS retrieval has moved to `aitbc market download`.")

    if not cid:
        error("Provide a CID")
        raise click.Abort()

    ipfs_api = resolve_ipfs_api()

    if ipfs_api:
        try:
            data = _fetch_via_daemon(cid, wait, ipfs_api)
        except requests.RequestException:
            data = None
    else:
        data = None

    if data is None:
        cid_path = _make_cid_path(cid)
        if not cid_path.exists():
            click.echo(json.dumps({"success": False, "error": f"CID not found: {cid}"}))
            raise click.Abort()
        data = cid_path.read_bytes()

    file_path = _write_download(data, output_path)
    click.echo(json.dumps({"success": True, "data": {"cid": cid, "file_path": file_path, "size": len(data)}}))


def _fetch_via_daemon(cid: str, wait: bool, ipfs_api: str) -> bytes:
    """Fetch content bytes from the Kubo daemon, polling while ``wait`` is set."""
    import time

    for _attempt in range(1, 60 if wait else 1):
        response = _api_post("/api/v0/cat", params={"arg": cid}, timeout=30, ipfs_api=ipfs_api)
        if response.status_code == 200:
            break
        if not wait:
            response.raise_for_status()
            break
        time.sleep(2)
    else:
        response = _api_post("/api/v0/cat", params={"arg": cid}, timeout=30, ipfs_api=ipfs_api)
    response.raise_for_status()
    return response.content


def _write_download(data: bytes, output_path: str | None) -> str:
    """Write downloaded bytes to ``output_path`` or a temp file; return its path."""
    if output_path:
        out_path = Path(output_path)
        out_path.write_bytes(data)
        return str(out_path)
    with tempfile.NamedTemporaryFile(delete=False, mode="wb") as tmp:
        tmp.write(data)
        return tmp.name


@ipfs.command(
    epilog="""Examples:

  aitbc ipfs pin --cid Qm..."""
)
@click.option("--cid", "cid", required=True, help="The Cid.")
@click.pass_context
def pin(ctx, cid: str):
    """Pin content by CID on the local Kubo daemon or filesystem index."""
    ipfs_api = resolve_ipfs_api()
    if ipfs_api:
        try:
            response = _api_post("/api/v0/pin/add", params={"arg": cid}, ipfs_api=ipfs_api)
            response.raise_for_status()
            click.echo(json.dumps({"success": True, "data": {"pinned": True, "cid": cid}}))
            return
        except requests.RequestException as e:
            click.echo(json.dumps({"success": False, "warning": f"Kubo pin failed: {e}; using filesystem index"}), err=True)

    _ensure_ipfs_dir()
    cid_path = _make_cid_path(cid)
    if not cid_path.exists():
        result = {"success": False, "error": f"CID not found: {cid}"}
        click.echo(json.dumps(result))
        raise click.Abort()

    items = _load_index()
    found = False
    for item in items:
        if item.get("cid") == cid:
            item["pinned"] = True
            found = True
    if not found:
        items.append(
            {
                "cid": cid,
                "name": cid,
                "size": cid_path.stat().st_size,
                "pinned": True,
                "uploaded_at": datetime.now(UTC).isoformat(),
            }
        )
    _save_index(items)

    click.echo(json.dumps({"success": True, "data": {"pinned": True, "cid": cid}}))


@ipfs.command(
    epilog="""Examples:

  aitbc ipfs unpin --cid Qm..."""
)
@click.option("--cid", "cid", required=True, help="The Cid.")
@click.pass_context
def unpin(ctx, cid: str):
    """Unpin content by CID on the local Kubo daemon or filesystem index."""
    ipfs_api = resolve_ipfs_api()
    daemon_not_pinned = False
    if ipfs_api:
        try:
            unpin_result = _ipfs_unpin_cid(ipfs_api, cid)
        except _KuboInvalidCIDError:
            # Kubo could not parse the argument at all — report the bad
            # CID cleanly instead of the raw 500 + filesystem noise
            # (#4780). No fallback: the daemon never saw a usable CID.
            click.echo(json.dumps({"success": False, "error": f"Invalid CID: {cid}"}))
            raise click.Abort() from None
        if unpin_result is True:
            click.echo(json.dumps({"success": True, "data": {"pinned": False, "cid": cid}}))
            return
        if unpin_result is False:
            click.echo(json.dumps({"success": False, "warning": "Kubo unpin failed; using filesystem index"}), err=True)
        else:
            # Daemon positively reports the CID is not pinned — a clean
            # user-state answer, not a failure worth a warning (#4762).
            daemon_not_pinned = True

    _ensure_ipfs_dir()
    items = _load_index()
    found = False
    for item in items:
        if item.get("cid") == cid:
            item["pinned"] = False
            found = True
    if not found:
        detail = f"CID is not pinned: {cid}" if daemon_not_pinned else f"CID not found: {cid}"
        click.echo(json.dumps({"success": False, "error": detail}))
        raise click.Abort()
    _save_index(items)

    click.echo(json.dumps({"success": True, "data": {"pinned": False, "cid": cid}}))


@ipfs.command(
    name="list",
    epilog="""Examples:

  aitbc ipfs list""",
)
@click.pass_context
def list_items(ctx):
    """List uploaded and pinned IPFS items."""
    ipfs_api = resolve_ipfs_api()
    if ipfs_api:
        try:
            response = _api_post("/api/v0/pin/ls", params={"stream": "true"}, stream=True, ipfs_api=ipfs_api)
            response.raise_for_status()
            items = []
            for line in response.iter_lines():
                if line:
                    try:
                        obj = json.loads(line.decode())
                        items.append(
                            {
                                "cid": obj.get("Cid") or obj.get("cid"),
                                "type": obj.get("Type") or obj.get("type"),
                            }
                        )
                    except json.JSONDecodeError:
                        continue
            click.echo(json.dumps({"success": True, "data": {"items": items}}))
            return
        except requests.RequestException as e:
            click.echo(
                json.dumps({"success": False, "warning": f"Kubo pin list failed: {e}; using filesystem index"}), err=True
            )

    items = _load_index()
    click.echo(json.dumps({"success": True, "data": {"items": items}}))


# ---------------------------------------------------------------------------
# Paid IPFS hosting commands have moved to `aitbc market host`.
# Free/local IPFS helpers remain here for upload, pin, list, and download.
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    ipfs()
# ---------------------------------------------------------------------------
# Island IPFS subscription and swarm-key commands
# ---------------------------------------------------------------------------


def _load_wallet_key(
    wallet_name: str,
    password: str | None = None,
    password_file: str | None = None,
    password_stdin: bool = False,
) -> tuple[str, PrivateKey]:
    """Load a file wallet and return (address, private_key).

    #2450: the wallet-existence check runs before the password source is
    resolved — the same gate order every other secret-bearing leaf uses.
    """
    report = find_wallet_file_report(wallet_name)
    keystore = report.path
    if keystore is None:
        raise click.BadParameter(wallet_not_found_message(report))
    note = ambiguous_wallet_note(report)
    if note:
        warning(note)
    service_note = service_dir_wallet_note(report)
    if service_note:
        info(service_note)

    data = json.loads(keystore.read_text())
    address = data.get("address")
    if not address:
        raise click.BadParameter(f"Wallet '{wallet_name}' has no address")

    resolved_password = resolve_wallet_password(
        wallet_name,
        password=password,
        password_file=password_file,
        password_stdin=password_stdin,
        allow_unencrypted=True,
        wallet_path=keystore,
        ctx=click.get_current_context(silent=True),
    )
    if data.get("encrypted") or data.get("encrypted_private_key"):
        if not resolved_password:
            raise click.BadParameter(
                f"Wallet '{wallet_name}' is encrypted; provide --password-file, --password-stdin, or --password"
            )
        private_key_hex = decrypt_private_key(keystore, resolved_password)
    else:
        private_key_hex = data.get("private_key", "")

    if not private_key_hex:
        raise click.BadParameter(f"Wallet '{wallet_name}' has no private key")
    if isinstance(private_key_hex, str) and private_key_hex.startswith("0x"):
        private_key_hex = private_key_hex[2:]

    try:
        from eth_keys.datatypes import PrivateKey

        private_key = PrivateKey(bytes.fromhex(private_key_hex))
    except ValueError as e:
        raise click.BadParameter(f"Invalid private key in wallet '{wallet_name}': {e}") from e

    return address, private_key


def _default_rpc_url(rpc_url: str | None) -> str:
    if rpc_url:
        return rpc_url
    config = get_config()
    return getattr(config, "blockchain_rpc_url", "http://127.0.0.1:8202") or "http://127.0.0.1:8202"


def _default_coordinator_url(coordinator_url: str | None) -> str:
    if coordinator_url:
        return coordinator_url
    config = get_config()
    return getattr(config, "coordinator_api_url", "http://127.0.0.1:8203") or "http://127.0.0.1:8203"


@click.group(name="island")
@click.pass_context
def island(ctx):
    """Private island IPFS subscription and swarm-key management."""
    ctx.ensure_object(dict)


@island.command()
@click.option("--wallet", "wallet_name", required=True, help="Wallet name to pay from")
@click.option("--to", "to_address", required=True, help="Island treasury / recipient address")
@click.option("--island-id", required=True, help="Island identifier (e.g. ait-localnet-island)")
@click.option("--duration", type=int, default=1000, help="Subscription duration in blocks (default 1000)")
@click.option(
    "--quota",
    type=int,
    default=1073741824,
    help="Storage quota in bytes (default 1 GiB) — the most the island's nodes will keep for you across all hosting offers; enforced when hosting jobs are created and when pins are confirmed",
)
@click.option("--amount", type=DECIMAL, required=True, help="Payment amount in AIT")
@click.option(
    "--fee", type=DECIMAL, default=DEFAULT_TX_FEE_AIT, show_default=True, help="Transaction fee in AIT (standard chain fee)"
)
@ALLOW_HIGH_FEE_OPTION
@wallet_password_options
@click.option("--rpc-url", help="Blockchain RPC URL")
@click.pass_context
def subscribe(
    ctx,
    wallet_name: str,
    to_address: str,
    island_id: str,
    duration: int,
    quota: int,
    amount: Decimal,
    fee: Decimal,
    allow_high_fee: bool,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    rpc_url: str | None,
):
    """Subscribe to a private island IPFS network.

    Submits an IPFS_SUBSCRIPTION transaction that creates or extends an
    on-chain subscription record. The member can then request the swarm key
    with `aitbc-cli ipfs island swarm-key`.
    """
    validate_tx_fee(ctx, fee, allow_high_fee=allow_high_fee)
    # #2450: wallet gate before secret gate — _send_transaction_impl reports
    # the missing wallet; resolving the password here would let a bad
    # --password-file preempt that refusal.
    resolved_password = (
        resolve_wallet_password(
            wallet_name,
            password=password,
            password_file=password_file,
            password_stdin=password_stdin,
            allow_unencrypted=True,
            ctx=click.get_current_context(silent=True),
        )
        if find_wallet_file_report(wallet_name).path is not None
        else None
    )
    resolved_rpc_url = _default_rpc_url(rpc_url)
    payload = {
        "island_id": island_id,
        "duration_blocks": duration,
        "quota_bytes": quota,
    }

    tx_hash = _send_transaction_impl(
        from_wallet=wallet_name,
        to_address=to_address,
        amount=amount,
        fee=fee,
        password=resolved_password,
        rpc_url=resolved_rpc_url,
        tx_type="IPFS_SUBSCRIPTION",
        payload=payload,
    )
    if tx_hash:
        success(f"Island IPFS subscription transaction sent: {tx_hash}")
        click.echo(
            json.dumps(
                {
                    "success": True,
                    "data": {
                        "tx_hash": tx_hash,
                        "island_id": island_id,
                        "duration_blocks": duration,
                        "quota_bytes": quota,
                    },
                },
                indent=2,
            )
        )
    else:
        abort(None, "Failed to send island IPFS subscription transaction")


@island.command(name="swarm-key")
@click.option("--wallet", "wallet_name", required=True, help="Wallet name whose address is subscribed")
@click.option("--island-id", required=True, help="Island identifier")
@click.option("--coordinator-url", help="Coordinator API base URL")
@click.option("--chain-id", help="Blockchain chain ID (auto-detected from RPC if omitted)")
@click.option("--rpc-url", help="Blockchain RPC URL for chain ID auto-detection")
@click.option("--api-key", help="Coordinator API key (default from config / AITBC_API_KEY / MINER_API_KEYS)")
@wallet_password_options
@click.option("--output", "output_path", type=click.Path(), help="Optional path to write the swarm.key")
@click.option("--bootstrap", is_flag=True, help="Also print a bootstrap multiaddr for the hub island daemon")
@click.pass_context
def swarm_key(
    ctx,
    wallet_name: str,
    island_id: str,
    coordinator_url: str | None,
    chain_id: str | None,
    rpc_url: str | None,
    api_key: str | None,
    password: str | None,
    password_file: str | None,
    password_stdin: bool,
    output_path: str | None,
    bootstrap: bool,
):
    """Request the swarm key for a subscribed island IPFS network.

    Signs an authorization challenge with the wallet key and calls the
    coordinator swarm-key endpoint. The coordinator checks the on-chain
    subscription before returning the key.
    """
    # #2450: _load_wallet_key checks the wallet before resolving the
    # password source — the unified gate order.
    member_address, private_key = _load_wallet_key(
        wallet_name, password=password, password_file=password_file, password_stdin=password_stdin
    )

    resolved_rpc_url = _default_rpc_url(rpc_url)
    if not chain_id:
        chain_id = get_chain_id(resolved_rpc_url, override=None, timeout=5)
        if not chain_id:
            error("Could not auto-detect chain_id; pass --chain-id explicitly")
            raise click.Abort()

    resolved_coordinator_url = _default_coordinator_url(coordinator_url)
    api_key_candidates = _resolve_swarm_api_key_candidates(api_key)

    base = resolved_coordinator_url.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]

    nonce, working_api_key = _request_swarm_nonce(ctx, base, api_key_candidates, chain_id, island_id, member_address)
    request = _build_swarm_key_request(chain_id, island_id, member_address, nonce, private_key)
    response = _post_swarm_key(ctx, base, working_api_key, request)

    data = response.json()
    key = data.get("swarm_key", "")
    if output_path:
        _write_swarm_key(output_path, key)

    result_data = _swarm_result_data(data, key, bootstrap, written_to_file=bool(output_path))
    click.echo(json.dumps({"success": True, "data": result_data}, indent=2))


def _resolve_swarm_api_key_candidates(api_key: str | None) -> list[str]:
    """Ordered unique credential candidates for the coordinator swarm-key flow.

    #4495: the generic config ``api_key`` slot is provisioned with the
    *market* service key on current deployments, which the coordinator
    middleware rejects — and because it was consulted first it shadowed the
    node-local coordinator credential resolution entirely. Order is explicit
    flag, then env/env-file resolution (``AITBC_API_KEY``,
    ``/etc/aitbc/aitbc-cli.env``, ``/etc/aitbc/aitbc-coordinator-api.env``
    miner keys — node-local truth), then the generic config key last. Every
    candidate is tried in turn because a drifted-but-present key 401s rather
    than missing.
    """
    candidates: list[str] = []
    for candidate in (api_key, _resolve_api_key({}), getattr(get_config(), "api_key", None)):
        if candidate and str(candidate) not in candidates:
            candidates.append(str(candidate))
    if not candidates:
        abort(None, "No API key available; set AITBC_API_KEY, add api_key to config, or pass --api-key")
        raise AssertionError("unreachable: abort always raises")
    return candidates


def _request_swarm_nonce(
    ctx, base: str, api_keys: list[str], chain_id: str, island_id: str, member_address: str
) -> tuple[str, str]:
    """Fetch the server-issued swarm-key nonce; aborts on failure.

    Returns ``(nonce, api_key)`` — the credential the coordinator accepted,
    which the signed retrieval POST must reuse. A 401 means the credential
    class is wrong, not the flow: the next candidate is tried (#4495).
    """
    # V13-RES2-IPFS-SWARM-1 (#1712): the nonce is server-issued — single-use,
    # expiring, and bound to (chain_id, island_id, member_address) — and the
    # signed challenge covers chain_id so it cannot be replayed elsewhere.
    nonce = ""
    for index, api_key in enumerate(api_keys):
        last = index == len(api_keys) - 1
        try:
            nonce_response = requests.post(
                f"{base}/v1/ipfs/island/swarm-key/nonce",
                json={
                    "chain_id": chain_id,
                    "island_id": island_id,
                    "member_address": member_address,
                },
                headers={"X-Api-Key": api_key},
                timeout=30,
            )
            if nonce_response.status_code == 401 and not last:
                continue
            nonce_response.raise_for_status()
            nonce = str(nonce_response.json().get("nonce") or "")
        except requests.RequestException as e:
            if isinstance(e, requests.HTTPError) and e.response is not None:
                click.echo(e.response.text, err=True)
            abort(ctx, f"Failed to request swarm key: {e}", from_exception=e)
            return "", ""
        if nonce:
            return nonce, api_key
    abort(ctx, "Failed to request swarm key: coordinator returned no nonce", from_exception=None)
    return "", ""


def _build_swarm_key_request(chain_id: str, island_id: str, member_address: str, nonce: str, private_key: PrivateKey) -> dict:
    """Sign the swarm-key challenge and assemble the request body."""
    challenge = f"{chain_id}:{island_id}:{member_address}:{nonce}".encode()
    msg_hash = "0x" + keccak(challenge).hex()
    private_key_hex = private_key.to_hex()
    signature = sign_transaction_hash(msg_hash, private_key_hex)

    return {
        "chain_id": chain_id,
        "island_id": island_id,
        "member_address": member_address,
        "nonce": nonce,
        "signature": signature,
    }


def _post_swarm_key(ctx, base: str, api_key: str, request: dict):
    """POST the signed swarm-key request; aborts on failure."""
    url = f"{base}/v1/ipfs/island/swarm-key"
    try:
        response = requests.post(
            url,
            json=request,
            headers={"X-Api-Key": api_key},
            timeout=30,
        )
        response.raise_for_status()
    except requests.RequestException as e:
        if isinstance(e, requests.HTTPError) and e.response is not None:
            click.echo(e.response.text, err=True)
        abort(ctx, f"Failed to request swarm key: {e}", from_exception=e)
        return None
    return response


def _write_swarm_key(output_path: str, key: str) -> None:
    """Write the swarm key with 0o600 at creation — it is a secret."""
    out_path = Path(output_path)
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key)
    success(f"Swarm key written to {output_path}")


def _swarm_result_data(data: dict[str, Any], key: str, bootstrap: bool, *, written_to_file: bool = False) -> dict[str, Any]:
    result_data: dict[str, Any] = {
        "island_id": data.get("island_id"),
        "chain_id": data.get("chain_id"),
        "member_address": data.get("member_address"),
        # #2798: once the key is safely on disk (0600) echoing it again just
        # leaks it into scrollback/CI logs/`tee`. Without --output the JSON
        # echo is the only delivery, so the key stays.
        "swarm_key": "***" if written_to_file else key,
    }
    if written_to_file:
        result_data["swarm_key_note"] = "key written to --output file (0600); value not echoed"
    if bootstrap and data.get("hub_multiaddr_template"):
        template = data.get("hub_multiaddr_template", "")
        # The template contains <hub_peer_id>; keep it as a hint if peer id not known.
        if "<hub_peer_id>" in template:
            result_data["bootstrap_hint"] = template
        else:
            result_data["bootstrap"] = template
    return result_data


ipfs.add_command(island, name="island")
