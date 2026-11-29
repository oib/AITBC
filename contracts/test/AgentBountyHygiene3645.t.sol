// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3645 (AgentBounty hygiene):
 *  - verifySubmission accepted phantom submission ids (blank struct reads
 *    as PENDING/bountyId 0) — now requires _submissionId < submissionCounter.
 *  - Admin mutations (creator auth, fees, challenge period, tier
 *    requirements, fee recipient) emitted no events.
 *  - Bounty.winningSubmission was write-only — getBountyWinner exposes it.
 *  - getBountyStats().totalValueLocked counted COMPLETED (paid) bounties;
 *    it now tracks escrowed value only (ACTIVE/SUBMITTED/VERIFIED/DISPUTED).
 */
contract AgentBountyHygiene3645Test is Test {
    // Mirror declarations so expectEmit can encode the expected topics —
    // identical signatures produce identical event hashes.
    event CreatorAuthorized(address indexed creator);
    event CreatorRevoked(address indexed creator);
    event FeesUpdated(uint256 creationFeeBps, uint256 successFeeBps, uint256 platformFeeBps);
    event ChallengePeriodUpdated(uint256 challengePeriod);
    event TierRequirementUpdated(AgentBounty.BountyTier indexed tier, uint256 minimumReward);
    event FeeRecipientUpdated(address indexed feeRecipient);

    AIToken token;
    PerformanceVerifier pv;
    AgentBounty bounty;

    address owner = address(this);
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

        token.mint(address(this), REWARD * 10);
        token.transfer(creator, REWARD * 10);
        vm.prank(creator);
        token.approve(address(bounty), type(uint256).max);
    }

    function _createBounty() internal returns (uint256 bountyId) {
        vm.prank(creator);
        return bounty.createBounty(
            "t", "d", REWARD, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, block.timestamp + 3 days, 5, false
        );
    }

    function _submit(uint256 bountyId, address who) internal returns (uint256) {
        vm.prank(who);
        return bounty.submitBountySolution(bountyId, "", keccak256("perf"), 90, 1200);
    }

    function _verifyWin(uint256 bountyId, uint256 submissionId) internal {
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, submissionId, true, verifier);
    }

    function _stats() internal view returns (AgentBounty.BountyStats memory) {
        return bounty.getBountyStats();
    }

    /// A submission id beyond submissionCounter reads as a blank struct:
    /// status PENDING(0) and bountyId 0 — on bounty 0 every gate passed and
    /// the phantom was marked VERIFIED. Now it must revert.
    function test_VerifySubmissionRejectsPhantomId() public {
        uint256 bountyId = _createBounty(); // first bounty: id 0
        uint256 phantom = bounty.submissionCounter() + 1000;

        vm.prank(verifier);
        vm.expectRevert("Submission does not exist");
        bounty.verifySubmission(bountyId, phantom, true, verifier);
    }

    /// The recorded winner was unreachable — getBountyWinner exposes it.
    function test_GetBountyWinnerExposedAfterClaim() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        _verifyWin(bountyId, submissionId);

        assertEq(bounty.getBountyWinner(bountyId), address(0));

        vm.warp(block.timestamp + bounty.challengePeriod() + 1);
        bounty.claimBountyPayout(bountyId, submissionId);

        assertEq(bounty.getBountyWinner(bountyId), submitter);
    }

    /// Every admin mutation emits its event.
    function test_AdminMutationsEmitEvents() public {
        address newCreator = address(0xC9);
        address newFeeRecipient = address(0xF7);

        vm.expectEmit(true, true, true, true);
        emit CreatorAuthorized(newCreator);
        bounty.authorizeCreator(newCreator);

        vm.expectEmit(true, true, true, true);
        emit CreatorRevoked(newCreator);
        bounty.revokeCreator(newCreator);

        vm.expectEmit(true, true, true, true);
        emit FeesUpdated(60, 210, 110);
        bounty.updateFees(60, 210, 110);

        vm.expectEmit(true, true, true, true);
        emit ChallengePeriodUpdated(2 days);
        bounty.setChallengePeriod(2 days);

        vm.expectEmit(true, true, true, true);
        emit TierRequirementUpdated(AgentBounty.BountyTier.SILVER, 600 * 10 ** 18);
        bounty.updateTierRequirement(AgentBounty.BountyTier.SILVER, 600 * 10 ** 18);

        vm.expectEmit(true, true, true, true);
        emit FeeRecipientUpdated(newFeeRecipient);
        bounty.setFeeRecipient(newFeeRecipient);
    }

    /// totalValueLocked must equal escrowed value: a COMPLETED bounty paid
    /// out (drops out), a DISPUTED bounty still holds its escrow (stays).
    function test_TvlTracksEscrowedValueOnly() public {
        uint256 paidId = _createBounty();
        uint256 escrowedId = _createBounty();
        assertEq(_stats().totalValueLocked, REWARD * 2);

        // Complete the first bounty end-to-end.
        uint256 sub1 = _submit(paidId, submitter);
        _verifyWin(paidId, sub1);
        vm.warp(block.timestamp + bounty.challengePeriod() + 1);
        bounty.claimBountyPayout(paidId, sub1);
        assertEq(_stats().totalValueLocked, REWARD);

        // Second bounty: verify -> VERIFIED (still escrowed), then dispute
        // -> DISPUTED (still escrowed). Neither may drop out of TVL.
        uint256 sub2 = _submit(escrowedId, submitter);
        _verifyWin(escrowedId, sub2);
        assertEq(_stats().totalValueLocked, REWARD);

        vm.prank(creator);
        bounty.disputeSubmission(escrowedId, sub2, "looks wrong");
        assertEq(_stats().totalValueLocked, REWARD);
    }
}
