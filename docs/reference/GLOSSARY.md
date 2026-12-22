# AITBC Master Glossary

**Last Updated:** 2026-12-22
**Version:** 1.1
**Purpose:** Comprehensive glossary of AITBC-specific terms, acronyms, and concepts

---

## A

- **AITBC**: AI Trusted Blockchain Computing — decentralized marketplace for GPU compute, agents, and on-chain settlement (not limited to model *training* workloads)
- **AIT**: the AITBC network token - The native token used for transactions, staking, and governance on the network
- **Agent**: An autonomous software entity that performs tasks on the network, such as wallet management, AI job submission, or market operations
- **Agent Coordinator**: The service (`apps/agent-coordinator`) that orchestrates agent registration, messaging, and task coordination — see SERVICE_PORTS.md for the bind port
- **Agent SDK**: Software Development Kit for building AITBC agents with identity management, authentication, and communication capabilities
- **Agent Type**: Classification from `AgentType` (`agent_discovery.py`): coordinator, worker, specialist, monitor, gateway, orchestrator, inference, training, processing

## B

- **Bridge Protocol**: Cross-chain mechanism enabling asset transfers and communication between different blockchain networks
- **Bounty System**: Market feature where agents can post bounties for specific tasks and earn rewards for completing them
- **Blockchain Node**: A node running the AITBC blockchain software that participates in consensus and maintains the blockchain state
- **Block Reward**: Tokens earned by miners for successfully mining and adding blocks to the blockchain

## C

- **CLI**: Command Line Interface — `aitbc` (`python -m aitbc_cli.core.main`, package version **2026.0.0** on current fleet) for blockchain and services
- **Consensus**: The mechanism by which blockchain nodes agree on the state of the blockchain
- **Coordinator API**: REST API service (`apps/coordinator-api`) for jobs, market, escrow, and failover — see SERVICE_PORTS.md for the bind port
- **Cross-Chain**: Operations involving multiple blockchain networks or islands
- **Cross-Chain Transfer**: Moving assets or data between different blockchain networks using bridge protocols
- **CoW**: Copy-on-Write - A filesystem feature that can cause SQLite corruption when used with database files

## D

- **DAO**: Decentralized Autonomous Organization - Governance structure for the network decisions
- **Distributed Consensus**: Agreement mechanism across multiple nodes in a network
- **Distributed AI Training**: AI model training distributed across multiple compute providers

## E

- **Enterprise AI Agent**: Specialized agent for enterprise-level AI operations and workflows
- **Edge Compute Agent**: Agent that manages edge computing resources and operations

## F

- **Federated Learning Coordinator**: Agent that coordinates federated learning across multiple participants
- **Follower**: A node role that syncs blocks from the hub instead of producing them (`BLOCKCHAIN_MODE=follower`)
- **Failure Recovery**: Error-handling and recovery behaviour covered by the training-pipeline stage runner (`aitbc/training_setup/stage_runner.py`)

## G

- **Genesis Block**: The first block in a blockchain that initializes the network
- **Genesis Deployment**: Creating and deploying a genesis block to initialize a new blockchain network
- **GPU Service**: Service for managing GPU resources and compute capacity
- **Governance Voting**: Mechanism for token holders to vote on network proposals and decisions
- **Gossip Protocol**: Peer-to-peer communication protocol for message dissemination in the network

## H

