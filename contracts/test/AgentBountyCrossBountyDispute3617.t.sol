// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3617:
 *  - disputeSubmission/resolveDispute never checked that the submission
 *    belongs to the bounty being disputed. A verified submission from
 *    bounty A could be disputed against bounty B: the #1469 participant
 *    gate passes on submission.submitter, the dispute fee is B's, and a
 *    reject-resolution then pays B's escrow to a non-participant.
 *  - The fix binds both entry points: the submission must exist and its
 *    bountyId must equal the bounty argument.
 */
contract AgentBountyCrossBountyDispute3617Test is Test {
    AIToken token;
    PerformanceVerifier pv;
    AgentBounty bounty;

    address owner = address(this);
    address creator = address(0xC1);
    address attacker = address(0x5B);
    address submitterB = address(0x5C);
    address verifier = address(0xE1);

    uint256 constant REWARD = 200 * 10 ** 18; // above BRONZE minimum

    function setUp() public {
        vm.warp(1 days + 1); // AIToken.mint needs lastMintTime + 1 day
        token = new AIToken(0);
        pv = new PerformanceVerifier(address(0x11), address(0x12), address(0x13));
        bounty = new AgentBounty(address(token), address(pv));

        bounty.authorizeCreator(creator);
        bounty.authorizeVerifier(verifier);

        token.mint(address(this), REWARD * 4);
        token.transfer(creator, REWARD * 4);
        vm.prank(creator);
        token.approve(address(bounty), type(uint256).max);
    }

    function _createBounty(uint256 minAccuracy) internal returns (uint256 bountyId) {
        vm.prank(creator);
        bountyId = bounty.createBounty(
            "t", "d", REWARD, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), minAccuracy, block.timestamp + 1 days, 5, false
        );
    }

    function _submit(uint256 bountyId, address who, uint256 accuracy) internal returns (uint256) {
        vm.prank(who);
        return bounty.submitBountySolution(bountyId, "", keccak256("perf"), accuracy, 1200);
    }

    function _verify(uint256 bountyId, uint256 submissionId) internal {
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, submissionId, true, verifier);
    }

    function test_DisputeSubmissionRejectsForeignSubmission() public {
        // Bounty A: verified submission that leaves A ACTIVE (90 < 99).
        uint256 bountyA = _createBounty(99);
        uint256 subA = _submit(bountyA, attacker, 90);
        _verify(bountyA, subA);

        // Bounty B: fresh ACTIVE escrow, no submissions of its own.
        uint256 bountyB = _createBounty(80);

        // The attacker is a participant only through subA — never of B.
        uint256 fee = (REWARD * bounty.disputeFeePercentage()) / 10000;
        vm.prank(creator);
        token.transfer(attacker, fee * 2);
        vm.prank(attacker);
        token.approve(address(bounty), fee * 2);

        uint256 attackerBefore = token.balanceOf(attacker);
        vm.prank(attacker);
        vm.expectRevert("Submission bounty mismatch");
        bounty.disputeSubmission(bountyB, subA, "cross-bounty freeze");

        // Nothing moved: no fee taken, B still ACTIVE, subA still VERIFIED.
        assertEq(token.balanceOf(attacker), attackerBefore);
        (,,,,, AgentBounty.BountyStatus bStatus,,,,,,,) = bounty.getBounty(bountyB);
        assertEq(uint256(bStatus), uint256(AgentBounty.BountyStatus.ACTIVE));
        (,,,,,, AgentBounty.SubmissionStatus sStatus,) = bounty.getSubmission(subA);
        assertEq(uint256(sStatus), uint256(AgentBounty.SubmissionStatus.VERIFIED));
    }

    function test_DisputeSubmissionRejectsUnknownSubmission() public {
        uint256 bountyB = _createBounty(80);
        uint256 missing = bounty.submissionCounter();

        vm.prank(creator);
        vm.expectRevert("Submission does not exist");
        bounty.disputeSubmission(bountyB, missing, "no such submission");
    }

    function test_ResolveDisputeRejectsUnknownSubmission() public {
        // Put B into DISPUTED legitimately so only the binding check can stop this.
        uint256 bountyB = _createBounty(99);
        uint256 subB = _submit(bountyB, submitterB, 90);
        _verify(bountyB, subB);
        vm.prank(creator);
        bounty.disputeSubmission(bountyB, subB, "legit dispute");

        uint256 missing = bounty.submissionCounter();
        vm.expectRevert("Submission does not exist");
        bounty.resolveDispute(bountyB, missing, false);
    }

    function test_ResolveDisputeRejectsForeignSubmission() public {
        // Bounty A: verified-open submission by the attacker (90 < 99).
        uint256 bountyA = _createBounty(99);
        uint256 subA = _submit(bountyA, attacker, 90);
        _verify(bountyA, subA);

        // Bounty B: verified-open submission by someone else (80 < 85).
        uint256 bountyB = _createBounty(85);
        uint256 subB = _submit(bountyB, submitterB, 80);
        _verify(bountyB, subB);

        // The creator is a participant of both bounties and disputes each
        // legitimately, leaving both bounties DISPUTED.
        vm.prank(creator);
        bounty.disputeSubmission(bountyA, subA, "dispute A");
        vm.prank(creator);
        bounty.disputeSubmission(bountyB, subB, "dispute B");

        // Resolving B against A's submission must not pay A's submitter B's
        // escrow: pre-fix 90 >= B.minAccuracy (85) completed B for attacker.
        uint256 attackerBefore = token.balanceOf(attacker);
        vm.expectRevert("Submission bounty mismatch");
        bounty.resolveDispute(bountyB, subA, false);
        assertEq(token.balanceOf(attacker), attackerBefore);
    }
}
