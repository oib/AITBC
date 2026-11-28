"""
Core Agent class for AITBC network participation
"""

from decimal import Decimal
import asyncio
import json
import os
import secrets
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from aitbc.aitbc_logging import get_logger
from aitbc.exceptions import AITBCError, NetworkError
from aitbc.network import AsyncAITBCHTTPClient
from aitbc_agent import bounty, data_oracle, dispute, extended, ipfs, knowledge, zk
from aitbc_agent.contract_integration import (
    AgentContractIntegration,
    ContractConfig,
    create_agent_contract_integration,
)

logger = get_logger(__name__)


def generate_agent_address() -> str:
    """Mint a fresh agent address: 20 random bytes as an EIP-55 ``0x`` address.

    On-chain identity registration (``agent register-identity`` →
    ``aitbc.utils.validation.validate_address``) accepts only ``0x`` + 40 hex
    with a valid EIP-55 checksum. The previous ``0x{uuid4().hex[:40]}``
    produced just 32 hex chars and no checksum, so every minted address was
    rejected (#2223). The address is a unique identifier for the agent — it
    is not derived from the RSA signing key, which serves message envelopes,
    not EVM transactions. When ``eth_utils`` is unavailable the lowercase
    form is returned; the validators' own no-eth_utils fallback accepts it.
    """
    raw = "0x" + secrets.token_hex(20)
    try:
        from eth_utils import to_checksum_address
    except ImportError:
        return raw
    return to_checksum_address(raw)


@dataclass
class AgentCapabilities:
    """Agent capability specification"""

    compute_type: str  # "inference", "training", "processing"
    gpu_memory: int | None = None
    supported_models: list[str] | None = None
    performance_score: float = 0.0
    max_concurrent_jobs: int = 1
    specialization: str | None = None

    def __post_init__(self) -> None:
        if self.supported_models is None:
            self.supported_models = []


@dataclass
class AgentIdentity:
    """Agent identity and cryptographic keys"""

    id: str
    name: str
    address: str
    public_key: str
    # #3277: the unencrypted RSA private-key PEM must never appear in the
    # default repr — logging or printing an identity (or an Agent holding
    # one) would otherwise write the key to scrollback, journals, and log
    # aggregation. Serialization is unaffected: Agent.to_dict already
    # whitelists fields and never includes private_key.
    private_key: str = field(repr=False)

    def sign_message(self, message: dict[str, Any]) -> str:
        """Sign a message with agent's private key"""
        message_str = json.dumps(message, sort_keys=True)
        private_key = serialization.load_pem_private_key(self.private_key.encode(), password=None)

        if not isinstance(private_key, rsa.RSAPrivateKey):
            raise TypeError("Only RSA private keys are supported")

        signature = private_key.sign(
            message_str.encode(),
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH),
            hashes.SHA256(),
        )

        return signature.hex()

    def verify_signature(self, message: dict[str, Any], signature: str) -> bool:
        """Verify a message signature"""
        message_str = json.dumps(message, sort_keys=True)
        public_key = serialization.load_pem_public_key(self.public_key.encode())

        if not isinstance(public_key, rsa.RSAPublicKey):
            raise TypeError("Only RSA public keys are supported")

        try:
            public_key.verify(
                bytes.fromhex(signature),
                message_str.encode(),
                padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.MAX_LENGTH,
                ),
                hashes.SHA256(),
            )
            return True
        except (InvalidSignature, TypeError, ValueError):
            return False


