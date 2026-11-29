// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DisputeResolution.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3628 pins: an escalated round can never move funds — round 1's
/// _resolveDispute already ran the rental payout leg, so round 2 finds
/// di.resolved == true, skips the payout, and would only flip the recorded
/// winner while emitting DisputeResolved with an amount that never pays.
/// escalateDispute now refuses once the rental-side dispute is settled;
/// it stays available exactly when the money has NOT moved (failed payout
/// leg, or a panel-only dispute with no rental record).
contract DisputeEscalationPayoutGuard3628Test is Test {
    DisputeResolution disputes_;
    AIPowerRental rental;
    AIToken token;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address arb1 = makeAddr("arb1");
    address arb2 = makeAddr("arb2");
    address arb3 = makeAddr("arb3");
    address arb4 = makeAddr("arb4");
    address arb5 = makeAddr("arb5");
    address arb6 = makeAddr("arb6");
    uint256 agreementId;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        rental.authorizeProvider(provider);
        rental.authorizeConsumer(consumer);

        disputes_ = new DisputeResolution(address(rental), address(0xB1), address(0xB2));
        disputes_.authorizeArbitrator(arb1, 100);
        disputes_.authorizeArbitrator(arb2, 100);
        disputes_.authorizeArbitrator(arb3, 100);
        disputes_.authorizeArbitrator(arb4, 100);
        disputes_.authorizeArbitrator(arb5, 100);
        disputes_.authorizeArbitrator(arb6, 100);

        token.mint(consumer, 200e18);
        vm.prank(consumer);
        agreementId = rental.createRental(provider, consumer, 1 days, 100e18, "GPU", 1);
        vm.startPrank(consumer);
        token.approve(address(rental), 200e18);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(consumer);
        rental.startRental(agreementId);
        vm.stopPrank();
        vm.prank(provider);
        rental.disputeRental(agreementId, "bad service");

        vm.prank(provider);
        disputes_.fileDispute(agreementId, consumer, DisputeResolution.DisputeType.ServiceQuality, "bad service", keccak256("e"));
        rental.transferOwnership(address(disputes_));
    }

    function _panel(address a, address b, address c) internal pure returns (address[] memory arbs) {
        arbs = new address[](3);
        arbs[0] = a;
        arbs[1] = b;
        arbs[2] = c;
    }

    function _resolveRound1() internal {
        disputes_.assignArbitrators(0, _panel(arb1, arb2, arb3));
        vm.prank(arb1);
        disputes_.submitArbitrationVote(0, true, 60, "a");
        vm.prank(arb2);
        disputes_.submitArbitrationVote(0, true, 60, "b");
        vm.prank(arb3);
        disputes_.submitArbitrationVote(0, false, 60, "c");
    }

    /// The headline defect: round 1 paid the provider 100 AIT; the owner
    /// could still escalate, and round 2's resolution flipped the recorded
    /// winner while moving nothing.
    function test_EscalationForbiddenAfterPayout() public {
        _resolveRound1();
        // sanity: the round-1 payout leg ran and settled the rental record
        AIPowerRental.DisputeInfo memory di = rental.getDisputeInfo(agreementId);
        assertTrue(di.exists && di.resolved);
        assertGe(token.balanceOf(provider), 100e18);

        vm.expectRevert("Cannot escalate: rental payout already settled");
        disputes_.escalateDispute(0, "appeal");
    }

    /// When the payout leg FAILED (panel contract does not own the rental),
    /// the money never moved — the appeal must stay available, and round 2
    /// is the round that can still pay.
    function test_EscalationAllowedWhenPayoutFailed() public {
        // strip the panel contract's rental ownership BEFORE round 1 so
        // its resolveDispute call reverts inside the try/catch
        vm.prank(address(disputes_));
        rental.transferOwnership(address(this));

        _resolveRound1();
        AIPowerRental.DisputeInfo memory di = rental.getDisputeInfo(agreementId);
        assertTrue(di.exists && !di.resolved);

        disputes_.escalateDispute(0, "appeal");
        disputes_.assignArbitrators(0, _panel(arb4, arb5, arb6));
        vm.prank(arb4);
        disputes_.submitArbitrationVote(0, false, 70, "r2-a");
        vm.prank(arb5);
        disputes_.submitArbitrationVote(0, false, 70, "r2-b");
        vm.prank(arb6);
        disputes_.submitArbitrationVote(0, true, 70, "r2-c");

        (, , , , DisputeResolution.DisputeStatus st, , , , , , ) = disputes_.getDispute(0);
        assertEq(uint256(st), uint256(DisputeResolution.DisputeStatus.Resolved));
    }

    /// A dispute filed only on the panel (no rental-side record) has no
    /// escrow to protect — escalation stays allowed there too.
    ///
    /// #3631 superseded this scenario: fileDispute now requires the
    /// agreement to be RentalStatus.Disputed, which only disputeRental
    /// sets — and disputeRental always creates the rental-side record.
    /// A panel dispute therefore always has di.exists == true now; the
    /// !di.exists leg of the #3628 guard is defensive dead code. This
    /// test now pins that merged invariant instead.
    function test_EscalationAllowedWithoutRentalRecord() public {
        // second agreement that was never disputed on the rental side —
        // the panel cannot file on it at all anymore.
        vm.warp(block.timestamp + 1 days + 1);
        token.mint(consumer, 200e18);
        vm.prank(consumer);
        uint256 agreementId2 = rental.createRental(provider, consumer, 1 days, 100e18, "GPU", 1);
        vm.startPrank(consumer);
        token.approve(address(rental), 200e18);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(agreementId2);
        vm.startPrank(consumer);
        rental.startRental(agreementId2);
        vm.stopPrank();

        vm.prank(provider);
        vm.expectRevert("Agreement not disputed");
        disputes_.fileDispute(agreementId2, consumer, DisputeResolution.DisputeType.ServiceQuality, "panel only", keccak256("e2"));
    }
}
