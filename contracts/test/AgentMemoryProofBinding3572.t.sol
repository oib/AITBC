// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentMemory.sol";
import "../contracts/ZKReceiptVerifier.sol";

/// #3572 pins: AgentMemory.anchorMemory stored a nonzero zkProofHash
/// unchecked when no verifier was configured, and gave verified and
/// unverified anchors the same shape. Now a nonzero hash requires a
/// configured verifier, and MemoryAnchor.verified records whether a proof
/// actually verified. The proof's public signal remains the hash alone —
/// (msg.sender, cid) binding needs a circuit revision (see issue).
contract AgentMemoryProofBinding3572Test is Test {
    ZKReceiptVerifier verifier;
    AgentMemory memoryWithVerifier;
    AgentMemory memoryNoVerifier;

    address alice = address(0xA);
    address bob = address(0xB);

    bytes32 constant HASH = bytes32(uint256(12345));

    // Proof fixture — contents don't matter, the verifier call is mocked.
    uint[2] a = [uint256(1), uint256(2)];
    uint[2][2] b = [[uint256(3), uint256(4)], [uint256(5), uint256(6)]];
    uint[2] c = [uint256(7), uint256(8)];
    bytes proof;

    bytes4 constant PROOF_SEL = bytes4(
        keccak256("verifyReceiptProof(uint256[2],uint256[2][2],uint256[2],uint256[1])")
    );

    function setUp() public {
        verifier = new ZKReceiptVerifier();
        memoryWithVerifier = new AgentMemory(address(verifier));
        memoryNoVerifier = new AgentMemory(address(0));
        proof = abi.encode(a, b, c);
    }

    function _mockVerify(bool ok) internal {
        uint[1] memory signals = [uint256(HASH)];
        bytes memory callData = abi.encodeWithSelector(PROOF_SEL, a, b, c, signals);
        vm.mockCall(address(verifier), callData, abi.encode(ok));
    }

    function test_NonzeroHashRejectedWhenNoVerifier() public {
        vm.prank(alice);
        vm.expectRevert("ZK verifier not configured");
        memoryNoVerifier.anchorMemory("QmX", "vector_db", HASH, proof, false);
        assertEq(memoryNoVerifier.getMemoryCount(alice), 0);
    }

    function test_ZeroHashAnchorStoredUnverified() public {
        vm.prank(alice);
        memoryNoVerifier.anchorMemory("QmX", "vector_db", bytes32(0), "", false);
        AgentMemory.MemoryAnchor memory m = memoryNoVerifier.getLatestMemory(alice);
        assertEq(m.zkProofHash, bytes32(0));
        assertFalse(m.verified);
    }

    function test_VerifiedAnchorFlagged() public {
        _mockVerify(true);
        vm.prank(alice);
        memoryWithVerifier.anchorMemory("QmX", "vector_db", HASH, proof, false);
        AgentMemory.MemoryAnchor memory m = memoryWithVerifier.getLatestMemory(alice);
        assertEq(m.zkProofHash, HASH);
        assertTrue(m.verified, "anchor must be marked verified when the proof passes");
    }

    function test_FailedProofNotStored() public {
        // Real verifier, garbage proof -> verifyReceiptProof returns false
        // (or reverts inside pairing); either way nothing is stored.
        vm.prank(alice);
        vm.expectRevert();
        memoryWithVerifier.anchorMemory("QmX", "vector_db", HASH, proof, false);
        assertEq(memoryWithVerifier.getMemoryCount(alice), 0);
    }

    function test_VerifiedAndUnverifiedAreDistinguishable() public {
        _mockVerify(true);
        vm.prank(alice);
        memoryWithVerifier.anchorMemory("QmAlice", "vector_db", HASH, proof, false);
        vm.prank(bob);
        memoryWithVerifier.anchorMemory("QmBob", "vector_db", bytes32(0), "", false);

        assertTrue(memoryWithVerifier.getLatestMemory(alice).verified);
        assertFalse(memoryWithVerifier.getLatestMemory(bob).verified);
    }
}