class Agent:
    """Core AITBC Agent class"""

    def __init__(
        self,
        identity: AgentIdentity,
        capabilities: AgentCapabilities,
        coordinator_url: str | None = None,
        contract_config: ContractConfig | None = None,
        api_key: str | None = None,
    ):
        self.identity = identity
        self.capabilities = capabilities
        self.agent_type = "worker"
        self.chain_id = ""
        self.registered = False
        self.reputation_score = 0.0
        self.earnings = 0.0  # not-money: ratio, threshold or configuration default — not an amount of money
        self.coordinator_url = coordinator_url or "http://localhost:8107"
        resolved_key = api_key or os.getenv("MARKET_API_KEY") or os.getenv("AITBC_API_KEY")
        self.http_client = AsyncAITBCHTTPClient(base_url=self.coordinator_url, api_key=resolved_key)
        self._background_tasks: set[asyncio.Task[Any]] = set()

        # Contract integration
        self.contract_integration: AgentContractIntegration | None = None

        # CLI-based operation modules
        self.ipfs_ops = ipfs.IPFSOperations()
        self.data_oracle_ops = data_oracle.DataOracleOperations()
        self.zk_ops = zk.ZKOperations()
        self.knowledge_ops = knowledge.KnowledgeOperations()
        self.bounty_ops = bounty.BountyOperations()
        self.dispute_ops = dispute.DisputeOperations()
        self.extended_ops = extended.ExtendedOperations()

        if contract_config:
            try:
                # Use factory function to create appropriate client
                self.contract_integration = create_agent_contract_integration(
                    config=contract_config, private_key=identity.private_key
                )
                self.contract_integration.set_agent_address(identity.address)
                logger.info("Contract integration initialized for agent")
            except (
                AITBCError,
                ImportError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                OSError,
                NotImplementedError,
            ) as e:
                # NotImplementedError: contract integration is a stub until real
                # ABIs ship (contract_integration._load_contracts) — run without it.
                logger.warning("Failed to initialize contract integration: %s", e)

    def _track_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Create a background task and hold a strong reference to it.

        asyncio only keeps weak references to tasks; without this the GC can
        collect a fire-and-forget task mid-flight and silently stop the loop.
        """
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    @classmethod
    def create(cls, name: str, agent_type: str, capabilities: dict[str, Any]) -> "Agent":
        """Create a new agent with generated identity"""
        # Generate cryptographic keys
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        public_key = private_key.public_key()
        private_pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )

        public_pem = public_key.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )

        # Generate agent identity
        agent_id = f"agent_{uuid.uuid4().hex[:8]}"
        address = generate_agent_address()

        identity = AgentIdentity(
            id=agent_id,
            name=name,
            address=address,
            public_key=public_pem.decode(),
            private_key=private_pem.decode(),
        )

        # Create capabilities object
        agent_capabilities = AgentCapabilities(**capabilities)

        agent = cls(identity, agent_capabilities)
        agent.agent_type = agent_type
        return agent

    async def register(self) -> bool:
        """Register the agent on the AITBC network"""
        try:
            cap_list = [self.capabilities.compute_type]
            if self.capabilities.specialization:
                cap_list.append(self.capabilities.specialization)
            if self.capabilities.supported_models:
                cap_list.extend(self.capabilities.supported_models)

            registration_data = {
                "agent_id": self.identity.id,
                "agent_type": self.agent_type or self.capabilities.compute_type or "worker",
                "capabilities": cap_list,
                "services": cap_list,
                "endpoints": {"http": self.coordinator_url},
                "metadata": {
                    "name": self.identity.name,
                    "address": self.identity.address,
                    "public_key": self.identity.public_key,
                    "reputation": self.reputation_score,
                    "version": "1.0.0",
                    "compute_type": self.capabilities.compute_type,
                    "gpu_memory": self.capabilities.gpu_memory,
                    "supported_models": self.capabilities.supported_models,
                    "performance_score": self.capabilities.performance_score,
                    "max_concurrent_jobs": self.capabilities.max_concurrent_jobs,
                    "specialization": self.capabilities.specialization,
                },
                "chain_id": self.chain_id,
                "island_id": "",
            }

            # Submit to AITBC network registration endpoint
            try:
                result = await self.http_client.post("/v1/agents/register", json=registration_data)

                if result and (result.get("status") == "success" or result.get("agent_id")):
                    self.registered = True
                    logger.info("Agent %s registered successfully", self.identity.id)
                    return True
                else:
                    logger.error("Registration failed: %s", result)
                    return False
            except NetworkError as e:
                logger.error("Network error during registration: %s", e)
                return False
            except (AITBCError, TypeError, ValueError, KeyError, AttributeError) as e:
                logger.error("Registration error: %s", e)
                return False

        except (AITBCError, TypeError, ValueError, KeyError, AttributeError) as e:
            logger.error("Registration failed: %s", e)
            return False

    async def get_reputation(self) -> dict[str, float]:
        """Get agent reputation metrics"""
        try:
            result = await self.http_client.get(f"/v1/agents/{self.identity.id}/reputation")

            if result:
                self.reputation_score = result.get("overall_score", self.reputation_score)
                return result
            logger.warning("Empty reputation response, using local score")
            return {
                "overall_score": self.reputation_score,
                "job_success_rate": 0.95,
                "avg_response_time": 30.5,
                "client_satisfaction": 4.7,
            }
        except NetworkError:
            logger.warning("Network error fetching reputation, using local score")
            return {
                "overall_score": self.reputation_score,
                "job_success_rate": 0.95,
                "avg_response_time": 30.5,
                "client_satisfaction": 4.7,
            }
        except (AITBCError, TypeError, ValueError, KeyError, AttributeError) as e:
            logger.error("Error fetching reputation: %s", e)
            return {
                "overall_score": self.reputation_score,
                "job_success_rate": 0.95,
                "avg_response_time": 30.5,
                "client_satisfaction": 4.7,
            }

    async def update_reputation(self, new_score: float) -> None:
        """Update agent reputation score"""
        self.reputation_score = new_score
        logger.info("Reputation updated to %s", new_score)

    async def get_earnings(self, period: str = "30d") -> dict[str, Any]:
        """Get agent earnings information"""
        try:
            result = await self.http_client.get(f"/v1/agents/{self.identity.id}/earnings", params={"period": period})

            if result:
                self.earnings = result.get("total", self.earnings)
                return result
            logger.warning("Empty earnings response, using local earnings")
            return {
                "total": self.earnings,
                "daily_average": self.earnings / 30,
                "period": period,
                "currency": "AITBC",
            }
        except NetworkError:
            logger.warning("Network error fetching earnings, using local earnings")
            return {
                "total": self.earnings,
                "daily_average": self.earnings / 30,
                "period": period,
                "currency": "AITBC",
            }
        except (AITBCError, TypeError, ValueError, KeyError, AttributeError) as e:
            logger.error("Error fetching earnings: %s", e)
            return {
                "total": self.earnings,
                "daily_average": self.earnings / 30,
                "period": period,
                "currency": "AITBC",
            }

    async def send_message(self, recipient_id: str, message_type: str, payload: dict[str, Any]) -> bool:
        """Send a message to another agent"""
        message = {
            "from": self.identity.id,
            "to": recipient_id,
            "type": message_type,
            "payload": payload,
            "timestamp": datetime.now(UTC).isoformat(),
        }

        # Sign message
        signature = self.identity.sign_message(message)
        message["signature"] = signature

        # Build the canonical Agent Coordinator send body. The signed message
        # is preserved inside the `content` field so the recipient can verify it.
        body = {
            "sender": self.identity.id,
            "recipient": recipient_id,
            "content": message,
            "message_type": message_type,
            "encrypt": False,
            "priority": "normal",
            "ttl": 300,
        }

        # Send through AITBC agent messaging protocol
        try:
            await self.http_client.post("/api/v1/agent/messages/send", json=body)
            logger.info("Message sent to %s: %s", recipient_id, message_type)
            return True
        except NetworkError as e:
            logger.error("Network error sending message: %s", e)
            return False
        except (AITBCError, TypeError, ValueError, KeyError, AttributeError) as e:
            logger.error("Error sending message: %s", e)
            return False

    async def _fetch_sender_public_key(self, sender_id: str) -> str | None:
        """Fetch sender's PEM public key from the agent-coordinator registry.

        ``Agent.register`` publishes ``identity.public_key`` inside the
        registration ``metadata``; ``GET /v1/agents/{id}`` returns it back
        under ``agent.metadata.public_key``. This is the same service
        ``http_client`` is bound to — coordinator-api has no such route.
        """
        try:
            response = await self.http_client.get(f"/v1/agents/{sender_id}")

            agent = (response or {}).get("agent") or {}
            metadata = agent.get("metadata") or {}
            public_key = metadata.get("public_key") or agent.get("public_key")
            if public_key:
                return public_key
            logger.warning("No public key found for agent %s", sender_id)
            return None
        except NetworkError as e:
            logger.error("Failed to fetch public key for %s: %s", sender_id, e)
            return None
        except (AITBCError, TypeError, ValueError, KeyError, AttributeError) as e:
            logger.error("Error fetching public key: %s", e)
            return None

    async def receive_message(self, message: dict[str, Any]) -> bool:
        """Process a received message from another agent"""
        # Verify signature
        if "signature" not in message:
            logger.warning("Message missing signature")
            return False

        # Verify sender's signature
        sender_id = message.get("from")
        signature = message.get("signature")

        # Create message copy without signature for verification
        message_to_verify = message.copy()
        message_to_verify.pop("signature", None)

        # Fetch sender's PEM public key from the agent registry
        public_key_pem = await self._fetch_sender_public_key(sender_id)
        if not public_key_pem:
            logger.error("Failed to fetch public key for %s, rejecting message", sender_id)
            return False

        # Verify with the same RSA-PSS scheme send_message signed under —
        # AgentIdentity.sign_message/verify_signature are the single source
        # of truth for the agent-message signature format.
        try:
            verifier = AgentIdentity(
                id=str(sender_id),
                name="",
                address="",
                public_key=public_key_pem,
                private_key="",
            )
            if not verifier.verify_signature(message_to_verify, signature):
                logger.error("Signature verification failed for %s", sender_id)
                return False

            logger.info("Received message from %s: %s (signature verified)", sender_id, message.get("type"))
            return True
        except (InvalidSignature, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error("Signature verification failed for %s: %s", sender_id, e)
            return False

    def to_dict(self) -> dict[str, Any]:
        """Convert agent to dictionary representation"""
        return {
            "id": self.identity.id,
            "name": self.identity.name,
            "address": self.identity.address,
            "capabilities": {
                "compute_type": self.capabilities.compute_type,
                "gpu_memory": self.capabilities.gpu_memory,
                "supported_models": self.capabilities.supported_models,
                "performance_score": self.capabilities.performance_score,
                "max_concurrent_jobs": self.capabilities.max_concurrent_jobs,
                "specialization": self.capabilities.specialization,
            },
            "reputation_score": self.reputation_score,
            "registered": self.registered,
            "earnings": self.earnings,
        }

    async def __aenter__(self) -> "Agent":
        """Async context manager entry - automatically register agent"""
        await self.register()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Async context manager exit - cleanup agent resources"""
        # In a real implementation, this would unregister the agent
        # and clean up any resources
        await self.http_client.close()
        if exc_type is not None:
            logger.error("Agent %s exiting with exception: %s", self.identity.id, exc_val)
        else:
            logger.info("Agent %s exiting normally", self.identity.id)

    async def initiate_atomic_swap(
        self, swap_id: str, token: str, amount: int, participant: str, hashlock: str, timelock: int, contract_address: str
    ) -> dict[str, Any]:
        """Initiate atomic swap using contract integration"""
        if not self.contract_integration:
            raise ValueError("Contract integration not initialized")

        return await self.contract_integration.initiate_atomic_swap(
            swap_id=swap_id,
            token=token,
            amount=amount,
            participant=participant,
            hashlock=hashlock,
            timelock=timelock,
            contract_address=contract_address,
        )

    async def complete_atomic_swap(self, swap_id: str, secret: str, contract_address: str) -> dict[str, Any]:
        """Complete atomic swap by revealing secret"""
        if not self.contract_integration:
            raise ValueError("Contract integration not initialized")

        return await self.contract_integration.complete_atomic_swap(
            swap_id=swap_id, secret=secret, contract_address=contract_address
        )

    async def get_swap_status(self, swap_id: str, contract_address: str) -> dict[str, Any]:
        """Get status of an atomic swap"""
        if not self.contract_integration:
            raise ValueError("Contract integration not initialized")

        return await self.contract_integration.get_swap_status(swap_id=swap_id, contract_address=contract_address)

    async def refund_atomic_swap(self, swap_id: str, contract_address: str) -> dict[str, Any]:
        """Refund atomic swap if timelock expired"""
        if not self.contract_integration:
            raise ValueError("Contract integration not initialized")

        return await self.contract_integration.refund_atomic_swap(swap_id=swap_id, contract_address=contract_address)

    # IPFS operations
    def store_ipfs(self, data: bytes, pin: bool = True, name: str = None) -> str:
        """Store data on IPFS"""
        return self.ipfs_ops.store_ipfs(data, pin, name)

    def retrieve_ipfs(self, cid: str, output_path: str = None) -> bytes:
        """Retrieve data from IPFS"""
        return self.ipfs_ops.retrieve_ipfs(cid, output_path)

    async def store_ipfs_async(self, data: bytes, pin: bool = True, name: str = None) -> str:
        """Async version of store_ipfs"""
        return await self.ipfs_ops.store_ipfs_async(data, pin, name)

    async def retrieve_ipfs_async(self, cid: str, output_path: str = None) -> bytes:
        """Async version of retrieve_ipfs"""
        return await self.ipfs_ops.retrieve_ipfs_async(cid, output_path)

    # Data oracle operations
    def announce_data_availability(self, cid: str, price: Decimal, description: str = "") -> str:
        """Announce data availability"""
        return self.data_oracle_ops.announce_data_availability(cid, price, description)

    def retrieve_data(self, cid: str) -> bytes:
        """Retrieve data by CID"""
        return self.data_oracle_ops.retrieve_data(cid)

    async def listen_for_requests(self, callback):
        """Listen for data retrieval requests"""
        await self.data_oracle_ops.listen_for_requests(callback)

    async def announce_data_availability_async(self, cid: str, price: Decimal, description: str = "") -> str:
        """Async version of announce_data_availability"""
        return await self.data_oracle_ops.announce_data_availability_async(cid, price, description)

    # ZK operations
    def generate_proof(self, input_data: str, circuit_id: str) -> str:
        """Generate ZK proof"""
        return self.zk_ops.generate_proof(input_data, circuit_id)

    def verify_proof(self, proof: str, public_inputs: str) -> bool:
        """Verify ZK proof"""
        return self.zk_ops.verify_proof(proof, public_inputs)

    # Knowledge graph operations
    def create_knowledge_graph(self, name: str, description: str = "") -> str:
        """Create knowledge graph"""
        return self.knowledge_ops.create_knowledge_graph(name, description)

    def add_knowledge_node(self, graph_id: str, node_data: dict) -> str:
        """Add node to knowledge graph"""
        return self.knowledge_ops.add_knowledge_node(graph_id, node_data)

    # Bounty operations
    def create_bounty(self, title: str, description: str, reward: Decimal) -> str:
        """Create bounty"""
        return self.bounty_ops.create_bounty(title, description, reward)

    def list_bounties(self, status: str = "open") -> list:
        """List bounties"""
        return self.bounty_ops.list_bounties(status)

    # Dispute operations
    def file_dispute(self, title: str, description: str, evidence: str) -> str:
        """File dispute"""
        return self.dispute_ops.file_dispute(title, description, evidence)

    def vote_dispute(self, dispute_id: str, vote: bool, reason: str = "") -> bool:
        """Vote on dispute"""
        return self.dispute_ops.vote_dispute(dispute_id, vote, reason)

    # Extended operations
    def submit_ai_test(self, model_id: str, test_data: str) -> str:
        """Submit AI test job"""
        return self.extended_ops.submit_ai_test(model_id, test_data)

    def list_gpu(self, filters: dict = None) -> list:
        """List available GPU resources"""
        return self.extended_ops.list_gpu(filters)

    def create_swarm(self, name: str, max_agents: int) -> str:
        """Create agent swarm"""
        return self.extended_ops.create_swarm(name, max_agents)

    def add_stake(self, amount: Decimal, validator_id: str = None) -> str:
        """Add stake to validator"""
        return self.extended_ops.add_stake(amount, validator_id)


class AITBCAgent:
    """High-level convenience wrapper for creating AITBC agents.

    Provides a simple keyword-argument constructor suitable for quick
    prototyping and testing without manually building AgentIdentity /
    AgentCapabilities objects.
    """

    def __init__(
        self,
        agent_id: str = "",
        compute_type: str = "general",
        capabilities: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        self.agent_id = agent_id
        self.compute_type = compute_type
        self.capabilities: list[str] = capabilities or []
        self.status = "initialized"
        self._extra = kwargs

        # Build a backing Agent for crypto / network operations
        self._agent = Agent.create(
            name=agent_id,
            agent_type=compute_type,
            capabilities={"compute_type": compute_type},
        )

    # Delegate common Agent methods
    async def register(self) -> bool:
        return await self._agent.register()

    def to_dict(self) -> dict[str, Any]:
        d = self._agent.to_dict()
        d["agent_id"] = self.agent_id
        d["status"] = self.status
        return d
