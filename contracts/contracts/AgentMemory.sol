// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "./ZKReceiptVerifier.sol";

contract AgentMemory is Ownable, ReentrancyGuard {
    ZKReceiptVerifier public zkVerifier;

    struct MemoryAnchor {
        string cid;
        string memoryType; // e.g., "vector_db", "knowledge_graph"
        bytes32 zkProofHash;
        // #3572: true only when a proof actually verified against the
        // configured verifier — readers can now tell proven anchors from
        // unproven ones. NOTE: the proof's only public signal is the hash,
        // so it is not bound to msg.sender or cid; replay onto another
        // agent's CID remains possible until the circuit binds them.
        bool verified;
        bool isEncrypted;
        uint256 timestamp;
        uint256 version;
    }

    mapping(address => MemoryAnchor[]) public agentMemories;
    mapping(address => uint256) public agentMemoryVersions;

    event MemoryAnchored(
        address indexed agent,
        string cid,
        string memoryType,
        bytes32 zkProofHash,
        bool isEncrypted,
        uint256 version,
        uint256 timestamp,
        bool verified
    );

    constructor(address _zkVerifierAddress) {
        if (_zkVerifierAddress != address(0)) {
            zkVerifier = ZKReceiptVerifier(_zkVerifierAddress);
        }
    }

    function updateZKVerifier(address _newVerifier) external onlyOwner {
        require(_newVerifier != address(0), "Invalid address");
        zkVerifier = ZKReceiptVerifier(_newVerifier);
    }

    function anchorMemory(
        string calldata _cid,
        string calldata _memoryType,
        bytes32 _zkProofHash,
        bytes calldata _proof,
        bool _isEncrypted
    ) external nonReentrant {
        require(bytes(_cid).length > 0, "Invalid CID");
        require(bytes(_memoryType).length > 0, "Invalid memory type");

        // Verify ZK Proof if provided and verifier is set
        bool verified = false;
        if (_zkProofHash != bytes32(0)) {
            // #3572: a nonzero hash claims a proof — refuse to store it
            // unchecked when no verifier is configured.
            require(
                address(zkVerifier) != address(0),
                "ZK verifier not configured"
            );
            require(_proof.length > 0, "Proof required for hash");
            // The proof bytes carry the Groth16 points: abi.encode(a, b, c).
            // The hash being proven stays the public signal. Zeroed points
            // used to be passed here, so no caller proof was ever checked.
            (uint[2] memory a, uint[2][2] memory b, uint[2] memory c) =
                abi.decode(_proof, (uint[2], uint[2][2], uint[2]));
            verified = zkVerifier.verifyReceiptProof(a, b, c, [
                uint256(_zkProofHash)
            ]);
            require(verified, "ZK Proof verification failed");
        }

        uint256 nextVersion = agentMemoryVersions[msg.sender] + 1;

        agentMemories[msg.sender].push(MemoryAnchor({
            cid: _cid,
            memoryType: _memoryType,
            zkProofHash: _zkProofHash,
            verified: verified,
            isEncrypted: _isEncrypted,
            timestamp: block.timestamp,
            version: nextVersion
        }));

        agentMemoryVersions[msg.sender] = nextVersion;

        emit MemoryAnchored(
            msg.sender,
            _cid,
            _memoryType,
            _zkProofHash,
            _isEncrypted,
            nextVersion,
            block.timestamp,
            verified
        );
    }

    function getLatestMemory(address _agent) external view returns (MemoryAnchor memory) {
        require(agentMemories[_agent].length > 0, "No memory anchored");
        return agentMemories[_agent][agentMemories[_agent].length - 1];
    }

    function getMemoryCount(address _agent) external view returns (uint256) {
        return agentMemories[_agent].length;
    }
}
