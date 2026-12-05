// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #4220:
 *  - pause() blocks disputeSubmission but payoutChallengeDeadline kept
 *    running on wall-clock time, so a pause longer than the remaining
 *    challenge window ended the dispute period and left the winner
 *    claimable the moment the contract unpaused.
 *  - The fix measures challenge deadlines in UNPAUSED time: each armed
 *    deadline records totalPausedSeconds at arming time and the effective
 *    deadline extends by exactly the pause time accrued while the window
 *    was open — pauses before arming do not stretch it.
 */
contract AgentBountyPauseChallengeWindow4220Test is Test {
    AIToken token;
    PerformanceVerifier pv;
    AgentBounty bounty;

    address creator = address(0xC1);
    address submitter = address(0x5B);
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

    function _createBounty() internal returns (uint256 bountyId) {
        vm.prank(creator);
        bountyId = bounty.createBounty(
            "t", "d", REWARD, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, block.timestamp + 1 days, 5, false
        );
    }

    function _submit(uint256 bountyId, address who) internal returns (uint256) {
        vm.prank(who);
        return bounty.submitBountySolution(bountyId, "", keccak256("perf"), 90, 1200);
    }

    function _verify(uint256 bountyId, uint256 submissionId) internal {
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, submissionId, true, verifier);
    }

    function test_PauseExtendsChallengeDeadline() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        _verify(bountyId, submissionId);
        uint256 claimableAt = bounty.payoutChallengeDeadline(submissionId);

        // A 3-day pause fully covers the remaining 24 h window — pre-fix
        // the raw deadline passed during the pause and the winner became
        // claimable at unpause+1s.
        bounty.pause();
        vm.warp(block.timestamp + 3 days);
        bounty.unpause();

        // Now = verify + 3 days > raw claimableAt. Pre-fix the winner
        // could claim immediately; post-fix the pause extended the window
        // and the claim still reverts.
        vm.expectRevert("Challenge period not over");
        bounty.claimBountyPayout(bountyId, submissionId);

        // A dispute filed in the extended window is accepted (the stored
        // deadline keeps its raw value — only the effective one moved).
        assertEq(bounty.payoutChallengeDeadline(submissionId), claimableAt);
        uint256 fee = (REWARD * bounty.disputeFeePercentage()) / 10000;
        vm.prank(creator);
        token.approve(address(bounty), fee);
        vm.prank(creator);
        bounty.disputeSubmission(bountyId, submissionId, "pause ate my window");

        // Owner rejects the dispute: the pending payout keeps its deadline
        // and is claimable at claimableAt + 3 days of accrued pause.
        bounty.resolveDispute(bountyId, submissionId, false);
        vm.warp(claimableAt + 3 days + 1);
        bounty.claimBountyPayout(bountyId, submissionId);
        assertGt(token.balanceOf(submitter), 0);
    }

    function test_PauseBeforeArmingDoesNotExtend() public {
        // A pause that ended BEFORE the payout was armed must not stretch
        // this window — only pause time accrued while it was open counts.
        bounty.pause();
        vm.warp(block.timestamp + 2 days);
        bounty.unpause();

        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        _verify(bountyId, submissionId);
        uint256 claimableAt = bounty.payoutChallengeDeadline(submissionId);

        // claimableAt is verification_time + 24 h; the earlier 2-day pause
        // is already inside totalPausedSeconds at arming (base == total),
        // so the effective deadline equals the raw one.
        vm.warp(claimableAt);
        bounty.claimBountyPayout(bountyId, submissionId);
        assertGt(token.balanceOf(submitter), 0);
    }

    function test_DisputeWindowSurvivesPauseEndingBeforeDeadline() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        _verify(bountyId, submissionId);
        uint256 claimableAt = bounty.payoutChallengeDeadline(submissionId);

        // Short pause entirely inside the window: deadline extends by
        // exactly the paused span.
        bounty.pause();
        vm.warp(block.timestamp + 1 days);
        bounty.unpause();

        vm.warp(claimableAt + 1 days - 1);
        vm.expectRevert("Challenge period not over");
        bounty.claimBountyPayout(bountyId, submissionId);

        vm.warp(claimableAt + 1 days);
        bounty.claimBountyPayout(bountyId, submissionId);
        assertGt(token.balanceOf(submitter), 0);
    }
}
