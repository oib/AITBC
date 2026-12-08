"""Pure software-offer spec helpers shared by the CLI publisher and the
miner's pre-publish unchanged-gate (#4482, MINER-OFFER-UNCHANGED-GATE-1).

Everything here is free of click/CLI-output coupling so both sides compute
identical offer inputs: the miner gate's skip decision is only correct when
it compares exactly what ``aitbc market offer`` would publish, and a drifted
reimplementation would silently freeze stale offers. User-facing messages
surface as ``(level, text)`` events the caller renders however it wants —
the CLI prints them, the miner logs them.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import subprocess
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


def compute_plugin_id(service_type: str, model: str) -> str:
    """Derive the plugin_id used by the market service."""
    return f"{service_type}-{model.replace(':', '-')}"


def discover_local_gpus() -> list[dict[str, Any]]:
    """Discover local NVIDIA GPUs with full specs via nvidia-smi."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,memory.total,compute_cap,uuid",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            logger.debug("nvidia-smi query failed: %s", result.stderr)
            return []
        gpus = []
        for line in result.stdout.strip().split("\n"):
            if not line:
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                continue
            gpus.append(
                {
                    "index": str(int(parts[0])),
                    "name": parts[1],
                    "memory_gb": int(parts[2]) // 1024,
                    "compute_capability": parts[3] if len(parts) > 3 else "",
                    "uuid": parts[4] if len(parts) > 4 else "",
                }
            )
        return gpus
    except FileNotFoundError:
        logger.debug("nvidia-smi not found - GPU discovery skipped")
        return []
    except subprocess.TimeoutExpired:
        logger.debug("nvidia-smi timeout - GPU discovery skipped")
        return []
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError, RuntimeError) as e:
        logger.debug("Error running nvidia-smi: %s", e)
        return []


