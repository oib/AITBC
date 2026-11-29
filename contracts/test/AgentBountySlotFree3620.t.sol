// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3620:
 *  - submission slots were free and never freed: submitBountySolution
 *    incremented bounty.submissionCount and latched hasSubmitted forever,
 *    so a sybil set could fill maxSubmissions with submissions the verifier
 *    rejects and lock every honest rival out of the bounty.
 *  - Rejection — via verifySubmission(!_verified) or an upheld dispute —
 *    must decrement submissionCount and clear hasSubmitted so the slot is
 *    reusable and the rejected submitter may resubmit.
 *  - Verified (live) submissions keep their slot.
 */
contract AgentBountySlotFree3620Test is Test {
    AIToken token;
    PerformanceVerifier pv;
    AgentBounty bounty;

    address owner = address(this);
    address creator = address(0xC1);
    address verifier = address(0xE1);
    address sybil1 = address(0x51);
    address sybil2 = address(0x52);
    address honest = address(0x48);

    uint256 constant REWARD = 200 * 10 ** 18; // above BRONZE minimum

    function setUp() public {
        vm.warp(1 days + 1); // AIToken.mint needs lastMintTime + 1 day
        token = new AIToken(0);
        pv = new PerformanceVerifier(address(0x11), address(0x12), address(0x13));
        bounty = new AgentBounty(address(token), address(pv));

        bounty.authorizeCreator(creator);
        bounty.authorizeVerifier(verifier);

        token.mint(address(this), REWARD * 8);
        token.transfer(creator, REWARD * 4);
        token.transfer(sybil1, REWARD);
        token.transfer(sybil2, REWARD);
        token.transfer(honest, REWARD);
        vm.startPrank(creator);
        token.approve(address(bounty), type(uint256).max);
        vm.stopPrank();
        address[4] memory payers = [sybil1, sybil2, honest, address(0)];
        for (uint256 i = 0; i < 3; i++) {
            vm.prank(payers[i]);
            token.approve(address(bounty), type(uint256).max);
        }
    }

    function _createBounty(uint256 maxSubs) internal returns (uint256 bountyId) {
        vm.prank(creator);
        bountyId = bounty.createBounty(
            "t", "d", REWARD, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, block.timestamp + 1 days, maxSubs, false
        );
    }

    function _submit(uint256 bountyId, address who) internal returns (uint256) {
        vm.prank(who);
        return bounty.submitBountySolution(bountyId, "", keccak256("perf"), 90, 1200);
    }

    function _submissionCount(uint256 bountyId) internal view returns (uint256) {
        (, , , , , , , , , , , uint256 count,) = bounty.getBounty(bountyId);
        return count;
    }

    function testRejectedSubmissionsFreeSlotsForHonestRival() public {
        // Headline attack: maxSubmissions=2, a sybil pair fills both slots,
        // the verifier rejects both as junk — the honest rival must get in.
        uint256 bountyId = _createBounty(2);
        uint256 s1 = _submit(bountyId, sybil1);
        uint256 s2 = _submit(bountyId, sybil2);
        assertEq(_submissionCount(bountyId), 2);

        // Full: an honest rival cannot submit while the slots are burned.
        vm.prank(honest);
        vm.expectRevert("Max submissions reached");
        bounty.submitBountySolution(bountyId, "", keccak256("perf"), 90, 1200);

        // Verifier rejects both sybil submissions.
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, s1, false, verifier);
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, s2, false, verifier);

        assertEq(_submissionCount(bountyId), 0);

        // Honest rival now gets a slot.
        uint256 honestId = _submit(bountyId, honest);
        assertEq(_submissionCount(bountyId), 1);
        (, , , , , , , , , , , uint256 countAfter,) = bounty.getBounty(bountyId);
        assertEq(countAfter, 1);
        assertTrue(honestId < bounty.submissionCounter());
    }

    function testRejectedSubmitterMayResubmit() public {
        // hasSubmitted must clear on rejection — the same address can fix a
        // rejected submission instead of being locked out for the bounty's
        // whole life.
        uint256 bountyId = _createBounty(2);
        uint256 s1 = _submit(bountyId, sybil1);
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, s1, false, verifier);

        uint256 s2 = _submit(bountyId, sybil1); // resubmit — must not revert
        assertEq(_submissionCount(bountyId), 1);
        (, , , , , , , , , , , uint256 count,) = bounty.getBounty(bountyId);
        assertEq(count, 1);
        assertTrue(s2 != s1);
    }

    function testVerifiedSubmissionKeepsItsSlot() public {
        // Only REJECTED frees a slot — a verified live submission still
        // counts against maxSubmissions.
        uint256 bountyId = _createBounty(1);
        uint256 s1 = _submit(bountyId, sybil1);
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, s1, false, verifier); // rejected → freed
        // accuracy 10 < minAccuracy 80 → VERIFIED but bounty stays ACTIVE,
        // so the slot check below is what actually binds.
        vm.prank(sybil2);
        uint256 s2 = bounty.submitBountySolution(bountyId, "", keccak256("perf"), 10, 1200);
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, s2, true, verifier); // verified → kept

        assertEq(_submissionCount(bountyId), 1);
        vm.prank(honest);
        vm.expectRevert("Max submissions reached");
        bounty.submitBountySolution(bountyId, "", keccak256("perf"), 90, 1200);
    }

    function testUpheldDisputeFreesSlot() public {
        // The resolveDispute(uphold) path rejects a submission too — the
        // slot must free there as well or disputed-then-upheld entries burn
        // slots just like verifier rejects.
        uint256 bountyId = _createBounty(1);
        vm.prank(sybil1);
        uint256 lowId = bounty.submitBountySolution(bountyId, "", keccak256("perf2"), 10, 1200);
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, lowId, true, verifier); // VERIFIED, accuracy < min → stays ACTIVE
        vm.prank(sybil1);
        bounty.disputeSubmission(bountyId, lowId, "bad");

        bounty.resolveDispute(bountyId, lowId, true); // uphold → REJECTED

        assertEq(_submissionCount(bountyId), 0);
        _submit(bountyId, honest); // freed slot is usable
    }

    function testRejectedHistoryIsPreserved() public {
        // Freeing the slot must not erase the submission record —
        // getBountySubmissions still lists it for audit.
        uint256 bountyId = _createBounty(2);
        uint256 s1 = _submit(bountyId, sybil1);
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, s1, false, verifier);

        uint256[] memory ids = bounty.getBountySubmissions(bountyId);
        assertEq(ids.length, 1);
        assertEq(ids[0], s1);
    }
}
