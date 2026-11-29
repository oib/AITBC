// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DisputeResolution.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3630 pins: submitArbitrationVote bounded confidence only above
/// (<= 100, #1108). A 0-weight vote still counted toward the panel and
/// triggered auto-resolution, so a unanimous zero-confidence slate for
/// the initiator resolved for the RESPONDENT (0 > 0 is false) — and the
/// respondent was paid the whole escrowed deposit. Confidence must now
/// be > 0; the weighted comparison then behaves as intended.
contract DisputeZeroConfidence3630Test is Test {
    DisputeResolution disputes_;
    AIPowerRental rental;
    AIToken token;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address arb1 = makeAddr("arb1");
    address arb2 = makeAddr("arb2");
    address arb3 = makeAddr("arb3");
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

        address[] memory arbs = new address[](3);
        arbs[0] = arb1; arbs[1] = arb2; arbs[2] = arb3;
        disputes_.assignArbitrators(0, arbs);
    }

    /// The repro shape: every panel vote at confidence 0 used to land and
    /// auto-resolve for the respondent on a unanimous initiator slate.
    function test_ZeroConfidenceVoteRejected() public {
        vm.prank(arb1);
        vm.expectRevert("Confidence must be positive");
        disputes_.submitArbitrationVote(0, true, 0, "no conviction");
    }

    /// With the floor in place the weighted rule works: a unanimous
    /// initiator slate at minimal positive confidence wins and the
    /// provider is paid — the outcome the zero-confidence slate used to
    /// invert.
    function test_UnanimousInitiatorMinimalConfidenceWins() public {
        vm.prank(arb1);
        disputes_.submitArbitrationVote(0, true, 1, "a");
        vm.prank(arb2);
        disputes_.submitArbitrationVote(0, true, 1, "b");
        vm.prank(arb3);
        disputes_.submitArbitrationVote(0, true, 1, "c");

        (, , , , DisputeResolution.DisputeStatus st, , , , , , ) = disputes_.getDispute(0);
        assertEq(uint256(st), uint256(DisputeResolution.DisputeStatus.Resolved));
        // provider filed and won -> escrowed price paid to provider
        assertGe(token.balanceOf(provider), 100e18);
    }

    /// A single low-confidence dissent can no longer be outvoted into
    /// irrelevance by zero-weight votes — every cast vote carries weight.
    function test_MixedConfidenceMajorityWins() public {
        vm.prank(arb1);
        disputes_.submitArbitrationVote(0, true, 1, "a");
        vm.prank(arb2);
        disputes_.submitArbitrationVote(0, true, 1, "b");
        vm.prank(arb3);
        disputes_.submitArbitrationVote(0, false, 100, "c");

        // weighted: initiator 2 vs respondent 100 -> respondent wins on
        // weight, which is the DESIGNED confidence semantics (#1108)
        (, , , , DisputeResolution.DisputeStatus st, , , , , , ) = disputes_.getDispute(0);
        assertEq(uint256(st), uint256(DisputeResolution.DisputeStatus.Resolved));
        // respondent (consumer) won -> refund leg; provider keeps nothing
        assertEq(token.balanceOf(provider), 0);
    }
}
