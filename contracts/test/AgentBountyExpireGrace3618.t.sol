// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3618:
 *  - expireBounty refunded the creator one second after the deadline even
 *    while a qualifying submission was still PENDING — the valid submitter
 *    could never be paid and anyone (including the creator) could void the
 *    bounty.
 *  - The fix adds VERIFICATION_GRACE_PERIOD (1 day) after the deadline and
 *    refuses expiry while any submission for the bounty is PENDING.
 */
contract AgentBountyExpireGrace3618Test is Test {
    AIToken token;
    PerformanceVerifier pv;
    AgentBounty bounty;

    address owner = address(this);
    address creator = address(0xC1);
    address submitter = address(0x5B);
    address verifier = address(0xE1);

    uint256 constant REWARD = 200 * 10 ** 18; // above BRONZE minimum
    uint256 constant DEADLINE = 1 days;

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

    function _createBounty() internal returns (uint256 bountyId) {
        vm.prank(creator);
        bountyId = bounty.createBounty(
            "t", "d", REWARD, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, block.timestamp + DEADLINE, 5, false
        );
    }

    function _submit(uint256 bountyId, uint256 accuracy) internal returns (uint256) {
        vm.prank(submitter);
        return bounty.submitBountySolution(bountyId, "", keccak256("perf"), accuracy, 1200);
    }

    function test_ExpireRevertsWithinGracePeriod() public {
        uint256 bountyId = _createBounty();

        // Past the deadline but inside the verification grace window.
        vm.warp(block.timestamp + DEADLINE + 1 hours);
        vm.expectRevert("Verification grace not passed");
        bounty.expireBounty(bountyId);
    }

    function test_ExpireRevertsWhileSubmissionPending() public {
        uint256 bountyId = _createBounty();
        _submit(bountyId, 90); // qualifying accuracy, still PENDING

        // Well past deadline + grace: the pending entry must still block expiry.
        vm.warp(block.timestamp + DEADLINE + 1 days + 1);
        vm.expectRevert("Pending submissions exist");
        bounty.expireBounty(bountyId);
    }

    function test_CreatorCannotVoidPendingWinner() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, 90);

        vm.warp(block.timestamp + DEADLINE + 1 days + 1);

        // The creator (or anyone) must not be able to refund the reward out
        // from under the pending submission.
        vm.prank(creator);
        vm.expectRevert("Pending submissions exist");
        bounty.expireBounty(bountyId);

        // The verifier can still settle it and the submitter gets paid.
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, submissionId, true, verifier);
        // #3625 integration: the winning verification arms the payout;
        // claim after the challenge period. Paid minus platform fees —
        // the point is the submitter is paid at all.
        vm.warp(bounty.payoutChallengeDeadline(submissionId));
        bounty.claimBountyPayout(bountyId, submissionId);
        assertGt(token.balanceOf(submitter), 0);
    }

    function test_ExpireSucceedsAfterPendingRejected() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, 10); // below minAccuracy

        vm.warp(block.timestamp + DEADLINE + 1 days + 1);

        // Verifier rejects the pending submission — expiry unblocks and the
        // creator is refunded.
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, submissionId, false, verifier);

        uint256 creatorBefore = token.balanceOf(creator);
        bounty.expireBounty(bountyId);
        assertEq(token.balanceOf(creator), creatorBefore + REWARD);
    }

    function test_ExpireSucceedsWithNoSubmissions() public {
        uint256 bountyId = _createBounty();

        vm.warp(block.timestamp + DEADLINE + 1 days + 1);

        uint256 creatorBefore = token.balanceOf(creator);
        bounty.expireBounty(bountyId);
        assertEq(token.balanceOf(creator), creatorBefore + REWARD);
        (,,,,, AgentBounty.BountyStatus status,,,,,,,) = bounty.getBounty(bountyId);
        assertEq(uint256(status), uint256(AgentBounty.BountyStatus.EXPIRED));
    }
}
