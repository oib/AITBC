"""
Node client for multi-chain operations
"""

import asyncio
import os
import statistics
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from urllib.parse import urlparse
from aitbc_cli.core.config import NodeConfig
from aitbc_cli.models.chain import ChainInfo, ChainStatus, ChainType, ConsensusAlgorithm

from aitbc import get_logger

logger = get_logger(__name__)

# Failure surface for the httpx calls below: transport/HTTP errors, JSON
# decode failures, response-shape mismatches, and the RuntimeError sentinels
# raised for non-2xx responses inside the try blocks.
_NODE_ERRORS = (
    httpx.HTTPError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
)


def _endpoint_has_api_surface(endpoint: str) -> bool:
    """True when the endpoint's URL *path* is an /api-prefixed admin API.

    Path-only: an `api-gateway:8201` style hostname carries 'api' without
    exposing the admin surface — matching the raw string would misfire.
    """
    return urlparse(endpoint).path.rstrip("/").startswith("/api")


class NodeClient:
    """Client for communicating with AITBC nodes"""

    def __init__(self, node_config: NodeConfig):
        self.config = node_config
        self._client: httpx.AsyncClient | None = None
        self._session_id: str | None = None
        self._mock_fallback_count = 0
        self._dev_mocks_enabled = os.getenv("DEV_MOCKS_ENABLED", "false").lower() == "true"

    async def __aenter__(self):
        """Async context manager entry"""
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.config.timeout), limits=httpx.Limits(max_connections=self.config.max_connections)
        )
        await self._authenticate()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit"""
        if self._client:
            await self._client.aclose()

    async def _authenticate(self):
        """Authenticate with the node"""
        if self._client is None:
            raise RuntimeError("Client not initialized")
        # The auth surface lives on the node's admin API; a plain chain-rpc
        # endpoint has no /api/* routes, and this stub's session id is never
        # consumed — skip it so a healthy rpc doesn't see a 404 on every
        # connect (OPS-NOISE-3).
        if not _endpoint_has_api_surface(self.config.endpoint):
            return
        try:
            # For now, we'll use a simple authentication
            # In production, this would use proper authentication
            response = await self._client.post(f"{self.config.endpoint}/api/auth", json={"action": "authenticate"})
            if response.status_code == 200:
                data = response.json()
                self._session_id = data.get("session_id")
        except _NODE_ERRORS as e:
            # For development, we'll continue without authentication
            if self._dev_mocks_enabled:
                logger.warning("[DEV_MODE] Authentication failed for node %s: %s", self.config.id, e)
            else:
                logger.error("Authentication failed for node %s: %s", self.config.id, e)
                raise

    async def get_node_info(self) -> dict[str, Any]:
        """Get node information.

        The ``/api/*`` admin surface only exists on nodes that expose the
        management API; a plain chain-rpc endpoint answers with the public
        routes instead. For those, compose the report from ``/health``,
        ``/proposer`` and per-chain ``/head`` so callers see real fields
        only — host telemetry (cpu/mem/disk/net/uptime) is not published by
        the chain RPC and is simply absent rather than fabricated (#2230).
        """
        if self._client is None:
            raise RuntimeError("Client not initialized")
        if not _endpoint_has_api_surface(self.config.endpoint):
            return await self._get_rpc_node_info()
        try:
            response = await self._client.get(f"{self.config.endpoint}/api/node/info")
            if response.status_code == 200:
                return response.json()  # type: ignore[no-any-return]
            else:
                raise RuntimeError(f"Node info request failed: {response.status_code}")
        except _NODE_ERRORS as e:
            # Return mock data for development
            if self._dev_mocks_enabled:
                self._mock_fallback_count += 1
                logger.warning(
                    "[DEV_MODE] Using mock node info for %s (fallback #%s)", self.config.id, self._mock_fallback_count
                )
                return self._get_mock_node_info()
            else:
                logger.error("Failed to get node info for %s: %s", self.config.id, e)
                raise

    async def _get_rpc_node_info(self) -> dict[str, Any]:
        """Compose node info from the public chain-rpc routes."""
        base = self.config.endpoint.rstrip("/")
        if base.endswith("/rpc"):
            base = base[: -len("/rpc")]
        response = await self._client.get(f"{base}/health")  # type: ignore[union-attr]
        if response.status_code != 200:
            raise RuntimeError(f"Node info request failed: {response.status_code}")
        health = response.json()

        hosted_chains: dict[str, Any] = {}
        for cid in health.get("supported_chains") or []:
            hosted_chains[cid] = {
                "type": "main",
                "status": "active",
                "block_height": await self._fetch_block_height(cid),
            }

        return {
            "node_id": self.config.id,
            "endpoint": self.config.endpoint,
            "status": health.get("status", "unknown"),
            "proposer_id": health.get("proposer_id") or "",
            "node_wallet": health.get("node_wallet") or "",
            "supported_chains": health.get("supported_chains") or [],
            "hosted_chains": hosted_chains,
        }

    async def _get_supported_chains(self) -> list[str]:
        """Return the node's ``supported_chains`` list.

        Uses the /health endpoint (mapped from a /rpc endpoint). Raises
        ``RuntimeError`` for a non-200 response so callers can apply their
        dev-mock fallback uniformly.
        """
        health_url = f"{self.config.endpoint}/health"
        if "/rpc" in self.config.endpoint:
            health_url = self.config.endpoint.replace("/rpc", "/health")

        response = await self._client.get(health_url)  # type: ignore[union-attr]
        if response.status_code != 200:
            raise RuntimeError(f"Health request failed: {response.status_code}")
        health_data = response.json()
        chains: list[str] = health_data.get("supported_chains", [os.getenv("CHAIN_ID", "")])
        return chains

    async def _fetch_block_height(self, chain_id: str) -> int:
        """Fetch the current block height for a chain via the head endpoint."""
        try:
            head_url = f"{self.config.endpoint}/rpc/head?chain_id={chain_id}"
            if "/rpc" in self.config.endpoint:
                head_url = f"{self.config.endpoint}/head?chain_id={chain_id}"
            head_resp = await self._client.get(head_url, timeout=2.0)  # type: ignore[union-attr]
            if head_resp.status_code == 200:
                head_data = head_resp.json()
                return int(head_data.get("height", 0))
        except _NODE_ERRORS:
            logger.debug("Head endpoint unavailable for chain %s", chain_id, exc_info=True)
        return 0

    def _chain_info_from_id(self, cid: str, block_height: int, rpc_info: dict[str, Any] | None = None) -> ChainInfo:
        """Build the ChainInfo record for a supported chain id.

        Only fields the node actually publishes are reported (#2408): the
        chain id, the ``/rpc/head`` height, the ``/rpc/info`` block time, and
        the on-disk ``chain.db`` size when this CLI runs on the node itself.
        Counts the RPC does not expose stay 0 rather than carrying the
        fabricated 50.5MB/3-node/25-client constants that made every chain
        look identical.
        """
        genesis_params = (rpc_info or {}).get("genesis_params") or {}
        block_time_seconds = genesis_params.get("block_time_seconds")
        block_time = (
            int(round(block_time_seconds)) if isinstance(block_time_seconds, (int, float)) and block_time_seconds > 0 else 0
        )
        return self._parse_chain_info(
            {
                "id": cid,
                "name": cid,
                "type": "main",
                "purpose": "unknown",
                "status": "active",
                "size_mb": self._local_chain_db_size_mb(cid),
                "node_count": 0,
                "active_nodes": 0,
                "block_height": block_height,
                "block_time": block_time,
                "privacy": {"visibility": "public"},
            }
        )

    @staticmethod
    def _local_chain_db_size_mb(chain_id: str) -> float:
        """Real on-disk size of the chain store, when measurable locally.

        ``DATA_DIR/data/<chain_id>/chain.db`` is the chain-store convention
        (``aitbc_chain.config``); the file only exists when the CLI runs on
        the node itself — for remote endpoints this returns 0.0 (unknown),
        never a placeholder.
        """
        db = Path(os.environ.get("AITBC_DATA_DIR", "/var/lib/aitbc")) / "data" / chain_id / "chain.db"
        try:
            return round(db.stat().st_size / (1024 * 1024), 1)
        except OSError:
            return 0.0

    async def _fetch_chain_rpc_info(self, chain_id: str) -> dict[str, Any] | None:
        """Best-effort ``/rpc/info`` payload for real per-chain fields."""
        return await self._rpc_get_json(self._rpc_url(f"/info?chain_id={chain_id}"))

    async def get_hosted_chains(self) -> list[ChainInfo]:
        """Get all chains hosted by this node"""
        if self._client is None:
            raise RuntimeError("Client not initialized")
        try:
            chains = await self._get_supported_chains()
            result: list[ChainInfo] = []
            for cid in chains:
                rpc_info = await self._fetch_chain_rpc_info(cid)
                height = (rpc_info or {}).get("height")
                block_height = int(height) if isinstance(height, (int, float)) else await self._fetch_block_height(cid)
                result.append(self._chain_info_from_id(cid, block_height, rpc_info))
            return result
        except _NODE_ERRORS as e:
            if not self._dev_mocks_enabled:
                # Debug, not error: multi-node fan-out callers classify
                # per-node failures themselves, and the exception text
                # ("All connection attempts failed") reads as command failure
                # on stderr even when sibling nodes answered (#2424).
                logger.debug("Hosted-chains query failed for %s: %s", self.config.id, e)
                raise
            logger.warning("[DEV_MODE] Using mock chains for %s: %s", self.config.id, e)
            return self._get_mock_chains()

    async def get_chain_info(self, chain_id: str) -> ChainInfo | None:
        """Get specific chain information"""
        if self._client is None:
            raise RuntimeError("Client not initialized")
        try:
            try:
                chains = await self._get_supported_chains()
            except RuntimeError:
                # Non-200 health response — the chain is simply unknown here.
                return None
            if chain_id in chains:
                rpc_info = await self._fetch_chain_rpc_info(chain_id)
                height = (rpc_info or {}).get("height")
                block_height = int(height) if isinstance(height, (int, float)) else await self._fetch_block_height(chain_id)
                return self._chain_info_from_id(chain_id, block_height, rpc_info)
            return None
        except _NODE_ERRORS as e:
            if not self._dev_mocks_enabled:
                logger.error("Failed to get chain info for %s on %s: %s", chain_id, self.config.id, e)
                raise
            # Fallback to pure mock
            mock_chains = self._get_mock_chains()
            for chain in mock_chains:
                if chain.id == chain_id:
                    return chain
            return None

    async def create_chain(self, genesis_block: dict[str, Any]) -> str:
        """Create a new chain on this node"""
        if self._client is None:
            raise RuntimeError("Client not initialized")
        try:
            response = await self._client.post(f"{self.config.endpoint}/api/chains", json=genesis_block)
            if response.status_code == 201:
                data = response.json()
                return data["chain_id"]  # type: ignore[no-any-return]
            else:
                raise RuntimeError(f"Chain creation failed: {response.status_code}")
        except _NODE_ERRORS as e:
            if not self._dev_mocks_enabled:
                logger.error("Chain creation failed on node %s: %s", self.config.id, e)
                raise
            # Mock chain creation for development
            chain_id = genesis_block.get("chain_id", f"MOCK-CHAIN-{hash(str(genesis_block)) % 10000}")
            logger.info("Mock created chain %s on node %s", chain_id, self.config.id)
            return chain_id  # type: ignore[no-any-return]

    async def delete_chain(self, chain_id: str) -> bool:
        """Delete a chain from this node"""
        if self._client is None:
            raise RuntimeError("Client not initialized")
        try:
            response = await self._client.delete(f"{self.config.endpoint}/api/chains/{chain_id}")
            if response.status_code == 200:
                return True
            else:
                raise RuntimeError(f"Chain deletion failed: {response.status_code}")
        except _NODE_ERRORS as e:
            if not self._dev_mocks_enabled:
                logger.error("Chain deletion failed on node %s: %s", self.config.id, e)
                raise
            # Mock chain deletion for development
            logger.info("Mock deleted chain %s from node %s", chain_id, self.config.id)
            return True

    async def get_chain_stats(self, chain_id: str) -> dict[str, Any]:
        """Get chain statistics"""
        if self._client is None:
            raise RuntimeError("Client not initialized")
        try:
            if not _endpoint_has_api_surface(self.config.endpoint):
                # Chain-rpc endpoint: no /api/* surface. Use the rpc head
                # endpoint — same shape get_hosted_chains already uses —
                # enriched with real block-window and validator data so
                # callers do not read structural zeros as live metrics
                # (#2412).
                head_url = f"{self.config.endpoint}/rpc/head?chain_id={chain_id}"
                if "/rpc" in self.config.endpoint:
                    head_url = f"{self.config.endpoint}/head?chain_id={chain_id}"
                response = await self._client.get(head_url)
                if response.status_code == 200:
                    head = response.json()
                    return await self._rpc_head_chain_stats(chain_id, head)
                raise RuntimeError(f"Chain head request failed: {response.status_code}")
            response = await self._client.get(f"{self.config.endpoint}/api/chains/{chain_id}/stats")
            if response.status_code == 200:
                return response.json()  # type: ignore[no-any-return]
            else:
                raise RuntimeError(f"Chain stats request failed: {response.status_code}")
        except _NODE_ERRORS as e:
            if not self._dev_mocks_enabled:
                # Debug, not error: the analytics fan-out is the only caller
                # and it classifies per-chain failures into one consolidated
                # warning — an error line per dead chain per call reads as
                # command failure on an exit-0 partial success (#2412, same
                # pattern as the #2424 hosted-chains fix).
                logger.debug("Chain stats request failed for %s on %s: %s", chain_id, self.config.id, e)
                raise
            # Return mock stats for development
            return self._get_mock_chain_stats(chain_id)

    def _rpc_url(self, path: str) -> str:
        """Build a /rpc/* URL whether the configured endpoint already ends in /rpc."""
        base = self.config.endpoint.rstrip("/")
        if base.endswith("/rpc"):
            return f"{base}{path}"
        return f"{base}/rpc{path}"

    async def _rpc_get_json(self, url: str) -> dict[str, Any] | None:
        """Best-effort GET returning parsed JSON, or None on any failure."""
        try:
            response = await self._client.get(url)  # type: ignore[union-attr]
            if response.status_code == 200:
                data = response.json()
                return data if isinstance(data, dict) else None
        except _NODE_ERRORS:
            logger.debug("rpc stats probe failed for %s", url, exc_info=True)
        return None

    async def _rpc_head_chain_stats(self, chain_id: str, head: dict[str, Any]) -> dict[str, Any]:
        """Enrich a bare ``/rpc/head`` result with real windowed stats (#2412).

        The chain RPC publishes no ``/api/chains/{id}/stats`` surface, so the
        head-only fallback used to return height alone and every other metric
        defaulted to 0 — reported as "live" data and feeding false alerts.
        This composes the fields the public routes *do* publish: mean block
        interval and TPS from the recent ``/blocks-range`` window, the
        validator count from ``/network-info``, and the configured
        ``block_time_seconds`` target from ``/info``. Fields the RPC cannot
        measure (memory, disk, clients, gas price) stay absent.
        """
        stats: dict[str, Any] = {
            "block_height": head.get("height", 0),
            "chain_id": chain_id,
            "source": "rpc-head",
        }

        # /blocks-range takes start/end heights, not a limit — window the
        # last ~12 blocks back from the head (#2412 verify: `limit` was
        # ignored and the route served genesis blocks 0-10 instead).
        height = int(head.get("height") or 0)
        start = max(0, height - 11)
        blocks_resp = await self._rpc_get_json(
            self._rpc_url(f"/blocks-range?start={start}&end={height}&include_tx=false&chain_id={chain_id}")
        )
        blocks = (blocks_resp or {}).get("blocks") or []
        stamps = []
        total_txs = 0
        for block in blocks:
            try:
                stamps.append(datetime.fromisoformat(str(block.get("timestamp", "")).replace("Z", "+00:00")))
            except ValueError:
                continue
            total_txs += int(block.get("tx_count") or 0)
        stamps.sort()
        if len(stamps) >= 2:
            deltas = [(b - a).total_seconds() for a, b in zip(stamps, stamps[1:], strict=False)]
            deltas = [d for d in deltas if d >= 0]
            if deltas:
                stats["avg_block_time"] = statistics.mean(deltas)
            span = (stamps[-1] - stamps[0]).total_seconds()
            if span > 0:
                stats["tps"] = total_txs / span

        net_resp = await self._rpc_get_json(self._rpc_url("/network-info"))
        validators = (net_resp or {}).get("validators") or []
        if validators:
            stats["active_nodes"] = len(validators)

        info_resp = await self._rpc_get_json(self._rpc_url(f"/info?chain_id={chain_id}"))
        target = ((info_resp or {}).get("genesis_params") or {}).get("block_time_seconds")
        if isinstance(target, (int, float)) and target > 0:
            stats["expected_block_time"] = float(target)

        return stats

    def _rpc_surface_url(self, path: str) -> str:
        """URL for a chain-rpc route on this node's endpoint.

        ``endpoint`` is the node base (``http://host:8202`` or already
        ``…/rpc``/``…/v1``); the rpc router is always mounted at ``/rpc``.
        """
        base = self.config.endpoint.rstrip("/")
        for suffix in ("/rpc", "/v1"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        return f"{base}/rpc{path}"

    async def backup_chain(
        self, chain_id: str, backup_path: str, compress: bool = False, verify: bool = False
    ) -> dict[str, Any]:
        """Backup a chain"""
        if self._client is None:
            raise RuntimeError("Client not initialized")
        # /api/* is the (unbuilt) admin surface; the chain rpc serves the
        # same operation at /rpc/chains/<id>/backup (#4126).
        if _endpoint_has_api_surface(self.config.endpoint):
            url = f"{self.config.endpoint}/api/chains/{chain_id}/backup"
            payload: dict[str, Any] = {"backup_path": backup_path}
        else:
            url = self._rpc_surface_url(f"/chains/{chain_id}/backup")
            payload = {"backup_path": backup_path, "compress": compress, "verify": verify}
        try:
            response = await self._client.post(url, json=payload)
            if response.status_code == 200:
                return response.json()  # type: ignore[no-any-return]
            if response.status_code == 404:
                raise RuntimeError(
                    f"node {self.config.id} does not implement chain backup "
                    f"(POST {url} -> 404); "
                    "use scripts/maintenance/aitbc-backup.sh on the node instead"
                )
            raise RuntimeError(f"Chain backup failed: {response.status_code}")
        except _NODE_ERRORS as e:
            if not self._dev_mocks_enabled:
                logger.error("Chain backup failed for %s on %s: %s", chain_id, self.config.id, e)
                raise
            # Mock backup for development
            backup_info = {
                "chain_id": chain_id,
                "backup_file": f"{backup_path}/{chain_id}_backup.tar.gz",
                "original_size_mb": 100.0,
                "backup_size_mb": 50.0,
                "checksum": "mock_checksum_12345",
            }
            logger.info("Mock backed up chain %s to %s", chain_id, backup_info["backup_file"])
            return backup_info

    async def restore_chain(self, backup_file: str, chain_id: str | None = None, verify: bool = False) -> dict[str, Any]:
        """Restore a chain from backup"""
        if self._client is None:
            raise RuntimeError("Client not initialized")
        if _endpoint_has_api_surface(self.config.endpoint):
            url = f"{self.config.endpoint}/api/chains/restore"
        else:
            url = self._rpc_surface_url("/chains/restore")
        try:
            response = await self._client.post(
                url,
                json={"backup_file": backup_file, "chain_id": chain_id, "verify": verify},
            )
            if response.status_code == 200:
                return response.json()  # type: ignore[no-any-return]
            if response.status_code == 404:
                raise RuntimeError(f"node {self.config.id} does not implement chain restore (POST {url} -> 404)")
            raise RuntimeError(f"Chain restore failed: {response.status_code}")
        except _NODE_ERRORS as e:
            if not self._dev_mocks_enabled:
                logger.error("Chain restore failed on %s: %s", self.config.id, e)
                raise
            # Mock restore for development
            restore_info = {
                "chain_id": chain_id or "RESTORED-MOCK-CHAIN",
                "blocks_restored": 1000,
                "verification_passed": True,
            }
            logger.info("Mock restored chain from %s", backup_file)
            return restore_info

    def _parse_chain_info(self, chain_data: dict[str, Any]) -> ChainInfo:
        """Parse chain data from node response"""
        from datetime import datetime

        from ..models.chain import PrivacyConfig

        return ChainInfo(
            id=chain_data.get("chain_id", chain_data.get("id", "unknown")),
            type=ChainType(chain_data.get("chain_type", chain_data.get("type", "topic"))),
            purpose=chain_data.get("purpose", "unknown"),
            name=chain_data.get("name", "Unnamed Chain"),
            description=chain_data.get("description"),
            status=ChainStatus(chain_data.get("status", "active")),
            created_at=datetime.fromisoformat(chain_data.get("created_at", "2024-01-01T00:00:00")),
            block_height=chain_data.get("block_height", 0),
            size_mb=chain_data.get("size_mb", 0.0),
            node_count=chain_data.get("node_count", 1),
            active_nodes=chain_data.get("active_nodes", 1),
            contract_count=chain_data.get("contract_count", 0),
            client_count=chain_data.get("client_count", 0),
            miner_count=chain_data.get("miner_count", 0),
            agent_count=chain_data.get("agent_count", 0),
            consensus_algorithm=ConsensusAlgorithm(chain_data.get("consensus_algorithm", "pos")),
            block_time=chain_data.get("block_time", 5),
            tps=chain_data.get("tps", 0.0),
            avg_block_time=chain_data.get("avg_block_time", 5.0),
            avg_gas_used=chain_data.get("avg_gas_used", 0),
            growth_rate_mb_per_day=chain_data.get("growth_rate_mb_per_day", 0.0),
            gas_price=chain_data.get("gas_price", 20000000000),
            memory_usage_mb=chain_data.get("memory_usage_mb", 0.0),
            disk_usage_mb=chain_data.get("disk_usage_mb", 0.0),
            privacy=PrivacyConfig(
                visibility=chain_data.get("privacy", {}).get("visibility", "public"),
                access_control=chain_data.get("privacy", {}).get("access_control", "open"),
            ),
        )

    def _get_mock_node_info(self) -> dict[str, Any]:
        """Get mock node information for development"""
        return {
            "node_id": self.config.id,
            "type": "full",
            "status": "active",
            "version": "1.0.0",
            "uptime_days": 30,
            "uptime_hours": 720,
            "hosted_chains": {},
            "cpu_usage": 25.5,
            "memory_usage_mb": 1024.0,
            "disk_usage_mb": 10240.0,
            "network_in_mb": 10.5,
            "network_out_mb": 8.2,
        }

    def _get_mock_chains(self) -> list[ChainInfo]:
        """Get mock chains for development"""
        from datetime import datetime

        from ..models.chain import PrivacyConfig

        return [
            ChainInfo(
                id="AITBC-TOPIC-HEALTHCARE-001",
                type=ChainType.TOPIC,
                purpose="healthcare",
                name="Healthcare AI Chain",
                description="A specialized chain for healthcare AI applications",
                status=ChainStatus.ACTIVE,
                created_at=datetime.now(),
                block_height=1000,
                size_mb=50.5,
                node_count=3,
                active_nodes=3,
                contract_count=5,
                client_count=25,
                miner_count=8,
                agent_count=12,
                consensus_algorithm=ConsensusAlgorithm.POS,
                block_time=3,
                tps=15.5,
                avg_block_time=3.2,
                avg_gas_used=5000000,
                growth_rate_mb_per_day=2.1,
                gas_price=20000000000,
                memory_usage_mb=256.0,
                disk_usage_mb=512.0,
                privacy=PrivacyConfig(visibility="public", access_control="open"),
            ),
            ChainInfo(
                id="AITBC-PRIVATE-COLLAB-001",
                type=ChainType.PRIVATE,
                purpose="collaboration",
                name="Private Research Chain",
                description="A private chain for trusted agent collaboration",
                status=ChainStatus.ACTIVE,
                created_at=datetime.now(),
                block_height=500,
                size_mb=25.2,
                node_count=2,
                active_nodes=2,
                contract_count=3,
                client_count=8,
                miner_count=4,
                agent_count=6,
                consensus_algorithm=ConsensusAlgorithm.POA,
                block_time=5,
                tps=8.0,
                avg_block_time=5.1,
                avg_gas_used=3000000,
                growth_rate_mb_per_day=1.0,
                gas_price=15000000000,
                memory_usage_mb=128.0,
                disk_usage_mb=256.0,
                privacy=PrivacyConfig(visibility="private", access_control="invite_only"),
            ),
        ]

    def _get_mock_chain_stats(self, chain_id: str) -> dict[str, Any]:
        """Get mock chain statistics for development"""
        return {
            "chain_id": chain_id,
            "block_height": 1000,
            "tps": 15.5,
            "avg_block_time": 3.2,
            "gas_price": 20000000000,
            "memory_usage_mb": 256.0,
            "disk_usage_mb": 512.0,
            "active_nodes": 3,
            "client_count": 25,
            "miner_count": 8,
            "agent_count": 12,
            "last_block_time": "2024-03-02T10:00:00Z",
        }


def _probe_urls(endpoint: str) -> list[str]:
    """Liveness-probe candidate URLs for a node endpoint.

    Mirrors the URL mapping ``NodeClient`` already uses: the health route
    (with ``/rpc`` rewritten to ``/health``), the chain ``/rpc/info`` route,
    and the admin ``/api/node/info`` route for api-surface endpoints.
    """
    endpoint = endpoint.rstrip("/")
    health_url = f"{endpoint}/health"
    if "/rpc" in endpoint:
        health_url = endpoint.replace("/rpc", "/health")
    info_base = endpoint[:-4] if endpoint.endswith("/rpc") else endpoint
    api_base = endpoint[:-4] if endpoint.endswith("/api") else endpoint
    urls = [health_url, f"{info_base}/rpc/info", f"{api_base}/api/node/info"]
    # De-duplicate while preserving order (endpoints ending in /rpc or /api
    # collapse two of the candidates onto the same URL).
    seen: set[str] = set()
    deduped: list[str] = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            deduped.append(u)
    return deduped


async def probe_node(node_config: NodeConfig, timeout: float = 3.0) -> bool:
    """True when the node endpoint answers any liveness probe.

    Any HTTP response — even a 4xx — counts as reachable: the point is to
    distinguish a dead/stale endpoint (connection refused, DNS failure,
    timeout) from a live host, not to validate the AITBC API surface. Used
    by ``aitbc node list`` to flag stale multichain-registry entries
    (ANALYTICS-NODECFG-STALE-1, #2219) instead of presenting dead
    endpoints as live nodes.
    """
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for url in _probe_urls(node_config.endpoint):
                try:
                    await client.get(url)
                    return True
                # a malformed endpoint must read as unreachable, not crash `node list`
                except Exception:  # noqa: BLE001
                    continue
    # probe is best-effort liveness, never fatal
    except Exception:  # noqa: BLE001
        return False
    return False


async def probe_nodes(nodes: dict[str, NodeConfig], timeout: float = 3.0) -> dict[str, bool]:
    """Probe every configured node concurrently; ``{node_id: reachable}``."""
    results = await asyncio.gather(*(probe_node(nc, timeout) for nc in nodes.values()))
    return {nid: ok for (nid, _nc), ok in zip(nodes.items(), results, strict=True)}


async def collect_hosted_chains(
    nodes: dict[str, NodeConfig], node_id: str | None = None
) -> tuple[list[tuple[str, ChainInfo]], list[tuple[str, str]], int]:
    """Query ``get_hosted_chains`` on every selected node concurrently.

    Returns ``(chains, failures, answered)``: ``chains`` is
    ``[(node_id, chain), …]`` in config order, ``failures`` is
    ``[(node_id, error), …]`` for nodes that raised, and ``answered``
    counts nodes that responded — an empty chain list still answers.
    Per-node errors are collected, not echoed, so callers decide where
    they surface (#2563).
    """
    chains: list[tuple[str, ChainInfo]] = []
    failures: list[tuple[str, str]] = []
    answered = 0

    async def _one(nid: str, nconfig: NodeConfig) -> tuple[str, list[ChainInfo], str | None]:
        try:
            async with NodeClient(nconfig) as client:
                hosted = await client.get_hosted_chains()
            return nid, hosted, None
        # NodeClient raises bare Exception; collect per-node
        except Exception as e:  # noqa: BLE001
            return nid, [], str(e)

    results = await asyncio.gather(
        *(_one(nid, nconfig) for nid, nconfig in nodes.items() if node_id is None or nid == node_id)
    )
    for nid, hosted, err in results:
        if err is None:
            chains.extend((nid, chain) for chain in hosted)
            answered += 1
        else:
            failures.append((nid, err))
    return chains, failures, answered
