// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3507 pins: refundEscrow had no gate for a verified PerformanceMet
/// verdict or an approved-but-unexecuted emergency release.
///
/// Pre-fix the depositor (or arbiter/owner) could refund while the
/// beneficiary's payout was already in flight:
///   - PerformanceMet escrows share the ConditionalRelease verdict store
///     with OracleVerified, but refundEscrow only checked the
///     OracleVerified branch — a "met" verdict during
///     oracleVerificationDelay was refundable.
///   - emergencyReleases[escrow].isApproved latched at quorum+threshold,
///     yet refundEscrow never consulted it — the depositor could pull the
///     funds back during the execution timelock and void the
///     arbiter-approved payout.
contract EscrowRefundGates3507Test is Test {
    AIToken token;
    AIPowerRental rental;
    PaymentProcessor processor;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address beneficiary = makeAddr("beneficiary");
    address arb1 = makeAddr("arb1");
    address arb2 = makeAddr("arb2");
    address arb3 = makeAddr("arb3");
    address oracle = makeAddr("oracle");

    uint256 constant AMOUNT = 1e18;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken MINTING_COOLDOWN is 1 day
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        processor = new PaymentProcessor(address(token), address(rental));
        escrow = new EscrowService(address(token), address(rental), address(processor));

        token.mint(depositor, 100e18);
        vm.prank(depositor);
        token.approve(address(escrow), 100e18);

        escrow.authorizeArbiter(arb1);
        escrow.authorizeArbiter(arb2);
        escrow.authorizeArbiter(arb3);
        escrow.authorizeOracle(oracle);
        // One assigned oracle reaching the count threshold is enough to
        // latch conditionMet — keeps the fixture minimal.
        escrow.setOracleVerificationThreshold(1);
    }

    function _create(
        EscrowService.EscrowType t,
        EscrowService.ReleaseCondition c
    ) internal returns (uint256 id) {
        vm.prank(depositor);
        id = escrow.createEscrow(
            beneficiary,
            address(0),
            AMOUNT,
            t,
            c,
            0,
            "pin"
        );
    }

    function _metVerdict(uint256 id) internal {
        vm.prank(depositor);
        escrow.setReleaseCondition(id, keccak256("perf"), oracle, "proof");
        vm.prank(oracle);
        escrow.verifyCondition(id, true, 90);
    }

    /// Headline pin 1: a PerformanceMet escrow whose oracle panel voted
    /// "met" must not be refundable during oracleVerificationDelay —
    /// pre-fix the depositor's refund succeeded and the verified payout
    /// died. Dies on revert unfixed (the refund goes through).
    function test_PerformanceMetVerdictBlocksRefund() public {
        uint256 id = _create(
            EscrowService.EscrowType.ProtectedCompute,
            EscrowService.ReleaseCondition.PerformanceMet
        );
        _metVerdict(id);

        vm.prank(depositor);
        vm.expectRevert("Condition met, cannot refund");
        escrow.refundEscrow(id, "depositor changes mind");

        // The verified payout still lands once the delay elapses.
        vm.warp(block.timestamp + escrow.oracleVerificationDelay() + 1);
        vm.prank(beneficiary);
        escrow.releaseEscrow(id, "performance proven");
        assertGt(token.balanceOf(beneficiary), 0);
    }

    /// A "not met" verdict must NOT block the refund — the gate keys on
    /// conditionMet only, mirroring OracleVerified semantics.
    function test_PerformanceNotMetStillRefundable() public {
        uint256 id = _create(
            EscrowService.EscrowType.ProtectedCompute,
            EscrowService.ReleaseCondition.PerformanceMet
        );
        vm.prank(depositor);
        escrow.setReleaseCondition(id, keccak256("perf"), oracle, "proof");
        vm.prank(oracle);
        escrow.verifyCondition(id, false, 90);

        uint256 before_ = token.balanceOf(depositor);
        vm.prank(depositor);
        escrow.refundEscrow(id, "performance failed");
        assertGt(token.balanceOf(depositor), before_);
    }

    /// Headline pin 2: an approved-but-unexecuted emergency release must
    /// block refunds on ANY escrow type (emergency requests are
    /// per-escrow, not limited to Emergency-condition escrows). Pre-fix
    /// the depositor refunded mid-timelock and the arbiter-approved
    /// payout died. Dies on revert unfixed.
    function test_ApprovedEmergencyBlocksRefund() public {
        uint256 id = _create(
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.Manual
        );

        vm.prank(depositor);
        escrow.requestEmergencyRelease(id, "arbiter intervention");
        vm.prank(arb1);
        escrow.voteEmergencyRelease(id, true);
        vm.prank(arb2);
        escrow.voteEmergencyRelease(id, true);
        vm.prank(arb3);
        escrow.voteEmergencyRelease(id, true);

        vm.prank(depositor);
        vm.expectRevert("Emergency release approved, cannot refund");
        escrow.refundEscrow(id, "depositor changes mind");

        // The approved payout still executes after the timelock.
        vm.warp(block.timestamp + escrow.emergencyReleaseTimelock() + 1);
        escrow.executeEmergencyRelease(id);
        assertGt(token.balanceOf(beneficiary), 0);
    }

    /// Guard: an emergency request that expired unfinalized (no quorum,
    /// deadline passed, never approved) must not trap the depositor's
    /// refund.
    function test_ExpiredUnapprovedEmergencyStillRefundable() public {
        uint256 id = _create(
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.Manual
        );

        vm.prank(depositor);
        escrow.requestEmergencyRelease(id, "arbiter intervention");
        // One against-vote, then the deadline lapses unfinalized.
        vm.prank(arb1);
        escrow.voteEmergencyRelease(id, false);
        vm.warp(block.timestamp + escrow.emergencyReleaseDelay() + 1);

        uint256 before_ = token.balanceOf(depositor);
        vm.prank(depositor);
        escrow.refundEscrow(id, "vote expired");
        assertGt(token.balanceOf(depositor), before_);
    }
}
