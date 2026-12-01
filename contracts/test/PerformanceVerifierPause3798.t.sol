// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIPowerRental.sol";

/// #3798 pins: finalizeOptimisticVerification is the permissionless path that
/// executes reward/penalty after the dispute window — it must sit behind
/// whenNotPaused like the other value-moving entry points (submitPerformance).
/// The recourse/status paths stay open while paused by design:
/// verifyPerformance arms finalization but moves no value, challengeVerification
/// is the provider's recourse, expireVerification is a status-only sweep.

contract MockZKVerifier3798 {
    function verifyPerformanceProof(
        uint256, uint256, uint256, uint256, uint256, bytes memory
    ) external pure returns (bool) {
        return false;
    }
}

contract MockRental3798 {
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

contract PerformanceVerifierPause3798Test is Test {
    PerformanceVerifier verifier;
    address provider = address(0xB0B);
    address oracle = address(0x0AC1E);

    function setUp() public {
        // zk verifier returns false: submissions land Pending, which is
        // the state the oracle then verifies.
        verifier = new PerformanceVerifier(
            address(new MockZKVerifier3798()), address(0), address(new MockRental3798())
        );
        verifier.authorizeOracle(oracle, 100);
    }

    /// Submit as the agreement's provider (post-#3556 gate: provider or
    /// authorized oracle only), oracle-verifies accurate, then warps past
    /// the dispute window -> Verified, finalizable, not yet finalized.
    function _verifiedFinalizable() internal returns (uint256 id) {
        vm.prank(provider);
        id = verifier.submitPerformance(1, 1000, 95, 99, 1, 1, 1, 1, "", "");
        vm.prank(oracle);
        verifier.verifyPerformance(id, true, "");
        vm.warp(block.timestamp + verifier.disputeWindow() + 1);
    }

    function _status(uint256 id) internal view returns (PerformanceVerifier.VerificationStatus) {
        (,,, PerformanceVerifier.VerificationStatus st,,) = verifier.getPerformanceMetricsStatus(id);
        return st;
    }

    // --- the pin: value-moving finalize is gated ---

    function test_finalize_reverts_when_paused() public {
        uint256 id = _verifiedFinalizable();
        verifier.pause();
        vm.expectRevert("Pausable: paused");
        verifier.finalizeOptimisticVerification(id);
        // Setup was valid — unpausing restores the path, so the pause check
        // (not a bad fixture) is what blocked the call.
        verifier.unpause();
        verifier.finalizeOptimisticVerification(id);
    }

    // --- controls: the deliberately-open paths still work while paused ---

    function test_challenge_still_works_when_paused() public {
        // Verified record still inside its dispute window: recourse stays open.
        vm.prank(provider);
        uint256 id = verifier.submitPerformance(1, 1000, 95, 99, 1, 1, 1, 1, "", "");
        vm.prank(oracle);
        verifier.verifyPerformance(id, true, "");

        verifier.pause();
        vm.prank(oracle);
        verifier.challengeVerification(id, "suspect metrics");
        assertTrue(_status(id) == PerformanceVerifier.VerificationStatus.Disputed);
    }

    function test_expire_still_works_when_paused() public {
        // Pending record past its verification window: the permissionless
        // timeout sweep is status-only and stays open.
        vm.prank(provider);
        uint256 id = verifier.submitPerformance(1, 1000, 95, 99, 1, 1, 1, 1, "", "");
        vm.warp(block.timestamp + verifier.verificationWindow() + 1);

        verifier.pause();
        verifier.expireVerification(id);
        assertTrue(_status(id) == PerformanceVerifier.VerificationStatus.Expired);
    }

    function test_verifyPerformance_still_works_when_paused() public {
        // Oracle verdict arms finalization but moves no value: stays open.
        vm.prank(provider);
        uint256 id = verifier.submitPerformance(1, 1000, 95, 99, 1, 1, 1, 1, "", "");

        verifier.pause();
        vm.prank(oracle);
        verifier.verifyPerformance(id, true, "");
        assertTrue(_status(id) == PerformanceVerifier.VerificationStatus.Verified);
    }
}
