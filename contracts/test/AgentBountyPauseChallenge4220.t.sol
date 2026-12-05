// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #4220: pause() blocks disputeSubmission but the winner-payout
 * challenge deadline kept running on wall-clock time — a pause longer than
 * the remaining window ended disputability and the winner was claimable
 * the moment the contract unpaused. The challenge window now excludes
 * paused time (totalPausedDuration + per-payout baseline).
 */
contract AgentBountyPauseChallenge4220Test is Test {
    AIToken token;
    PerformanceVerifier pv;
    AgentBounty bounty;

    address owner = address(this);
    address creator = address(0xC1);
    address submitter = address(0x5B);
    address verifier = address(0xE1);
    address rando = address(0xE2);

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

    function _verifiedPendingPayout() internal returns (uint256 bountyId, uint256 submissionId, uint256 deadline) {
        vm.prank(creator);
        bountyId = bounty.createBounty(
            "t", "d", REWARD, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, block.timestamp + 1 days, 5, false
        );
        vm.prank(submitter);
        submissionId = bounty.submitBountySolution(bountyId, "", keccak256("perf"), 90, 1200);
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, submissionId, true, verifier);
        deadline = bounty.payoutChallengeDeadline(submissionId);
    }

    function _bountyStatus(uint256 bountyId) internal view returns (AgentBounty.BountyStatus) {
        (,,,,, AgentBounty.BountyStatus status,,,,,,,) = bounty.getBounty(bountyId);
        return status;
    }

    /// The audit's scenario: a 3-day pause must not consume the 24 h
    /// dispute window — after unpause the creator can still dispute, and
    /// the payout only becomes claimable after a full unpaused window.
    function test_PauseDoesNotConsumeChallengeWindow() public {
        (uint256 bountyId, uint256 submissionId, uint256 deadline) = _verifiedPendingPayout();

        // One hour of the window elapses, then a 3-day pause.
        vm.warp(block.timestamp + 1 hours);
        bounty.pause();
        vm.warp(block.timestamp + 3 days);
        bounty.unpause();

        // Wall clock is now far past the stored deadline, but the stored
        // deadline itself is untouched — the effective window moved.
        assertGt(block.timestamp, deadline);
        assertEq(bounty.payoutChallengeDeadline(submissionId), deadline);
        assertEq(bounty.totalPausedDuration(), 3 days);

        // Claim must still refuse: only ~1 h + ε of unpaused window ran.
        vm.expectRevert("Challenge period not over");
        bounty.claimBountyPayout(bountyId, submissionId);

        // The dispute window is alive: the creator disputes successfully.
        uint256 fee = (REWARD * bounty.disputeFeePercentage()) / 10000;
        vm.prank(creator);
        token.approve(address(bounty), fee * 2);
        vm.prank(creator);
        bounty.disputeSubmission(bountyId, submissionId, "pause ate my window");
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.DISPUTED));

        // Reject the dispute: payout re-arms at the ORIGINAL deadline and
        // the pause extension still applies.
        bounty.resolveDispute(bountyId, submissionId, false);
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.VERIFIED));
        assertEq(bounty.payoutChallengeDeadline(submissionId), deadline);

        // Effective claimable time = original deadline + paused duration.
        uint256 effectiveDeadline = deadline + 3 days;
        vm.warp(effectiveDeadline - 1);
        vm.expectRevert("Challenge period not over");
        vm.prank(rando);
        bounty.claimBountyPayout(bountyId, submissionId);

        vm.warp(effectiveDeadline);
        vm.prank(rando);
        bounty.claimBountyPayout(bountyId, submissionId);
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.COMPLETED));
    }

    /// claimBountyPayout honors the same extension: a pause that ends
    /// after the stored deadline still blocks the claim until the
    /// unpaused window actually completes.
    function test_ClaimWaitsOutPausedTime() public {
        (uint256 bountyId, uint256 submissionId, uint256 deadline) = _verifiedPendingPayout();

        // Pause begins 1 h before the deadline and lasts 2 days — the
        // stored deadline passes entirely inside the pause.
        vm.warp(deadline - 1 hours);
        bounty.pause();
        vm.warp(deadline + 2 days);
        bounty.unpause();

        // Wall clock is past deadline + the pause, but unpaused window
        // time is only ~1 h — claim must refuse.
        vm.expectRevert("Challenge period not over");
        bounty.claimBountyPayout(bountyId, submissionId);

        // Full unpaused window ends at deadline + pause duration.
        vm.warp(deadline + 2 days + 1 hours);
        bounty.claimBountyPayout(bountyId, submissionId);
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.COMPLETED));
    }

    /// A pause that ends BEFORE the payout is armed must not extend the
    /// window — the baseline pins paused time at arm time.
    function test_PauseBeforeArmingDoesNotExtend() public {
        bounty.pause();
        vm.warp(block.timestamp + 2 days);
        bounty.unpause();
        assertEq(bounty.totalPausedDuration(), 2 days);

        (, uint256 submissionId, uint256 deadline) = _verifiedPendingPayout();

        // No further pauses: claim opens at the plain stored deadline.
        vm.warp(deadline - 1);
        vm.expectRevert("Challenge period not over");
        bounty.claimBountyPayout(0, submissionId);
        vm.warp(deadline);
        bounty.claimBountyPayout(0, submissionId);
        assertGt(deadline, block.timestamp - bounty.challengePeriod());
    }
}