def resolve_offer_gpu(
    service_type: str, is_cloud: bool, gpu_name: str | None, gpu_device: str | None
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """Fill in gpu_* offer fields — explicit args, nvidia-smi discovery, or stubs.

    Pure port of the CLI's ``_resolve_offer_gpu``/``_discover_offer_gpu`` pair:
    returns ``(gpu, events)`` where events are ``(level, message)`` tuples the
    caller surfaces (the CLI prints them via info/warning; the miner logs
    them). The byte-level output must not diverge between the two callers —
    the unchanged-gate's identical comparison keys on these exact fields.
    """
    events: list[tuple[str, str]] = []
    gpu: dict[str, Any] = {
        "gpu_name": gpu_name,
        "gpu_device": gpu_device,
        "gpu_uuid": None,
        "gpu_memory_gb": 0,
        "compute_capability": "",
        "gpu_model": "",
    }
    if service_type == "ipfs":
        gpu.update(gpu_name="N/A (IPFS)", gpu_device="N/A", gpu_uuid="N/A", compute_capability="N/A", gpu_model="N/A")
    if not is_cloud and service_type != "ipfs":
        _fill_discovered_gpu(gpu, events)
    elif gpu_name is None and is_cloud:
        gpu.update(gpu_name="N/A (cloud)", gpu_device="N/A", gpu_uuid="N/A", compute_capability="N/A", gpu_model="N/A")
    elif gpu_device is None and not is_cloud:
        gpu["gpu_device"] = "0"  # Default to first GPU
    return gpu, events


def _fill_discovered_gpu(gpu: dict[str, Any], events: list[tuple[str, str]]) -> None:
    """Populate gpu fields from nvidia-smi, honoring an explicit name/device pick."""
    gpu_name, gpu_device = gpu["gpu_name"], gpu["gpu_device"]
    discovered_gpus = discover_local_gpus()
    selected_gpu = None
    if discovered_gpus:
        if gpu_device is not None:
            selected_gpu = next((g for g in discovered_gpus if g["index"] == gpu_device), discovered_gpus[0])
        elif gpu_name is not None:
            selected_gpu = next((g for g in discovered_gpus if g["name"] == gpu_name), discovered_gpus[0])
        else:
            selected_gpu = discovered_gpus[0]
    if selected_gpu:
        gpu.update(
            gpu_name=selected_gpu["name"],
            gpu_device=selected_gpu["index"],
            gpu_uuid=selected_gpu["uuid"],
            gpu_memory_gb=selected_gpu["memory_gb"],
            compute_capability=selected_gpu["compute_capability"],
            gpu_model=selected_gpu["name"],
        )
        events.append(
            (
                "info",
                f"Auto-detected GPU: {gpu['gpu_name']} ({gpu['gpu_memory_gb']} GB, "
                f"compute {gpu['compute_capability']}, device {gpu['gpu_device']}, UUID: {gpu['gpu_uuid']})",
            )
        )
    elif gpu_name is None:
        events.append(("warning", "Failed to auto-detect GPU info"))
        gpu.update(gpu_name="Unknown GPU", gpu_device="0", gpu_model="Unknown GPU")
    else:
        gpu["gpu_model"] = gpu_name
        if gpu_device is None:
            gpu["gpu_device"] = "0"


def ipfs_public_multiaddr(addrs: list[str]) -> str:
    """Best buyer-dialable multiaddr: public IPv4, then private IPv4, then IPv6.

    Private IPv4 still beats IPv6: on an all-private swarm (sandbox/incus
    meshes, NATed fleets) every /ip4/ candidate used to be skipped, so the
    fallback returned an IPv6 ULA addr peers may not dial (#4025).
    """
    v4_public: list[str] = []
    v4_private: list[str] = []
    v6: list[str] = []
    for addr in addrs:
        m4 = re.match(r"/ip4/(\d+)\.(\d+)\.(\d+)\.(\d+)", addr)
        if m4:
            first, second = int(m4.group(1)), int(m4.group(2))
            if first == 127:
                continue
            if first == 10 or (first == 172 and 16 <= second <= 31) or (first == 192 and second == 168):
                v4_private.append(addr)
            else:
                v4_public.append(addr)
            continue
        if re.match(r"/ip6/(?!::1(?:/|$))", addr):
            v6.append(addr)
    for group in (v4_public, v4_private, v6):
        if group:
            return group[0]
    return addrs[-1] if addrs else ""


def url_hostname(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    return (urlparse(raw if "://" in raw else f"//{raw}").hostname or "").lower()


def is_ip_host(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


def configured_shop_public_base(shop_url: str | None) -> str:
    """Validated public base from a raw shop_url value, or "" when unusable."""
    raw = shop_url
    if not raw:
        return ""
    base = str(raw).strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    if not base:
        return ""
    if "://" not in base:
        base = f"https://{base}"
    parsed = urlparse(base)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
    ):
        logger.warning("Ignoring invalid shop_url for market offer public endpoint: %s", raw)
        return ""
    return base


def offer_endpoints(
    service_type: str,
    ipfs_port: int,
    ipfs_public_multiaddr: str,
    *,
    hub_host: str | None,
    shop_url: str | None,
) -> tuple[str, str]:
    """Public nginx-routed endpoint buyers use + the local loopback endpoint.

    ``hub_host`` is the raw hub discovery host/URL (``hub_discovery_url``);
    ``shop_url`` the raw configured shop base. Both callers pass their own
    config source — the CLI its ``CLIConfig``, the miner its service env —
    and the derivation must stay identical between them (#4482).
    """
    local_ports = {"ollama": 11434, "whisper": 8110, "ffmpeg": 8230, "ipfs": 0, "hermes": 8270}
    local_port = ipfs_port if service_type == "ipfs" and ipfs_port else local_ports.get(service_type, 8110)
    hub_hostname = url_hostname(hub_host) or "hub.aitbc.invalid"
    base_domain = "" if is_ip_host(hub_hostname) else hub_hostname.removeprefix("hub.")
    node_hostname = socket.getfqdn()
    # If FQDN doesn't end with the base domain, construct it from short hostname + base domain
    if base_domain and not node_hostname.endswith(base_domain):
        node_hostname = f"{socket.gethostname()}.{base_domain}"
    # nginx routes: /whisper/ → :8110, /ollama/ → :11434 (see deployment/nginx-aitbc.conf)
    nginx_paths = {"ollama": "ollama", "whisper": "whisper", "ffmpeg": "ffmpeg", "ipfs": "ipfs", "hermes": "hermes"}
    nginx_path = nginx_paths.get(service_type, service_type)
    shop_base = configured_shop_public_base(shop_url)
    if ipfs_public_multiaddr:
        public = ipfs_public_multiaddr
    elif shop_base:
        public = f"{shop_base}/{nginx_path}"
    else:
        public = f"https://{node_hostname}/{nginx_path}"
    return public, f"http://localhost:{local_port}"


def listing_is_identical(
    listing, description, service_type, model_or_variant, price, unit, gpu, disk_quota_mb, public_endpoint
) -> bool:
    """Field-identical comparison between an active chain listing and the
    offer a publisher would submit — the dedup/no-op decision both the CLI
    and the miner gate must agree on bit for bit (#4482)."""
    return (
        float(listing.get("price", 0)) == float(price)
        and listing.get("price_unit") == unit
        and listing.get("description", "") == (description or f"{service_type} — {model_or_variant} at {price} AIT/{unit}")
        and listing.get("gpu_name", "") == (gpu["gpu_name"] or "")
        and listing.get("gpu_model", "") == (gpu["gpu_model"] or "")
        and str(listing.get("gpu_device", "")) == str(gpu["gpu_device"] or "")
        and listing.get("memory_gb") == gpu["gpu_memory_gb"]
        and listing.get("disk_quota_mb") == disk_quota_mb
        and listing.get("compute_capability", "") == (gpu["compute_capability"] or "")
        and listing.get("endpoint", "") == public_endpoint
    )
