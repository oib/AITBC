// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3626:
 *  - updateFees used the live global rates inside _completeBounty, so an
 *    owner raising success/platform fees retroactively shrank the payout
 *    of bounties that were already funded and verified — a winner
 *    promised 970 of a 1,000 AIT bounty received 900.
 *  - The fix snapshots successFeePercentage/platformFeePercentage into
 *    each Bounty at creation; _completeBounty reads the snapshot.
 */
contract AgentBountyFeeSnapshot3626Test is Test {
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

        token.mint(address(this), REWARD * 8);
        token.transfer(creator, REWARD * 8);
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

    function _submitAndVerify(uint256 bountyId, address who) internal returns (uint256 submissionId) {
        vm.prank(who);
        submissionId = bounty.submitBountySolution(bountyId, "", keccak256("perf"), 90, 1200);
        vm.prank(verifier);
        bounty.verifySubmission(bountyId, submissionId, true, verifier);
        // #3625 integration: verification now arms the payout challenge
        // period; claim after it so these fee pins exercise completion.
        vm.warp(bounty.payoutChallengeDeadline(submissionId));
        bounty.claimBountyPayout(bountyId, submissionId);
    }

    function test_FeeRaiseDoesNotShrinkFundedBountyPayout() public {
        uint256 bountyId = _createBounty();
        _submitAndVerify(bountyId, submitter);

        // Sanity: at the default 2% + 1% the winner gets 97%.
        assertEq(token.balanceOf(submitter), REWARD - (REWARD * 300) / 10000);

        // A second bounty created BEFORE the fee change must still pay at
        // the rates snapshotted at its creation.
        uint256 bountyId2 = _createBounty();

        // Owner raises success+platform fees (2%->4%, 1%->3% = 700 bps).
        bounty.updateFees(50, 400, 300);

        // Bounty 2's winner still gets the snapshotted 97%, not 93%.
        _submitAndVerify(bountyId2, address(0x5C));
        assertEq(token.balanceOf(address(0x5C)), REWARD - (REWARD * 300) / 10000);
        assertGt(token.balanceOf(address(0x5C)), REWARD - (REWARD * 700) / 10000);

        // A bounty created AFTER the change pays at the new rates.
        uint256 bountyId3 = _createBounty();
        _submitAndVerify(bountyId3, address(0x5D));
        assertEq(token.balanceOf(address(0x5D)), REWARD - (REWARD * 700) / 10000);
    }
}