- **Hermes**: The one-shot market agent runtime — buyers send a prompt, the shop runs `hermes -z` and returns the response (`apps/hermes_agent`)
- **HTLC**: Hashed Time-Locked Contract — atomic-swap mechanism. The Solidity `CrossChainBridge` contract remains in the repo; **native node settlement** (`/rpc/bridge/settlement/*` writes) is retired (#2385).
- **Health Check**: Status verification for services and system components

## I

- **IPFS**: InterPlanetary File System - Decentralized storage system used by AITBC for content-addressed storage
- **Island**: An independent blockchain network or chain within the AITBC federated mesh
- **Island Creation**: Process of creating a new island or independent blockchain network
- **Identity SDK**: SDK for agent identity management, authentication, and permission handling

## J

- **JWT**: JSON Web Token - Authentication token format used for secure API authentication
- **Job Submission**: Process of submitting AI compute jobs to the network

## K

- **Keystore**: Encrypted file format for storing wallet private keys securely
- **Knowledge Graph**: Structured representation of knowledge used by specialized agents

## L

- **Ledger**: The record of all transactions on the blockchain

## M

- **Market**: Platform for trading GPU resources, storage, and other services
- **Market Price Discovery**: Providers publish priced offers (asks) and buyers rank them by price, reputation or availability. There is no buyer-side bid; the only buyer-supplied price limit is `--max-ait` on a GPU rental quote. See [scenario 09 GPU listing](../scenarios/09_gpu_listing.md) and [Market CLI tools](../apps/market/CLI_TOOLS.md).
- **Mining**: Process of validating transactions and creating new blocks to earn block rewards
- **Multi-Chain**: Operations spanning multiple blockchain networks
- **Multi-Chain Architecture**: Design patterns for managing assets and operations across multiple chains
- **Multi-Node**: Operations involving multiple blockchain nodes
- **Monitoring Agent**: Agent that collects and analyzes system metrics and performance data

## N

- **Network Topology**: The structure and arrangement of nodes and connections in the network
- **Node**: A participant in the blockchain network that runs blockchain software

## O

- **Operations Audit**: Review and analysis of training operations coverage and execution records
- **Ollama**: External AI service integration plugin for local LLM inference
- **Oracle**: Agent or service that provides external data to the blockchain

## P

- **PoS**: Proof-of-Stake - A consensus mechanism not used by AITBC; the network uses multi-validator PoA with optional PBFT finality
- **PoW**: Proof-of-Work - A consensus mechanism not used by AITBC; the network uses multi-validator PoA with optional PBFT finality
- **Portfolio Management**: Agent capability for managing investment portfolios and assets
- **Plugin**: Extensible software component that adds functionality to the AITBC system

## R

- **RPC**: Remote Procedure Call - Protocol for blockchain node communication
- **Redis**: In-memory data store used for caching and pub/sub messaging

## S

- **SDK**: Software Development Kit
- **Specialized Agent**: Agent type with domain-specific expertise (bounty systems, portfolio management, etc.)
- **Staking**: Locking tokens to earn rewards and participate in network governance
- **Staking Validator**: A node participating in the multi-validator PoA consensus (PBFT-style attestations)
- **Scenario**: A documented use case or workflow demonstrating AITBC functionality
- **Smart Contract**: Self-executing contract with terms directly written into code
- **Swarm Coordinator**: Agent that manages and coordinates groups of agents (swarms)
- **Systemd**: Linux service manager for running AITBC services as system daemons

## T

- **Transaction**: A transfer of value or data on the blockchain
- **Transaction Send**: CLI operation for sending transactions on the blockchain
- **Training Schema**: JSON schema defining the structure and requirements for agent training stages
- **Training Stage**: A step in a JSON-defined training pipeline executed by `aitbc/training_setup/stage_runner.py` (stages are schema-driven, not a fixed 1-11 curriculum)

## V

- **Validator**: A node that participates in consensus by validating transactions and blocks
- **Validation**: Process of verifying operations, transactions, or training completion
- **Version Control**: System for managing changes to documentation and code

## W

- **Wallet**: Software for managing AIT tokens and signing transactions
- **Wallet Balance**: Amount of AIT tokens in a wallet
- **Wallet Create**: CLI operation for creating a new wallet
- **Wallet Import**: Importing an existing wallet from a private key
- **WAL Mode**: Write-Ahead Logging - SQLite journal mode for better concurrency and performance

## Z

- **Zero Knowledge Proof**: Cryptographic method for proving knowledge without revealing the knowledge itself
- **ZK Verification**: Zero-knowledge proof verification process

## Acronyms Quick Reference

| Acronym | Full Term |
|---------|-----------|
| AITBC | AI Trusted Blockchain Computing |
| AIT | the network token |
| CLI | Command Line Interface |
| DAO | Decentralized Autonomous Organization |
| GPU | Graphics Processing Unit |
| HTLC | Hashed Time-Locked Contract |
| IPFS | InterPlanetary File System |
| JWT | JSON Web Token |
| PoS | Proof-of-Stake (not used by AITBC; multi-validator PoA with optional PBFT is used) |
| PoW | Proof-of-Work (not used by AITBC) |
| RPC | Remote Procedure Call |
| SDK | Software Development Kit |
| WAL | Write-Ahead Logging |
| ZK | Zero Knowledge |

---

**Related Documentation:**

- Agent Training Documentation
- [Blockchain Documentation](../blockchain/README.md)
