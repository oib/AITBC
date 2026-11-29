// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3619:
 *  - AgentBounty inherits Pausable but pause()/unpause() were no-ops: no
 *    function carried whenNotPaused, so createBounty, submitBountySolution,
 *    verifySubmission, disputeSubmission and expireBounty kept moving funds
 *    while paused() was true.
 *  - The exits — expireBounty (creator refund) and resolveDispute (in-flight
 *    dispute escrow) — deliberately stay open: gating them would let a pause
 *    trap funds.
 */
contract AgentBountyPause3619Test is Test {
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

        token.mint(address(this), REWARD * 5);
        token.transfer(creator, REWARD * 4);
        token.transfer(submitter, REWARD); // dispute fee + change
        vm.prank(creator);
        token.approve(address(bounty), type(uint256).max);
        vm.prank(submitter);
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

    function testPausedCreateBountyReverts() public {
        bounty.pause();
        assertTrue(bounty.paused());

        vm.prank(creator);
        vm.expectRevert("Pausable: paused");
        bounty.createBounty(
            "t", "d", REWARD, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, block.timestamp + 1 days, 5, false
        );
    }

    function testPausedSubmitBountySolutionReverts() public {
        uint256 bountyId = _createBounty();
        bounty.pause();

        vm.prank(submitter);
        vm.expectRevert("Pausable: paused");
        bounty.submitBountySolution(bountyId, "", keccak256("perf"), 90, 1200);
    }

    function testPausedVerifySubmissionReverts() public {
        uint256 bountyId = _createBounty();
        uint256 submissionId = _submit(bountyId, submitter);
        bounty.pause();

        vm.prank(verifier);
        vm.expectRevert("Pausable: paused");
        bounty.verifySubmission(bountyId, submissionId, true, verifier);
    }

    function testPausedDisputeSubmissionReverts() public {
        uint256 bountyId = _createBounty();
        // accuracy 10 < minAccuracy 80: VERIFIED but bounty stays ACTIVE
        // (one submission per submitter per bounty — use the low one only).
        vm.prank(submitter);
        uint256 lowId = bounty.submitBountySolution(bountyId, "", keccak256("perf2"), 10, 1200);
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, lowId, true, verifier);
        (, , , , , AgentBounty.BountyStatus stAfterVerify,,,,,,,) = bounty.getBounty(bountyId);
        assertEq(uint8(stAfterVerify), uint8(AgentBounty.BountyStatus.ACTIVE));

        bounty.pause();

        vm.prank(submitter);
        vm.expectRevert("Pausable: paused");
        bounty.disputeSubmission(bountyId, lowId, "bad");
        // The verified submission is untouched too — the paused dispute
        // reverted before touching it.
        (, , , , , , AgentBounty.SubmissionStatus stVerified,) = bounty.getSubmission(lowId);
        assertEq(uint8(stVerified), uint8(AgentBounty.SubmissionStatus.VERIFIED));
    }

    function testExpireBountyStaysOpenWhilePaused() public {
        // Pause must never trap the creator's refund: expireBounty is an
        // exit and deliberately carries no whenNotPaused.
        uint256 deadline = block.timestamp + 1 hours;
        vm.prank(creator);
        uint256 bountyId = bounty.createBounty(
            "t", "d", REWARD, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, deadline, 5, false
        );
        uint256 creatorBefore = token.balanceOf(creator);

        bounty.pause();
        // #3618 added VERIFICATION_GRACE_PERIOD: expiry only opens one
        // day past the deadline so pending submissions can be judged.
        vm.warp(deadline + bounty.VERIFICATION_GRACE_PERIOD() + 1);
        bounty.expireBounty(bountyId);

        (, , , , , AgentBounty.BountyStatus stExpired,,,,,,,) = bounty.getBounty(bountyId);
        assertEq(uint8(stExpired), uint8(AgentBounty.BountyStatus.EXPIRED));
        assertEq(token.balanceOf(creator), creatorBefore + REWARD);
    }

    function testResolveDisputeStaysOpenWhilePaused() public {
        // An in-flight dispute holds escrowed funds — resolveDispute must
        // keep working while paused or the pause itself becomes a freeze.
        uint256 bountyId = _createBounty();
        vm.prank(submitter);
        uint256 lowId = bounty.submitBountySolution(bountyId, "", keccak256("perf2"), 10, 1200);
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, lowId, true, verifier);
        vm.prank(submitter);
        bounty.disputeSubmission(bountyId, lowId, "bad");
        (, , , , , AgentBounty.BountyStatus stDisputed,,,,,,,) = bounty.getBounty(bountyId);
        assertEq(uint8(stDisputed), uint8(AgentBounty.BountyStatus.DISPUTED));

        uint256 disputerBefore = token.balanceOf(submitter);
        bounty.pause();
        bounty.resolveDispute(bountyId, lowId, true); // uphold → fee back to disputer

        (, , , , , AgentBounty.BountyStatus stResolved,,,,,,,) = bounty.getBounty(bountyId);
        assertEq(uint8(stResolved), uint8(AgentBounty.BountyStatus.ACTIVE));
        uint256 disputeFee = (REWARD * 10) / 10000; // disputeFeePercentage
        assertEq(token.balanceOf(submitter), disputerBefore + disputeFee);
    }

    function testUnpauseRestoresEntryPoints() public {
        uint256 bountyId = _createBounty();
        bounty.pause();
        bounty.unpause();
        assertFalse(bounty.paused());

        _submit(bountyId, submitter); // must not revert
    }
}
