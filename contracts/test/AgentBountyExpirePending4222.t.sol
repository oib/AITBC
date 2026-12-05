// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #4222:
 *  - Limb 1: pause() blocks verifySubmission — the only path that clears
 *    a PENDING submission — while expireBounty kept reverting
 *    "Pending submissions exist", so a pause trapped the creator refund
 *    indefinitely (contradicting the documented "a pause can never trap
 *    creator refunds"). Fix: rejectStalePendingSubmission is not
 *    pause-gated; it lets an authorized verifier reject entries already
 *    past deadline + VERIFICATION_GRACE_PERIOD while paused.
 *  - Limb 2: expireBounty scanned bountySubmissions, which only grows
 *    (rejected submitters resubmit), so enough junk entries pushed the
 *    call past the block gas limit. Fix: O(1) pendingSubmissionCount.
 */
contract AgentBountyExpirePending4222Test is Test {
    AIToken token;
    PerformanceVerifier pv;
    AgentBounty bounty;

    address creator = address(0xC1);
    address submitter = address(0x5B);
    address verifier = address(0xE1);
    address rando = address(0x99);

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

    function _submit(uint256 bountyId, address who) internal returns (uint256) {
        vm.prank(who);
        return bounty.submitBountySolution(bountyId, "", keccak256("perf"), 90, 1200);
    }

    function _expireEligible() internal {
        vm.warp(block.timestamp + DEADLINE + 1 days + 1); // deadline + VERIFICATION_GRACE_PERIOD
    }

    function test_PauseCannotTrapCreatorRefund() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        _expireEligible();

        // Pause freezes verifySubmission — the pending entry cannot be
        // cleared the normal way.
        bounty.pause();
        vm.prank(verifier);
        vm.expectRevert("Pausable: paused");
        bounty.verifySubmission(bountyId, submissionId, false, verifier);
        vm.expectRevert("Pending submissions exist");
        bounty.expireBounty(bountyId);

        // The pause-safe stale reject clears it; expireBounty (never
        // pause-gated) then refunds the creator.
        vm.prank(verifier);
        bounty.rejectStalePendingSubmission(bountyId, submissionId);

        uint256 creatorBefore = token.balanceOf(creator);
        bounty.expireBounty(bountyId);
        assertEq(token.balanceOf(creator), creatorBefore + REWARD);
    }

    function test_RejectStalePendingSubmissionGates() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);

        // Fresh pending (verdict window still open) cannot be stale-rejected.
        vm.prank(verifier);
        vm.expectRevert("Submission verdict window still open");
        bounty.rejectStalePendingSubmission(bountyId, submissionId);

        _expireEligible();

        // Same auth gates as verifySubmission: non-verifiers rejected
        // outright; authorized verifiers who are bounty participants
        // (submitter/creator) rejected by the participant gate.
        bounty.authorizeVerifier(submitter);
        bounty.authorizeVerifier(creator);
        vm.prank(rando);
        vm.expectRevert("Not an authorized verifier");
        bounty.rejectStalePendingSubmission(bountyId, submissionId);
        vm.prank(submitter);
        vm.expectRevert("Submitter or creator cannot verify");
        bounty.rejectStalePendingSubmission(bountyId, submissionId);
        vm.prank(creator);
        vm.expectRevert("Submitter or creator cannot verify");
        bounty.rejectStalePendingSubmission(bountyId, submissionId);

        // Works unpaused too — it is a strict subset of verifySubmission(false).
        vm.prank(verifier);
        bounty.rejectStalePendingSubmission(bountyId, submissionId);
        assertEq(bounty.pendingSubmissionCount(bountyId), 0);

        // Non-pending entries cannot be re-rejected.
        vm.prank(verifier);
        vm.expectRevert("Submission not pending");
        bounty.rejectStalePendingSubmission(bountyId, submissionId);
    }

    function test_ExpireBountyGasDoesNotScaleWithDeadEntries() public {
        // 150 reject-resubmit cycles leave 150 dead array entries plus one
        // live PENDING — the pre-fix scan iterated all of them.
        uint256 bountyId = _createBounty();
        for (uint256 i = 0; i < 150; i++) {
            uint256 sid = _submit(bountyId, submitter);
            vm.prank(verifier);
            bounty.verifySubmission(bountyId, sid, false, verifier);
        }
        // 150 dead array entries plus the one live PENDING.
        uint256 pendingId = _submit(bountyId, submitter);
        _expireEligible();

        // Pending still blocks expiry — but in O(1), not O(entries).
        uint256 g = gasleft();
        vm.expectRevert("Pending submissions exist");
        bounty.expireBounty(bountyId);
        uint256 used = g - gasleft();
        assertLt(used, 150_000); // pre-fix: ~700k+ for 151 scanned entries

        // Clear it and expire — same bound on the success path.
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, pendingId, false, verifier);
        g = gasleft();
        bounty.expireBounty(bountyId);
        used = g - gasleft();
        assertLt(used, 150_000);
        assertGt(token.balanceOf(creator), 0);
    }

    function test_PendingCountTracksVerdicts() public {
        uint256 bountyId = _createBounty();
        // Sub-threshold accuracy: a verified-true verdict decrements the
        // counter without arming a payout, keeping the bounty ACTIVE so
        // expireBounty can run at the end.
        vm.prank(submitter);
        uint256 s1 = bounty.submitBountySolution(bountyId, "", keccak256("perf"), 50, 1200);
        uint256 s2 = _submit(bountyId, address(0x77));
        assertEq(bounty.pendingSubmissionCount(bountyId), 2);

        vm.prank(verifier);
        bounty.verifySubmission(bountyId, s1, true, verifier);
        assertEq(bounty.pendingSubmissionCount(bountyId), 1);

        _expireEligible();
        vm.prank(verifier);
        bounty.rejectStalePendingSubmission(bountyId, s2);
        assertEq(bounty.pendingSubmissionCount(bountyId), 0);

        uint256 creatorBefore = token.balanceOf(creator);
        bounty.expireBounty(bountyId);
        assertEq(token.balanceOf(creator), creatorBefore + REWARD);
    }
}
