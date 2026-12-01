// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";

/// #3564 pins: the snarkjs verifyProof ends with assembly `return`, which
/// used to terminate the whole external call — receipts were never
/// recorded, no events fired, the replay guard never tripped, and
/// batchVerify returned a single word instead of bool[]. The verifier is
/// now called externally (this.verifyProof) so RETURN ends only the inner
/// frame. No real proof fixture exists, so the success path is driven by
/// mocking the self-call; the failure path uses a real (invalid) proof.
contract ZKReceiptVerifier3564Test is Test {
    ZKReceiptVerifier zkv;

    uint[2] a = [uint256(1), uint256(2)];
    uint[2][2] b = [[uint256(3), uint256(4)], [uint256(5), uint256(6)]];
    uint[2] c = [uint256(7), uint256(8)];
    uint[1] signals = [uint256(uint256(keccak256("receipt-1")))];
    uint[1] signals2 = [uint256(uint256(keccak256("receipt-2")))];

    bytes4 constant PROOF_SEL = bytes4(
        keccak256("verifyProof(uint256[2],uint256[2][2],uint256[2],uint256[1])")
    );

    function setUp() public {
        zkv = new ZKReceiptVerifier();
    }

    function _mockProof(uint[1] memory sig, bool ok) internal {
        bytes memory callData = abi.encodeWithSelector(PROOF_SEL, a, b, c, sig);
        vm.mockCall(address(zkv), callData, abi.encode(ok));
    }

    function test_InvalidProofReturnsFalseWithoutRecording() public {
        // Real (garbage) proof — pairing/field checks fail inside the
        // generated verifier, which must still return control to the caller.
        bool ok = zkv.verifyAndRecord(a, b, c, signals);
        assertFalse(ok);
        assertFalse(zkv.isReceiptVerified(bytes32(signals[0])));
    }

    function test_ValidProofRecordsReceiptAndEmits() public {
        _mockProof(signals, true);
        vm.recordLogs();
        bool ok = zkv.verifyAndRecord(a, b, c, signals);
        assertTrue(ok, "verifyAndRecord must return true after a valid proof");
        assertTrue(zkv.isReceiptVerified(bytes32(signals[0])), "receipt must be recorded");

        bytes32 topic = keccak256("ProofVerified(bytes32,uint256,address)");
        Vm.Log[] memory logs = vm.getRecordedLogs();
        bool found;
        for (uint256 i = 0; i < logs.length; i++) {
            if (logs[i].topics.length > 0 && logs[i].topics[0] == topic) found = true;
        }
        assertTrue(found, "ProofVerified must be emitted");
    }

    function test_ReplayGuardRejectsSecondVerification() public {
        _mockProof(signals, true);
        assertTrue(zkv.verifyAndRecord(a, b, c, signals));
        // Same receiptHash again — replay must be refused even with a valid proof.
        assertFalse(zkv.verifyAndRecord(a, b, c, signals));
        assertTrue(zkv.isReceiptVerified(bytes32(signals[0])));
    }

    function test_BatchVerifyReturnsBoolArray() public {
        _mockProof(signals, true);
        _mockProof(signals2, true);
        ZKReceiptVerifier.BatchProof[] memory proofs = new ZKReceiptVerifier.BatchProof[](2);
        proofs[0] = ZKReceiptVerifier.BatchProof({a: a, b: b, c: c, publicSignals: signals});
        proofs[1] = ZKReceiptVerifier.BatchProof({a: a, b: b, c: c, publicSignals: signals2});
        bool[] memory results = zkv.batchVerify(proofs);
        // Pre-fix this call returned one raw word, not an ABI bool[] —
        // decoding would revert; reaching here with length 2 is the pin.
        assertEq(results.length, 2);
        assertTrue(results[0]);
        assertTrue(results[1]);
    }

    function test_VerifyReceiptProofReturnsBool() public {
        _mockProof(signals, true);
        assertTrue(zkv.verifyReceiptProof(a, b, c, signals));
    }
}
