"""
P2P Network Service using Direct TCP connections
Handles decentralized peer-to-peer mesh communication between blockchain nodes

Not currently deployed: no systemd unit runs ``python -m aitbc_chain.p2p_network``.
The ``aitbc-blockchain-p2p`` unit starts ``aitbc_chain.gossip.relay`` (a pure
WebSocket broker) instead, so live transaction and block relay goes through the
gossip WebSocket path and this module's ``new_transaction`` intake only runs in
tests. Keep its admission checks in sync with the live gossip path regardless —
if the TCP mesh is ever re-enabled, its intake must not be weaker than REST.
"""

import asyncio
import json
import os
import time
from collections.abc import Callable
from typing import Any, cast

from aitbc.aitbc_logging import get_logger
from aitbc.async_tasks import create_task_with_logging

from .config import settings
from .mempool import compute_tx_hash
from .network.hub_manager import HubManager
from .network.island_manager import IslandManager
from .network.nat_traversal import NATTraversalService

logger = get_logger("aitbc_chain.p2p_network")
_p2p_service_instance = None


def get_p2p_network() -> Any:
    """Get the global P2P network service instance"""
    return _p2p_service_instance


def set_p2p_network(service: Any) -> None:
    """Set the global P2P network service instance"""
    global _p2p_service_instance
    _p2p_service_instance = service


