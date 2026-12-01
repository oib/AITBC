// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3625:
 *  - A verified winning submission used to pay out inside
 *    verifySubmission, so disputeSubmission's VERIFIED+bounty-ACTIVE
 *    requirement could never target a real payout — a dispute's only
 *    effect was freezing a non-paying sub-threshold verification.
 *  - The fix holds the winner payout for challengePeriod measured from
 *    verification time (bounty VERIFIED, payoutChallengeDeadline set),
 *    lets disputes target that pending payout, and pays it via the
 *    permissionless claimBountyPayout once the period ends.
 */
contract AgentBountyChallengePeriod3625Test is Test {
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

    function _bountyStatus(uint256 bountyId) internal view returns (AgentBounty.BountyStatus) {
        (,,,,, AgentBounty.BountyStatus status,,,,,,,) = bounty.getBounty(bountyId);
        return status;
    }

    function test_VerifyHoldsPayoutForChallengePeriod() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        uint256 submitterBefore = token.balanceOf(submitter);

        _verify(bountyId, submissionId);

        // Payout is pending, not paid: deadline is verification time +
        // challengePeriod and the winner's balance is untouched.
        uint256 claimableAt = bounty.payoutChallengeDeadline(submissionId);
        assertEq(claimableAt, block.timestamp + bounty.challengePeriod());
        assertEq(token.balanceOf(submitter), submitterBefore);
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.VERIFIED));
    }

    function test_ClaimBeforeDeadlineReverts_AfterDeadlinePays() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        _verify(bountyId, submissionId);
        uint256 claimableAt = bounty.payoutChallengeDeadline(submissionId);

        vm.warp(claimableAt - 1);
        vm.expectRevert("Challenge period not over");
        bounty.claimBountyPayout(bountyId, submissionId);

        // Permissionless: a third party can trigger the payout.
        vm.warp(claimableAt);
        vm.prank(rando);
        bounty.claimBountyPayout(bountyId, submissionId);

        // 2% success + 1% platform fee: winner gets 97% of the reward.
        assertEq(token.balanceOf(submitter), REWARD - (REWARD * 300) / 10000);
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.COMPLETED));
        assertEq(bounty.payoutChallengeDeadline(submissionId), 0);
    }

    function test_PendingPayoutIsDisputable_UpholdForfeitsIt() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        _verify(bountyId, submissionId);
        uint256 claimableAt = bounty.payoutChallengeDeadline(submissionId);

        // Fund the disputer (the submitter) for the dispute fee — transfer
        // from the pre-funded creator; a fresh mint would need a +1 day
        // warp that lands past the challenge deadline.
        uint256 fee = (REWARD * bounty.disputeFeePercentage()) / 10000;
        vm.prank(creator);
        token.transfer(submitter, fee * 2);
        vm.prank(submitter);
        token.approve(address(bounty), fee * 2);

        uint256 submitterBefore = token.balanceOf(submitter);
        vm.prank(submitter);
        bounty.disputeSubmission(bountyId, submissionId, "verification was wrong");

        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.DISPUTED));
        // Dispute fee pulled from the disputer.
        assertEq(token.balanceOf(submitter), submitterBefore - fee);

        // Owner upholds: payout forfeit, bounty reopens ACTIVE, deadline cleared.
        bounty.resolveDispute(bountyId, submissionId, true);

        assertEq(bounty.payoutChallengeDeadline(submissionId), 0);
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.ACTIVE));
        (,,,,,, AgentBounty.SubmissionStatus subStatus,) = bounty.getSubmission(submissionId);
        assertEq(uint256(subStatus), uint256(AgentBounty.SubmissionStatus.REJECTED));

        // Nothing can be claimed anymore.
        vm.warp(claimableAt + 1 days);
        vm.expectRevert("No payout pending");
        bounty.claimBountyPayout(bountyId, submissionId);
    }

    function test_PendingPayoutDispute_RejectedRestoresOriginalDeadline() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        _verify(bountyId, submissionId);
        uint256 claimableAt = bounty.payoutChallengeDeadline(submissionId);

        // The creator already holds funds — approve the dispute fee pull.
        uint256 fee = (REWARD * bounty.disputeFeePercentage()) / 10000;
        vm.prank(creator);
        token.approve(address(bounty), fee * 2);

        vm.prank(creator);
        bounty.disputeSubmission(bountyId, submissionId, "unfair challenge");
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.DISPUTED));

        // Owner rejects the dispute: the submission stands and the payout
        // stays claimable at its ORIGINAL deadline — the dispute round
        // does not extend the challenge period.
        bounty.resolveDispute(bountyId, submissionId, false);

        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.VERIFIED));
        assertEq(bounty.payoutChallengeDeadline(submissionId), claimableAt);

        vm.warp(claimableAt);
        bounty.claimBountyPayout(bountyId, submissionId);
        assertEq(token.balanceOf(submitter), REWARD - (REWARD * 300) / 10000);
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.COMPLETED));
    }

    function test_PauseBlocksClaimUntilUnpaused() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        _verify(bountyId, submissionId);
        uint256 claimableAt = bounty.payoutChallengeDeadline(submissionId);
        vm.warp(claimableAt);

        // Integration with #3619: pause would otherwise block the dispute
        // challenge while still letting the challenged payout leave.
        bounty.pause();
        vm.expectRevert("Pausable: paused");
        bounty.claimBountyPayout(bountyId, submissionId);

        bounty.unpause();
        bounty.claimBountyPayout(bountyId, submissionId);
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.COMPLETED));
    }

    function test_DisputeAfterChallengePeriodOverReverts() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        _verify(bountyId, submissionId);
        uint256 claimableAt = bounty.payoutChallengeDeadline(submissionId);

        // Past the deadline the payout is claimable — disputing it would
        // race the claim, so the window is closed.
        vm.warp(claimableAt + 1);
        vm.prank(creator);
        vm.expectRevert("Challenge period over");
        bounty.disputeSubmission(bountyId, submissionId, "too late");
    }

    function test_NonParticipantCannotDisputePendingPayout() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        _verify(bountyId, submissionId);

        // Rando fails the participant gate before any fee is pulled, so
        // no funding is needed.
        vm.prank(rando);
        vm.expectRevert("Only bounty participants can dispute");
        bounty.disputeSubmission(bountyId, submissionId, "grief the payout");
    }

    function test_SubThresholdVerificationKeepsLegacyDisputePath() public {
        // minAccuracy 95 > submitted 90: verified but no payout pending —
        // the bounty stays ACTIVE and the legacy 24 h submission window
        // still applies.
        vm.prank(creator);
        uint256 bountyId = bounty.createBounty(
            "t", "d", REWARD, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 95, block.timestamp + 1 days, 5, false
        );
        uint256 submissionId = _submit(bountyId, submitter);
        _verify(bountyId, submissionId);

        assertEq(bounty.payoutChallengeDeadline(submissionId), 0);
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.ACTIVE));

        // The creator already holds funds — approve the dispute fee pull.
        uint256 fee = (REWARD * bounty.disputeFeePercentage()) / 10000;
        vm.prank(creator);
        token.approve(address(bounty), fee * 2);
        vm.prank(creator);
        bounty.disputeSubmission(bountyId, submissionId, "wrong verdict");
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.DISPUTED));

        // Rejecting the dispute on a sub-threshold verification restores
        // ACTIVE with no payout armed.
        bounty.resolveDispute(bountyId, submissionId, false);
        assertEq(uint256(_bountyStatus(bountyId)), uint256(AgentBounty.BountyStatus.ACTIVE));
        assertEq(bounty.payoutChallengeDeadline(submissionId), 0);
    }

    function test_ChallengePeriodSetterIsOwnerOnlyAndBounded() public {
        vm.expectRevert("Ownable: caller is not the owner");
        vm.prank(creator);
        bounty.setChallengePeriod(2 days);

        vm.expectRevert("Invalid challenge period");
        bounty.setChallengePeriod(30 minutes);
        vm.expectRevert("Invalid challenge period");
        bounty.setChallengePeriod(31 days);

        bounty.setChallengePeriod(2 days);
        assertEq(bounty.challengePeriod(), 2 days);
    }
}
