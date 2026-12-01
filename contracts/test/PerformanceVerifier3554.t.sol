// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIPowerRental.sol";

/// #3554 pins: finalizeOptimisticVerification must be one-shot, and the
/// reward/penalty branch must compare a score that was actually computed
/// at verification time — not the unset zero that penalized everyone.

contract MockZKVerifier3554 {
    function verifyPerformanceProof(
        uint256, uint256, uint256, uint256, uint256, bytes memory
    ) external pure returns (bool) {
        return false;
    }
}

contract MockRental3554 {
    address provider = address(0xB0B);

    function getRentalAgreement(uint256)
        external
        view
        returns (
            uint256, address, address, uint256, uint256, uint256, uint256, uint256,
            AIPowerRental.RentalStatus, string memory, uint256, bytes32
        )
    {
        return (
            1, provider, address(0xC0C), 0, 100e18, 0, 0, 0,
            AIPowerRental.RentalStatus.Active, "", 0, bytes32(0)
        );
    }
}

contract PerformanceVerifier3554Test is Test {
    PerformanceVerifier verifier;
    MockRental3554 rental;
    address oracle = address(0x0AC1E);
    // #3556: submitPerformance accepts only the agreement's provider or an
    // authorized oracle — the mock agreement's provider is 0xB0B.
    address submitter = address(0xB0B);

    function setUp() public {
        rental = new MockRental3554();
        // zk verifier returns false: submissions land Pending, which is
        // the state the oracle then verifies.
        verifier = new PerformanceVerifier(address(new MockZKVerifier3554()), address(0), address(rental));
        verifier.authorizeOracle(oracle, 100);
    }

    function _verified(uint256 accuracy) internal returns (uint256 id) {
        vm.prank(submitter);
        id = verifier.submitPerformance(
            1, 1000, accuracy, 99, 1, 1, 1, 1, "", ""
        );
        vm.prank(oracle);
        verifier.verifyPerformance(id, true, "");
        vm.warp(block.timestamp + verifier.disputeWindow() + 1);
    }

    function _finalizeAndGetTopic(uint256 id) internal returns (bytes32) {
        vm.recordLogs();
        verifier.finalizeOptimisticVerification(id);
        Vm.Log[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < logs.length; i++) {
            if (logs[i].topics[0] == keccak256("RewardIssued(uint256,address,uint256)")) {
                return logs[i].topics[0];
            }
            if (logs[i].topics[0] == keccak256("PenaltyApplied(uint256,address,uint256)")) {
                return logs[i].topics[0];
            }
        }
        return bytes32(0);
    }

    function test_FinalizeIsOneShot() public {
        uint256 id = _verified(95);
        verifier.finalizeOptimisticVerification(id);
        vm.expectRevert("Verification already finalized");
        verifier.finalizeOptimisticVerification(id);
    }

    function test_AccurateVerificationIsRewardedNotPenalized() public {
        uint256 id = _verified(95);
        bytes32 topic = _finalizeAndGetTopic(id);
        assertEq(topic, keccak256("RewardIssued(uint256,address,uint256)"));
    }

    function test_InaccurateVerificationIsPenalized() public {
        uint256 id = _verified(80);
        bytes32 topic = _finalizeAndGetTopic(id);
        assertEq(topic, keccak256("PenaltyApplied(uint256,address,uint256)"));
    }

    function test_ScoreAndSLAComputedAtVerification() public {
        uint256 id = _verified(95);
        // Before finalization the record already carries the computed
        // score and the SLA verdict. Under #3555 the score is the composite
        // (accuracy + availability + response-time score) / 3 — inputs
        // accuracy 95, availability 99, in-bound response time (100):
        // (95 + 99 + 100) / 3 = 98.
        (,,,,,,,,,, uint256 score, bool withinSla) = verifier.getPerformanceMetrics(id);
        assertEq(score, 98);
        assertTrue(withinSla);
    }
}