class P2PNetworkService:
    def __init__(
        self,
        host: str,
        port: int,
        node_id: str,
        peers: str = "",
        stun_servers: list[str] | None = None,
        island_id: str = "",
        island_name: str = "default",
        is_hub: bool = False,
        island_chain_id: str = "",
        chain_id: str = "",
    ) -> None:
        self.host = host
        self.port = port
        self.node_id = node_id
        self.chain_id = chain_id or island_chain_id or os.getenv("CHAIN_ID", "")
        self.island_id = island_id
        self.island_name = island_name
        self.is_hub = is_hub
        self.island_chain_id = island_chain_id or f"ait-{island_id[:8]}" if island_id else ""
        self.initial_peers = []
        if peers:
            for p in peers.split(","):
                p = p.strip()
                if p:
                    parts = p.split(":")
                    if len(parts) == 2:
                        self.initial_peers.append((parts[0], int(parts[1])))
        self._server: Any = None
        self._stop_event = asyncio.Event()
        self.active_connections: dict[str, asyncio.StreamWriter] = {}
        self.connected_endpoints: set[tuple[str, int]] = set()
        # peer_id -> claimed island_id, recorded at handshake so
        # _close_stream can undo island_manager.add_island_peer (#3877).
        self._peer_islands: dict[str, str] = {}
        # #1630: inbound connections still in handshake hold an FD but are not
        # yet in active_connections — count them per source IP so a pre-auth
        # flood cannot bypass the per-IP/total caps.
        self._pending_inbound_by_ip: dict[str, int] = {}
        self.public_endpoint: tuple[str, int] | None = None
        self.nat_traversal: NATTraversalService | None = None
        if stun_servers:
            self.nat_traversal = NATTraversalService(stun_servers)
        self.island_manager: IslandManager | None = None
        self.hub_manager: HubManager | None = None
        self._background_tasks: list[asyncio.Task[Any]] = []
        # v0.6.2: Protocol versioning — track peers operating in legacy mode
        self._protocol_version: int = settings.gossip_protocol_version
        self._legacy_peers: set[str] = set()  # peer_ids with protocol_version < 2
        self._join_response: dict[str, dict[str, Any]] = {}
        self._gpu_provider_responses: dict[str, dict[str, Any]] = {}
        # v0.6.2: Peer capability exchange — callback invoked when a peer connects
        # with (peer_id, rpc_url, block_range). Set by the sync layer to register
        # peers with the PeerCapabilityTracker. Optional; if None, capability
        # exchange still works but peers are not registered with the tracker.
        self._peer_capability_callback: Callable[..., None] | None = None
        # #3859: counterpart of the capability callback — invoked when a peer's
        # stream ends so the sync layer can drop the peer's capability entry.
        self._peer_disconnect_callback: Callable[..., None] | None = None

    def set_peer_capability_callback(self, callback: Callable[..., None]) -> None:
        """Set callback called when a peer's capability is discovered.

        Args:
            callback: Called with (peer_id, rpc_url, block_range, *, chain_id, has_state) when a peer connects.
        """
        self._peer_capability_callback = callback

    def set_peer_disconnect_callback(self, callback: Callable[..., None]) -> None:
        """Set callback called when a peer's stream disconnects.

        Args:
            callback: Called with (peer_id, *, chain_id) when a peer's
                connection closes.
        """
        self._peer_disconnect_callback = callback

    async def start(self) -> None:
        """Start P2P network service"""
        logger.info("Starting P2P network mesh service on %s:%s", self.host, self.port)
        logger.info("Node ID: %s", self.node_id)
        logger.info("Island ID: %s", self.island_id)
        logger.info("Island Name: %s", self.island_name)
        logger.info("Is Hub: %s", self.is_hub)
        logger.info("Chain ID: %s", self.chain_id)
        if self.island_id:
            self.island_manager = IslandManager(
                self.node_id,
                self.island_id,
                self.island_chain_id or f"ait-{self.island_id[:8]}",
                is_hub=self.is_hub,
                role=settings.blockchain_mode,
            )
            logger.info("Initialized island manager")
        if self.is_hub:
            self.hub_manager = HubManager(
                self.node_id, self.host, self.port, self.island_id, self.island_name, settings.redis_url
            )
            await self.hub_manager.register_as_hub(
                self.public_endpoint[0] if self.public_endpoint else None,
                self.public_endpoint[1] if self.public_endpoint else None,
            )
            logger.info("Initialized hub manager")
        if self.nat_traversal:
            logger.info("Attempting STUN discovery for public endpoint...")
            try:
                await self.nat_traversal.discover_endpoint()
                self.public_endpoint = self.nat_traversal.get_public_endpoint()
                if self.public_endpoint:
                    logger.info("Discovered public endpoint: %s:%s", self.public_endpoint[0], self.public_endpoint[1])
                else:
                    logger.warning("STUN discovery failed, will use local address")
            # STUN discovery is non-fatal at startup
            except Exception as e:  # noqa: BLE001
                logger.error("STUN discovery error: %s", e)
        self._server = await asyncio.start_server(self._handle_inbound_connection, self.host, self.port)
        logger.info("P2P service listening on %s:%s", self.host, self.port)
        dial_task = create_task_with_logging(self._dial_peers_loop(), name="p2p_dial_peers_loop")
        self._background_tasks.append(dial_task)
        ping_task = create_task_with_logging(self._ping_peers_loop(), name="p2p_ping_peers_loop")
        self._background_tasks.append(ping_task)
        mempool_task = create_task_with_logging(self._mempool_sync_loop(), name="p2p_mempool_sync_loop")
        self._background_tasks.append(mempool_task)
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()

    async def stop(self) -> None:
        """Stop P2P network service"""
        logger.info("Stopping P2P network service")
        for task in self._background_tasks:
            task.cancel()
        for writer in self.active_connections.values():
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
            try:
                await writer.wait_closed()
            # connection teardown
            # intentional silent cleanup
            except Exception as e:  # noqa: BLE001,S110
                logger.debug("p2p writer close failed: %s", type(e).__name__)
        self.active_connections.clear()
        self.connected_endpoints.clear()
        self._peer_islands.clear()
        if self._server:
            # asyncio.Server.close() is synchronous
            self._server.close()  # ratchet: unawaited-async
            await self._server.wait_closed()

    @staticmethod
    def _encode_message(message: dict[str, Any]) -> bytes:
        """Serialize *message* once for fan-out (#3875).

        gzip+base64 encoding is the expensive part of a broadcast; every
        peer receives identical bytes, so encode a single time and write
        the same payload to each writer.
        """
        from .network.compression import encode_payload

        return (encode_payload(message)).encode() + b"\n"

    async def _send_message(self, writer: asyncio.StreamWriter, message: dict[str, Any]) -> None:
        """Serialize and send a newline-delimited JSON message (compressed when enabled)."""
        await self._send_encoded(writer, self._encode_message(message))

    @staticmethod
    async def _send_encoded(writer: asyncio.StreamWriter, payload: bytes) -> None:
        """Write an already-encoded payload line and drain."""
        writer.write(payload)
        await writer.drain()

    async def broadcast_to_peers(self, message: dict[str, Any]) -> None:
        """Broadcast a message to all connected peers"""
        payload = self._encode_message(message)
        writers = list(self.active_connections.values())
        for writer in writers:
            try:
                await self._send_encoded(writer, payload)
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
                logger.debug("Failed to broadcast to peer: %s", e)

    async def _ping_peers_loop(self) -> None:
        """Periodically ping active peers to keep connections healthy"""
        while not self._stop_event.is_set():
            try:
                writers = list(self.active_connections.items())
                # Same ping for every peer — encode once per tick (#3875).
                payload = self._encode_message({"type": "ping", "node_id": self.node_id})
                for peer_id, writer in writers:
                    try:
                        await self._send_encoded(writer, payload)
                    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
                        logger.debug("Failed to ping %s: %s", peer_id, e)
            # ping loop must survive any per-tick failure
            except Exception as e:  # noqa: BLE001
                logger.error("Error in ping loop: %s", e)
            await asyncio.sleep(10)

    def _collect_unseen_mempool_txs(self, mempool: Any) -> list[Any]:
        """Pending tx contents not yet seen by ``self.seen_txs`` (marks them seen)."""
        # Same bound as the inbound relay path (#3877): without it the
        # outbound dedup set grows forever since _mempool_sync_loop adds a
        # (chain_id, tx_hash) entry for every pending tx every second.
        if len(getattr(self, "seen_txs", ())) >= 200_000:
            self.seen_txs.clear()
        txs_to_broadcast = []
        if hasattr(mempool, "_transactions"):
            with mempool._lock:
                for chain_id, chain_transactions in mempool._transactions.items():
                    for tx_hash, pending_tx in chain_transactions.items():
                        seen_key = (chain_id, tx_hash)
                        if seen_key not in self.seen_txs:
                            self.seen_txs.add(seen_key)
                            txs_to_broadcast.append(pending_tx.content)
        elif hasattr(mempool, "_conn"):
            with mempool._lock:
                cursor = mempool._conn.execute("SELECT chain_id, tx_hash, content FROM mempool")
                for row in cursor.fetchall():
                    chain_id = row[0]
                    tx_hash = row[1]
                    seen_key = (chain_id, tx_hash)
                    if seen_key not in self.seen_txs:
                        self.seen_txs.add(seen_key)
                        import json

                        txs_to_broadcast.append(json.loads(row[2]))
        return txs_to_broadcast

    async def _broadcast_mempool_txs(self, txs_to_broadcast: list[Any]) -> None:
        for tx in txs_to_broadcast:
            msg = {"type": "new_transaction", "tx": tx}
            # Encode once per tx, reuse the bytes across peers (#3875).
            payload = self._encode_message(msg)
            writers = list(self.active_connections.values())
            for writer in writers:
                try:
                    await self._send_encoded(writer, payload)
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
                    logger.debug("Failed to broadcast mempool tx to peer: %s", e)

    async def _mempool_sync_loop(self) -> None:
        """Periodically check local mempool and broadcast new transactions to peers"""
        self.seen_txs: set[tuple[str, str]] = set()
        while not self._stop_event.is_set():
            try:
                from .mempool import get_mempool as get_mempool_instance

                mempool = get_mempool_instance()
                txs_to_broadcast = self._collect_unseen_mempool_txs(mempool)
                logger.debug("Mempool sync loop iteration. txs_to_broadcast: %s", len(txs_to_broadcast))
                await self._broadcast_mempool_txs(txs_to_broadcast)
            # mempool backend is pluggable; loop must survive per-tick failures
            except Exception as e:  # noqa: BLE001
                logger.error("Error in mempool sync loop: %s", e)
            await asyncio.sleep(1)

    async def _dial_peers_loop(self) -> None:
        """Background loop to continually try connecting to disconnected initial peers"""
        while not self._stop_event.is_set():
            for host, port in self.initial_peers:
                endpoint = (host, port)
                if endpoint in self.connected_endpoints:
                    continue
                already_connected_ip = False
                logger.debug("Checking if already connected to %s, active connections: %s", host, len(self.active_connections))
                for node_id, writer in self.active_connections.items():
                    peer_ip = writer.get_extra_info("peername")[0]
                    logger.debug("Checking peer %s with IP %s against host %s", node_id, peer_ip, host)
                    if peer_ip == host:
                        already_connected_ip = True
                        logger.debug("Match: peer_ip == host (%s == %s)", peer_ip, host)
                        break
                    try:
                        import socket

                        host_ip = socket.gethostbyname(host)
                        if peer_ip == host_ip:
                            already_connected_ip = True
                            logger.debug("Match: resolved %s to %s, matches peer_ip %s", host, host_ip, peer_ip)
                            break
                    except socket.gaierror:
                        logger.debug("Could not resolve hostname %s, skipping IP comparison", host)
                        pass
                if already_connected_ip:
                    self.connected_endpoints.add(endpoint)
                    continue
                create_task_with_logging(self._dial_peer(host, port), name=f"dial_peer_{host}:{port}")
            await asyncio.sleep(10)

    async def _dial_peer(self, host: str, port: int) -> None:
        """Attempt to establish an outbound TCP connection to a peer"""
        endpoint = (host, port)
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await asyncio.open_connection(host, port)
            logger.info("Successfully dialed outbound peer at %s:%s", host, port)
            self.connected_endpoints.add(endpoint)
            handshake = {
                "type": "handshake",
                "node_id": self.node_id,
                "listen_port": self.port,
                "chain_id": self.chain_id,
                "island_id": self.island_id,
                "island_name": self.island_name,
                "is_hub": self.is_hub,
                "island_chain_id": self.island_chain_id,
                "public_address": self.public_endpoint[0] if self.public_endpoint else None,
                "public_port": self.public_endpoint[1] if self.public_endpoint else None,
                "protocol_version": self._protocol_version,
                "block_height": self._get_block_height(),
                "block_range": [0, self._get_block_height()],  # [min_height, max_height]
            }
            await self._send_message(writer, handshake)
            await self._listen_to_stream(reader, writer, endpoint, outbound=True)
        except ConnectionRefusedError:
            logger.debug("Peer %s:%s refused connection (offline?)", host, port)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
            # #3877: a failed handshake send used to leave the endpoint in
            # connected_endpoints (peer skipped forever) AND leak the open
            # writer FD. Discard + close on any post-connect failure.
            self.connected_endpoints.discard(endpoint)
            if writer is not None:
                # StreamWriter.close/Event.set are synchronous
                writer.close()  # ratchet: unawaited-async
                try:
                    await writer.wait_closed()
                # connection teardown
                # intentional silent cleanup
                except Exception as close_err:  # noqa: BLE001,S110
                    logger.debug("dial peer writer close failed: %s", type(close_err).__name__)
            logger.debug("Failed to dial peer %s:%s: %s", host, port, e)

    def _prune_peer_session_state(self, peer_id: str | None) -> None:
        """Drop per-peer mesh bookkeeping when a stream ends (#1589)."""
        if not peer_id:
            return
        self._join_response.pop(peer_id, None)
        self._gpu_provider_responses.pop(peer_id, None)
        self._legacy_peers.discard(peer_id)

    def _inbound_capacity_ok(self, ip: str) -> bool:
        """Enforce total + per-source-IP inbound caps (#1630 / #1589 audit).

        Counts established peers (active_connections writers) plus
        handshakes still in flight (``_pending_inbound_by_ip``) so neither a
        completed-mesh flood nor a pre-auth handshake flood can exhaust FDs.
        """
        total = len(self.active_connections) + sum(self._pending_inbound_by_ip.values())
        if total >= settings.p2p_max_connections:
            return False
        if ip:
            established = 0
            for writer in self.active_connections.values():
                try:
                    peer = writer.get_extra_info("peername")
                # peername probe failure treats peer as unknown
                except Exception as e:  # noqa: BLE001
                    logger.debug("peername probe failed: %s", type(e).__name__)
                    peer = None
                if peer and peer[0] == ip:
                    established += 1
            if established + self._pending_inbound_by_ip.get(ip, 0) >= settings.p2p_max_connections_per_ip:
                return False
        return True

    async def _handle_inbound_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Handle incoming P2P TCP connections from other nodes"""
        addr = writer.get_extra_info("peername")
        ip = addr[0] if addr else ""
        if not self._inbound_capacity_ok(ip):
            logger.warning("Refusing inbound P2P connection from %s: connection cap reached", addr)
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
            return
        self._pending_inbound_by_ip[ip] = self._pending_inbound_by_ip.get(ip, 0) + 1
        try:
            await self._handle_inbound_connection_inner(reader, writer, addr)
        finally:
            remaining = self._pending_inbound_by_ip.get(ip, 1) - 1
            if remaining > 0:
                self._pending_inbound_by_ip[ip] = remaining
            else:
                self._pending_inbound_by_ip.pop(ip, None)

    async def _read_inbound_handshake_message(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, addr: Any
    ) -> dict[str, Any] | None:
        """Read + decode the peer's first line; returns the handshake message
        or None when the connection was already closed."""
        data = await asyncio.wait_for(reader.readline(), timeout=5.0)
        if not data:
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
            return None
        raw_data = data.decode()
        if not raw_data.strip():
            logger.warning("Received empty data from %s. Closing connection.", addr)
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
            return None
        try:
            from .network.compression import decode_payload

            message = decode_payload(raw_data)
        except json.JSONDecodeError as e:
            logger.warning("Received invalid JSON from %s: %s. Error: %s", addr, repr(raw_data[:100]), e)
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
            return None
        except ValueError as e:
            logger.warning("Refused payload from %s: %s. Closing connection.", addr, e)
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
            return None
        if message.get("type") != "handshake":
            logger.warning("Peer %s did not handshake first. Dropping.", addr)
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
            return None
        return cast(dict[str, Any], message)

    def _parse_inbound_handshake(
        self, message: dict[str, Any], addr: Any, writer: asyncio.StreamWriter
    ) -> dict[str, Any] | None:
        """Extract + validate handshake fields; returns the peer record or
        None when the peer was rejected (connection closed)."""
        peer_node_id = message.get("node_id")
        peer_listen_port = message.get("listen_port", 7070)
        peer_island_id = message.get("island_id", "")
        peer_is_hub = message.get("is_hub", False)
        peer_chain_id = message.get("chain_id", "")
        peer_public_address = message.get("public_address")
        peer_public_port = message.get("public_port")
        peer_protocol_version = message.get("protocol_version", 1)  # default to v1 (legacy)
        peer_block_height = message.get("block_height", 0)
        peer_block_range = message.get("block_range", [0, peer_block_height])
        if not peer_node_id or peer_node_id == self.node_id:
            logger.warning("Peer %s provided invalid or self node_id: %s", addr, peer_node_id)
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
            return None
        if peer_chain_id and self.chain_id and (peer_chain_id != self.chain_id):
            logger.warning("Peer %s chain_id mismatch: %s != %s. Rejecting connection.", addr, peer_chain_id, self.chain_id)
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
            return None
        if (
            peer_island_id
            and self.island_id
            and (peer_island_id != self.island_id)
            and (not peer_is_hub)
            and (not self.is_hub)
        ):
            logger.warning(
                "Peer %s island_id mismatch: %s != %s. Rejecting connection (neither is hub).",
                addr,
                peer_island_id,
                self.island_id,
            )
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
            return None
        logger.info("Peer %s from island %s (hub: %s)", peer_node_id, peer_island_id, peer_is_hub)
        if peer_public_address and peer_public_port:
            logger.info("Peer %s public endpoint: %s:%s", peer_node_id, peer_public_address, peer_public_port)
        logger.info("Handshake accepted from node %s at %s", peer_node_id, addr)
        return {
            "node_id": peer_node_id,
            "listen_port": peer_listen_port,
            "island_id": peer_island_id,
            "is_hub": peer_is_hub,
            "chain_id": peer_chain_id,
            "public_address": peer_public_address,
            "public_port": peer_public_port,
            "protocol_version": peer_protocol_version,
            "block_height": peer_block_height,
            "block_range": peer_block_range,
        }

    async def _register_inbound_peer(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        addr: Any,
        peer: dict[str, Any],
    ) -> None:
        """Register an accepted inbound peer and run its stream loop."""
        peer_node_id = peer["node_id"]
        peer_listen_port = peer["listen_port"]
        peer_island_id = peer["island_id"]
        peer_is_hub = peer["is_hub"]
        peer_chain_id = peer["chain_id"]
        peer_public_address = peer["public_address"]
        peer_public_port = peer["public_port"]
        peer_protocol_version = peer["protocol_version"]
        peer_block_height = peer["block_height"]
        peer_block_range = peer["block_range"]
        if peer_block_height > 0:
            logger.debug("Peer %s block_height=%s", peer_node_id, peer_block_height)
        if peer_node_id in self.active_connections:
            logger.info("Already connected to node %s. Dropping duplicate inbound.", peer_node_id)
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
            return
        # v0.6.2: Track legacy peers (protocol_version < 2). Added only
        # after the duplicate check so rejected peers cannot mint
        # _legacy_peers entries (#3877).
        if peer_protocol_version < self._protocol_version:
            self._legacy_peers.add(peer_node_id)
            logger.info(
                "Peer %s using legacy protocol v%s (local v%s) — batching/prioritization disabled",
                peer_node_id,
                peer_protocol_version,
                self._protocol_version,
            )
        self.active_connections[peer_node_id] = writer
        remote_ip = addr[0]
        endpoint = (remote_ip, peer_listen_port)
        self.connected_endpoints.add(endpoint)
        try:
            # v0.6.2: Register peer capability with the sync layer (if callback set)
            if self._peer_capability_callback and peer_block_height > 0:
                peer_address = peer_public_address or remote_ip
                peer_port = peer_public_port or peer_listen_port
                rpc_port = peer_port + getattr(settings, "p2p_to_rpc_port_offset", 2)
                peer_rpc_url = f"http://{peer_address}:{rpc_port}"
                self._peer_capability_callback(
                    peer_node_id,
                    peer_rpc_url,
                    tuple(peer_block_range),
                    chain_id=peer_chain_id or self.chain_id,
                    has_state=True,
                )
            if self.island_manager and peer_island_id:
                self._peer_islands[peer_node_id] = peer_island_id
                self.island_manager.add_island_peer(peer_island_id, peer_node_id)
            if self.hub_manager:
                from .network.hub_manager import PeerInfo

                self.hub_manager.register_peer(
                    PeerInfo(
                        node_id=peer_node_id,
                        address=remote_ip,
                        port=peer_listen_port,
                        island_id=peer_island_id,
                        is_hub=peer_is_hub,
                        public_address=peer_public_address,
                        public_port=peer_public_port,
                        # Wall clock: HubManager cleanup compares against
                        # time.time() — a monotonic stamp here made every
                        # peer look instantly stale (#3877).
                        last_seen=time.time(),
                    )
                )
            reply_handshake = {
                "type": "handshake",
                "node_id": self.node_id,
                "listen_port": self.port,
                "chain_id": self.chain_id,
                "island_id": self.island_id,
                "island_name": self.island_name,
                "is_hub": self.is_hub,
                "island_chain_id": self.island_chain_id,
                "public_address": self.public_endpoint[0] if self.public_endpoint else None,
                "public_port": self.public_endpoint[1] if self.public_endpoint else None,
                "protocol_version": self._protocol_version,
                "block_height": self._get_block_height(),
                "block_range": [0, self._get_block_height()],  # [min_height, max_height]
            }
            await self._send_message(writer, reply_handshake)
        except Exception:
            # Roll back the half-registered peer: the caller's error path
            # only closes the writer, so without this the dead slot keeps
            # squatting peer_node_id and counting against the inbound
            # caps (AUDIT-BN-P2P-INBOUND-FAILED-HANDSHAKE-LEAKS-SLOT-1).
            self.active_connections.pop(peer_node_id, None)
            self.connected_endpoints.discard(endpoint)
            self._peer_islands.pop(peer_node_id, None)
            self._prune_peer_session_state(peer_node_id)
            if self.island_manager and peer_island_id:
                self.island_manager.remove_island_peer(peer_island_id, peer_node_id)
            if self.hub_manager:
                self.hub_manager.unregister_peer(peer_node_id)
            raise
        await self._listen_to_stream(reader, writer, endpoint, outbound=False, peer_id=peer_node_id)

    async def _handle_inbound_connection_inner(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, addr: Any
    ) -> None:
        logger.info("Incoming P2P connection from %s", addr)
        try:
            message = await self._read_inbound_handshake_message(reader, writer, addr)
            if message is None:
                return
            peer = self._parse_inbound_handshake(message, addr, writer)
            if peer is None:
                return
            await self._register_inbound_peer(reader, writer, addr, peer)
        except TimeoutError:
            logger.warning("Timeout waiting for handshake from %s", addr)
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error("Error handling inbound connection from %s: %s", addr, e)
            # StreamWriter.close/Event.set are synchronous
            writer.close()  # ratchet: unawaited-async

    async def _complete_outbound_handshake(
        self,
        message: dict[str, Any],
        writer: asyncio.StreamWriter,
        addr: tuple[str, int],
    ) -> str | None:
        """Validate + register an outbound handshake reply.

        Returns the peer node_id on success, or None when the stream must
        close (invalid reply, chain mismatch, or duplicate connection).
        """
        peer_id = cast(str, message.get("node_id"))
        peer_island_id = message.get("island_id", "")
        peer_is_hub = message.get("is_hub", False)
        peer_chain_id = message.get("chain_id", "")
        peer_protocol_version = message.get("protocol_version", 1)
        peer_block_height = message.get("block_height", 0)
        peer_block_range = message.get("block_range", [0, peer_block_height])
        if not peer_id or peer_id == self.node_id:
            logger.warning("Invalid handshake reply from %s. Closing.", addr)
            return None
        if peer_chain_id and self.chain_id and (peer_chain_id != self.chain_id):
            logger.warning(
                "Peer %s chain_id mismatch: %s != %s. Closing connection.",
                addr,
                peer_chain_id,
                self.chain_id,
            )
            return None
        if peer_id in self.active_connections:
            logger.info("Already connected to node %s. Closing duplicate outbound.", peer_id)
            return None
        # v0.6.2: Track legacy peers — only after every early-return above
        # so rejected replies cannot mint _legacy_peers entries (#3877).
        if peer_protocol_version < self._protocol_version:
            self._legacy_peers.add(peer_id)
            logger.info(
                "Peer %s using legacy protocol v%s — batching/prioritization disabled",
                peer_id,
                peer_protocol_version,
            )
        self.active_connections[peer_id] = writer
        self._register_outbound_peer(
            peer_id, message, addr, peer_island_id, peer_is_hub, peer_chain_id, peer_block_height, peer_block_range
        )
        logger.info("Outbound handshake complete. Connected to node %s (island: %s)", peer_id, peer_island_id)
        return peer_id

    def _register_outbound_peer(
        self,
        peer_id: str,
        message: dict[str, Any],
        addr: tuple[str, int],
        peer_island_id: str,
        peer_is_hub: bool,
        peer_chain_id: str,
        peer_block_height: int,
        peer_block_range: Any,
    ) -> None:
        """Capability callback + island/hub bookkeeping for a completed
        outbound handshake."""
        # v0.6.2: Register peer capability with the sync layer (if callback set)
        if self._peer_capability_callback and peer_block_height > 0:
            peer_public_address = message.get("public_address")
            peer_public_port = message.get("public_port")
            peer_listen_port = message.get("listen_port", addr[1])
            peer_address = peer_public_address or addr[0]
            peer_port = peer_public_port or peer_listen_port
            rpc_port = peer_port + getattr(settings, "p2p_to_rpc_port_offset", 2)
            peer_rpc_url = f"http://{peer_address}:{rpc_port}"
            self._peer_capability_callback(
                peer_id,
                peer_rpc_url,
                tuple(peer_block_range),
                chain_id=peer_chain_id or self.chain_id,
                has_state=True,
            )
        if self.island_manager and peer_island_id:
            self._peer_islands[peer_id] = peer_island_id
            self.island_manager.add_island_peer(peer_island_id, peer_id)
        if self.hub_manager:
            from .network.hub_manager import PeerInfo

            self.hub_manager.register_peer(
                PeerInfo(
                    node_id=peer_id,
                    address=addr[0],
                    port=addr[1],
                    island_id=peer_island_id,
                    is_hub=peer_is_hub,
                    public_address=message.get("public_address"),
                    public_port=message.get("public_port"),
                    # Wall clock to match HubManager cleanup (#3877).
                    last_seen=time.time(),
                )
            )

    async def _handle_join_request_message(
        self, message: dict[str, Any], writer: asyncio.StreamWriter, peer_id: str | None
    ) -> None:
        if self.hub_manager:
            logger.info("Received join_request from %s", peer_id)
            response = await self.hub_manager.handle_join_request(message)
            if response:
                await self._send_message(writer, response)
        else:
            logger.warning("Received join_request but not a hub, ignoring")

    async def _answer_gpu_provider_query(self, writer: asyncio.StreamWriter, peer_id: str | None) -> None:
        logger.info("Received gpu_provider_query from %s", peer_id)
        gpu_response = {
            "type": "gpu_provider_response",
            "node_id": self.node_id,
            "gpu_available": self._get_gpu_count(),
            "gpu_specs": self._get_gpu_specs(),
        }
        await self._send_message(writer, gpu_response)

    async def _relay_p2p_transaction(self, tx_data: dict[str, Any], writer: asyncio.StreamWriter, peer_id: str | None) -> None:
        """Normalize, admit and forward a relayed ``new_transaction`` message."""
        from .rpc.utils import normalize_transaction_data

        chain_id = tx_data.get("chain_id", settings.chain_id)
        tx_data = normalize_transaction_data(tx_data, chain_id)
        tx_hash = compute_tx_hash(tx_data)
        if not hasattr(self, "seen_txs"):
            self.seen_txs = set()
        # The dedup cache only saves a mempool lookup —
        # mempool.add dedups on tx_hash anyway — so a
        # bounded clear is enough to keep it finite.
        if len(self.seen_txs) >= 200_000:
            self.seen_txs.clear()
        seen_key = (chain_id, tx_hash)
        if seen_key in self.seen_txs:
            return
        # The same account-level admission rules as
        # REST/gossip: supported chain, funded
        # sender, nonce inside the lookahead window.
        from .mempool import get_mempool as get_mempool_instance
        from .rpc.transactions import _validate_transaction_admission

        mempool = get_mempool_instance()

        def _validate_and_admit() -> None:
            _validate_transaction_admission(tx_data, mempool, tx_hash=tx_hash)
            # The hash was computed once above for the seen-key; hand it to
            # the pool so admission does not serialize+sha256 the body a
            # second time (#3875).
            mempool.add(tx_data, chain_id=chain_id, tx_hash=tx_hash)

        # #5001 (DRILL2-LOAD-STALL-1): same offload as the gossip intake —
        # admission writes the sqlite mempool store and a busy-wait here
        # would freeze the loop thread for the whole busy-timeout. The TCP
        # mesh is dormant in the fleet, but the defect shape is identical
        # and the path wakes the moment the transport is enabled.
        await asyncio.to_thread(_validate_and_admit)
        logger.info("Received new P2P transaction: %s", tx_hash)
        # Mark seen only after a successful add: a
        # transient rejection (e.g. mempool full)
        # stays retryable on the next relay.
        self.seen_txs.add(seen_key)
        forward_msg = {"type": "new_transaction", "tx": tx_data}
        # Encode once, reuse the bytes for every peer (#3875).
        payload = self._encode_message(forward_msg)
        writers = list(self.active_connections.values())
        for w in writers:
            if w != writer:
                try:
                    await self._send_encoded(w, payload)
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
                    logger.debug("Failed to relay transaction to peer: %s", e)

    async def _handle_p2p_new_transaction(
        self, message: dict[str, Any], writer: asyncio.StreamWriter, peer_id: str | None
    ) -> None:
        tx_data = message.get("tx")
        if not tx_data:
            return
        try:
            # This transport is unauthenticated: apply the
            # same signature policy as REST/gossip mempool
            # ingest before admitting or forwarding.
            from .rpc.utils import gossip_transaction_drop_reason

            drop_reason = gossip_transaction_drop_reason(tx_data)
            if drop_reason is not None:
                logger.warning(
                    "Dropped P2P transaction from %s: %s (sender=%s)",
                    peer_id,
                    drop_reason,
                    tx_data.get("from") if isinstance(tx_data, dict) else None,
                )
                return
            await self._relay_p2p_transaction(tx_data, writer, peer_id)
        except ValueError as e:
            logger.debug("P2P tx rejected: %s", e)
        # mempool.add backend is pluggable; isolate per-tx failures
        except Exception as e:  # noqa: BLE001
            logger.error("P2P tx handling error: %s", e)

    @staticmethod
    def _store_peer_message(store: dict[str, Any], peer_id: str | None, message: dict[str, Any], label: str) -> None:
        logger.info("Received %s from %s", label, peer_id)
        if peer_id:
            store[peer_id] = message

    def _consume_stream_token(
        self,
        peer_id: str | None,
        addr: tuple[str, int],
        rate: float,
        msg_tokens: float,
        msg_last: float,
    ) -> tuple[float, float, bool]:
        """Token-bucket rate limit (#1631). Returns (tokens, last, allowed)."""
        now = asyncio.get_running_loop().time()
        msg_tokens = min(rate, msg_tokens + (now - msg_last) * rate)
        msg_last = now
        msg_tokens -= 1.0
        if msg_tokens < 0:
            logger.warning("Peer %s exceeded %.1f msg/s rate limit; closing stream", peer_id or addr, rate)
            return msg_tokens, msg_last, False
        return msg_tokens, msg_last, True

    async def _process_stream_frame(
        self,
        data: bytes,
        writer: asyncio.StreamWriter,
        addr: tuple[str, int],
        outbound: bool,
        peer_id: str | None,
    ) -> tuple[str | None, bool]:
        """Decode + dispatch one stream frame.

        Returns ``(peer_id, stop_stream)`` — ``stop_stream`` is True when the
        peer must be dropped (bad payload, refused handshake reply, or a
        ValueError from dispatch).
        """
        try:
            from .network.compression import decode_payload

            message = decode_payload(data.decode().strip())
        except json.JSONDecodeError:
            logger.warning("Invalid JSON received from %s", addr)
            return peer_id, False
        except ValueError as e:
            logger.warning("Refused payload from %s: %s. Closing stream.", addr, e)
            return peer_id, True
        msg_type = message.get("type")
        if outbound and peer_id is None:
            if msg_type == "handshake":
                peer_id = await self._complete_outbound_handshake(message, writer, addr)
                return peer_id, peer_id is None
            logger.warning("Expected handshake reply from %s, got %s", addr, msg_type)
            return peer_id, True
        try:
            await self._handle_stream_message(message, msg_type, writer, peer_id)
        except ValueError as e:
            logger.warning("Refused payload from %s: %s. Closing stream.", addr, e)
            return peer_id, True
        return peer_id, False

    async def _close_stream(
        self,
        writer: asyncio.StreamWriter,
        peer_id: str | None,
        addr: tuple[str, int],
        endpoint: tuple[str, int],
    ) -> None:
        """Tear down a stream: deregister the peer and close the writer."""
        logger.info("Connection closed to %s", peer_id or addr)
        if peer_id and peer_id in self.active_connections:
            del self.active_connections[peer_id]
        # #3877: HubManager.start() is never invoked, so its cleanup loops
        # are dead code — disconnect is the only reliable teardown. Undo
        # the handshake-time registrations or peer_registry /
        # island_peers grow forever with attacker-claimed ids.
        peer_island_id = self._peer_islands.pop(peer_id, None) if peer_id else None
        self._prune_peer_session_state(peer_id)
        if peer_id and self.island_manager and peer_island_id:
            self.island_manager.remove_island_peer(peer_island_id, peer_id)
        if peer_id and self.hub_manager:
            self.hub_manager.unregister_peer(peer_id)
        if self._peer_disconnect_callback and peer_id:
            try:
                self._peer_disconnect_callback(peer_id, chain_id=self.chain_id or None)
            # teardown hook must not break stream close
            except Exception as e:  # noqa: BLE001
                logger.debug("peer disconnect callback failed: %s", type(e).__name__)
        if endpoint in self.connected_endpoints:
            self.connected_endpoints.remove(endpoint)
        # StreamWriter.close/Event.set are synchronous
        writer.close()  # ratchet: unawaited-async
        try:
            await writer.wait_closed()
        # connection teardown
        # intentional silent cleanup
        except Exception as e:  # noqa: BLE001,S110
            logger.debug("p2p writer close failed: %s", type(e).__name__)

    async def _handle_stream_message(
        self,
        message: dict[str, Any],
        msg_type: Any,
        writer: asyncio.StreamWriter,
        peer_id: str | None,
    ) -> None:
        """Dispatch one decoded stream message by type."""
        if msg_type == "ping":
            logger.debug("Received ping from %s", peer_id)
            await self._send_message(writer, {"type": "pong", "node_id": self.node_id})
        elif msg_type == "pong":
            logger.debug("Received pong from %s", peer_id)
        elif msg_type == "handshake":
            pass
        elif msg_type == "join_request":
            await self._handle_join_request_message(message, writer, peer_id)
        elif msg_type == "join_response":
            self._store_peer_message(self._join_response, peer_id, message, "join_response")
        elif msg_type == "gpu_provider_query":
            await self._answer_gpu_provider_query(writer, peer_id)
        elif msg_type == "gpu_provider_response":
            self._store_peer_message(self._gpu_provider_responses, peer_id, message, "gpu_provider_response")
        elif msg_type == "new_transaction":
            await self._handle_p2p_new_transaction(message, writer, peer_id)
        else:
            logger.info("Received %s from %s: %s", msg_type, peer_id, message)

    async def _listen_to_stream(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        endpoint: tuple[str, int],
        outbound: bool,
        peer_id: str | None = None,
    ) -> None:
        """Read loop for an established TCP stream (both inbound and outbound)"""
        addr = endpoint
        # #1631: bound the read loop. A peer that stops sending must not hold
        # its active_connections slot forever — peers ping every ~10s, so a
        # silence longer than the timeout means dead. And well-formed spam is
        # still spam: a simple token bucket caps messages/second per peer.
        read_timeout = settings.p2p_stream_read_timeout_seconds
        rate = settings.p2p_peer_messages_per_second
        msg_tokens = rate
        msg_last = asyncio.get_running_loop().time()
        try:
            while not self._stop_event.is_set():
                try:
                    data = await asyncio.wait_for(reader.readline(), timeout=read_timeout)
                except TimeoutError:
                    logger.info("Peer %s silent for %.0fs; closing stream", peer_id or addr, read_timeout)
                    break
                if not data:
                    break
                msg_tokens, msg_last, allowed = self._consume_stream_token(peer_id, addr, rate, msg_tokens, msg_last)
                if not allowed:
                    break
                peer_id, stop_stream = await self._process_stream_frame(data, writer, addr, outbound, peer_id)
                if stop_stream:
                    break
        except asyncio.CancelledError:
            pass
        # stream boundary must isolate any per-connection failure
        except Exception as e:  # noqa: BLE001
            logger.error("Stream error with %s: %s", addr, e)
        finally:
            await self._close_stream(writer, peer_id, addr, endpoint)

    def _get_gpu_count(self) -> int:
        """Get the number of available GPUs on this node"""
        try:
            import os

            gpu_config_path = "/var/lib/aitbc/gpu_config.json"
            if os.path.exists(gpu_config_path):
                with open(gpu_config_path) as f:
                    config = json.load(f)
                    return config.get("gpu_count", 0)  # type: ignore[no-any-return]
            return 0
        except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error("Error getting GPU count: %s", e)
            return 0

    def _get_gpu_specs(self) -> dict[str, Any]:
        """Get GPU specifications for this node"""
        try:
            import os

            gpu_config_path = "/var/lib/aitbc/gpu_config.json"
            if os.path.exists(gpu_config_path):
                with open(gpu_config_path) as f:
                    config = json.load(f)
                    return config.get("specs", {})  # type: ignore[no-any-return]
            return {}
        except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error("Error getting GPU specs: %s", e)
            return {}

    def _get_block_height(self) -> int:
        """Get the current block height for handshake capability exchange.

        Returns 0 if the chain is not yet initialized or an error occurs.
        """
        try:
            from .database import session_scope

            with session_scope(self.chain_id) as session:
                from sqlalchemy import select

                from .models import Block

                stmt = select(Block).order_by(Block.height.desc()).limit(1)  # type: ignore[attr-defined]
                block = session.exec(stmt).first()  # type: ignore[call-overload]
                return block.height if block else 0
        # height probe failure reports 0
        except Exception as e:  # noqa: BLE001
            logger.debug("p2p block height probe failed: %s", type(e).__name__)
            return 0

    def is_legacy_peer(self, peer_id: str) -> bool:
        """Check if a peer is operating in legacy mode (protocol version < 2)."""
        return peer_id in self._legacy_peers

    def get_legacy_peers(self) -> set[str]:
        """Return the set of peer IDs operating in legacy mode."""
        return set(self._legacy_peers)

    def get_protocol_version(self) -> int:
        """Return the local protocol version."""
        return self._protocol_version


async def run_p2p_service(host: str, port: int, node_id: str, peers: str) -> None:
    """Run P2P service"""
    stun_servers = [server.strip() for server in settings.stun_servers.split(",") if server.strip()]
    service = P2PNetworkService(
        host,
        port,
        node_id,
        peers,
        stun_servers=stun_servers or None,
        island_id=settings.island_id,
        island_name=settings.island_name,
        is_hub=settings.is_hub,
        island_chain_id=settings.island_chain_id or settings.chain_id,
    )
    set_p2p_network(service)
    await service.start()


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="AITBC Direct TCP P2P Mesh Network")
    parser.add_argument("--host", default=settings.p2p_bind_host, help="Bind host")
    parser.add_argument("--port", type=int, default=7070, help="Bind port")
    parser.add_argument("--node-id", default="", help="Node identifier (defaults to settings.p2p_node_id)")
    parser.add_argument("--peers", default="", help="Comma separated list of initial peers to dial (ip:port)")
    args = parser.parse_args()
    try:
        from .mempool import init_mempool

        db_url = ""
        if settings.mempool_backend == "database":
            db_url = settings.mempool_db_url
        init_mempool(
            backend=settings.mempool_backend, db_url=db_url, max_size=settings.mempool_max_size, min_fee=settings.min_fee
        )
        node_id = args.node_id or settings.p2p_node_id or settings.proposer_id
        if not node_id:
            raise ValueError("p2p node_id is required")
        asyncio.run(run_p2p_service(args.host, args.port, node_id, args.peers))
    except KeyboardInterrupt:
        logger.info("P2P service stopped by user")


if __name__ == "__main__":
    main()
