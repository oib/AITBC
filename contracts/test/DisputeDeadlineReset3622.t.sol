// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DisputeResolution.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3622 pins: arbitrationDeadline is fixed at filing and was never reset
/// by assignArbitrators, so a panel assigned after filing+10d could not
/// vote ("Deadline passed") and any caller could resolve on zero votes —
/// a respondent win that on a first round pays the whole escrowed deposit
/// back to the consumer-respondent. The deadline now restarts at each
/// panel assignment, including the post-escalation re-assignment.
contract DisputeDeadlineReset3622Test is Test {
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

    function _deadline(uint256 disputeId) internal view returns (uint256) {
        (, uint256 dl, , , , ) = disputes_.getDisputeDeadlines(disputeId);
        return dl;
    }

    /// The headline repro: assignment on day 11 (original deadline day 10)
    /// used to leave the panel unable to vote and let anyone resolve on
    /// zero votes for the respondent.
    function test_LateAssignmentGetsFreshVotingWindow() public {
        uint256 filedAt = block.timestamp;
        // original deadline: filing + 3d evidence + 7d arbitration
        assertEq(_deadline(0), filedAt + 3 days + 7 days);

        vm.warp(filedAt + 11 days); // past the filing-time deadline
        uint256 assignedAt = block.timestamp;
        disputes_.assignArbitrators(0, _panel(arb1, arb2, arb3));

        // deadline restarted at assignment
        assertEq(_deadline(0), assignedAt + disputes_.arbitrationPeriod());

        // the new panel CAN vote — before the fix this reverted "Deadline passed"
        vm.prank(arb1);
        disputes_.submitArbitrationVote(0, true, 80, "late but valid");

        // and nobody can zero-vote resolve inside the fresh window
        vm.expectRevert("Deadline has not passed");
        disputes_.resolveDisputeAfterDeadline(0);

        // once the fresh window lapses the deadline path still works
        vm.warp(assignedAt + disputes_.arbitrationPeriod() + 1);
        disputes_.resolveDisputeAfterDeadline(0);
        (, , , , DisputeResolution.DisputeStatus st, , , , , , ) = disputes_.getDispute(0);
        assertEq(uint256(st), uint256(DisputeResolution.DisputeStatus.Resolved));
    }

    /// An escalated round re-assigns through the same function — the
    /// deadline must restart there too, or the appeal can never be voted.
    function test_EscalatedRoundGetsFreshDeadline() public {
        uint256 filedAt = block.timestamp;
        // #3628: escalation is only legal while the rental payout is
        // unsettled — break the payout leg (the panel contract no longer
        // owns the rental) so round-1 resolution records the winner
        // without moving funds, exactly the path where appeal stays open.
        vm.prank(address(disputes_));
        rental.transferOwnership(address(this));
        disputes_.assignArbitrators(0, _panel(arb1, arb2, arb3));
        vm.prank(arb1);
        disputes_.submitArbitrationVote(0, true, 60, "a");
        vm.prank(arb2);
        disputes_.submitArbitrationVote(0, true, 60, "b");
        vm.prank(arb3);
        disputes_.submitArbitrationVote(0, false, 60, "c");

        // escalate long after the original deadline would have passed
        vm.warp(filedAt + 30 days);
        disputes_.escalateDispute(0, "appeal");
        uint256 reassignedAt = block.timestamp;
        disputes_.assignArbitrators(0, _panel(arb4, arb5, arb6));

        assertEq(_deadline(0), reassignedAt + disputes_.arbitrationPeriod());

        // round-2 panel votes — before the fix every vote reverted
        vm.prank(arb4);
        disputes_.submitArbitrationVote(0, true, 70, "r2-a");
        vm.prank(arb5);
        disputes_.submitArbitrationVote(0, true, 70, "r2-b");
        vm.prank(arb6);
        disputes_.submitArbitrationVote(0, false, 70, "r2-c");

        (, , , , DisputeResolution.DisputeStatus st, , , , , , ) = disputes_.getDispute(0);
        assertEq(uint256(st), uint256(DisputeResolution.DisputeStatus.Resolved));
    }

    /// A prompt assignment still gets a full arbitrationPeriod of voting
    /// time measured from assignment (the panel cannot vote before it is
    /// seated anyway, so the filing-relative tail added nothing).
    function test_PromptAssignmentDeadlineIsAssignPlusPeriod() public {
        uint256 assignedAt = block.timestamp;
        disputes_.assignArbitrators(0, _panel(arb1, arb2, arb3));
        assertEq(_deadline(0), assignedAt + disputes_.arbitrationPeriod());
    }
}
