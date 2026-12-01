// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIToken.sol";

/// #3627 pins: the live Sepolia AgentBounty pays every fee to ``owner()``
/// and inherits OZ ``renounceOwnership`` unchanged — renouncing makes
/// every fee-bearing ``createBounty``/``_completeBounty`` revert on the
/// ERC-20 zero-address transfer and strands DISPUTED escrow forever
/// (``resolveDispute``/``expireBounty`` are onlyOwner-gated). Fees now go
/// to a settable non-zero ``feeRecipient`` and renunciation reverts.
contract AgentBountyFeeRecipient3627Test is Test {
    AIToken token;
    PerformanceVerifier pv;
    AgentBounty bounty;

    address owner = address(this);
    address creator = address(0xC1);
    address submitter = address(0x5B);
    address newFeeRecipient = address(0xFEE);

    uint256 constant REWARD = 200 * 10 ** 18; // above BRONZE minimum
    uint256 constant CREATION_FEE = REWARD * 50 / 10000; // 0.5%
    uint256 constant COMPLETION_FEES = REWARD * (200 + 100) / 10000; // 2% + 1%

    function setUp() public {
        vm.warp(1 days + 1); // AIToken.mint needs lastMintTime + 1 day
        token = new AIToken(0);
        pv = new PerformanceVerifier(address(0x11), address(0x12), address(0x13));
        bounty = new AgentBounty(address(token), address(pv));

        bounty.authorizeCreator(creator);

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

    /// Creation fee and completion fees land on feeRecipient — defaulting
    /// to the deployer, moving with setFeeRecipient, and surviving an
    /// ownership transfer.
    function test_FeesPayFeeRecipientNotOwner() public {
        // default recipient is the deployer (owner at construction)
        assertEq(bounty.feeRecipient(), owner);

        // move fees to a distinct recipient up front, then move ownership
        // away — fee payout must not follow owner()
        bounty.setFeeRecipient(newFeeRecipient);
        // keep a verifier authorized so completion still works after the
        // ownership hand-off (verifySubmission is owner/verifier-gated)
        bounty.authorizeVerifier(address(this));
        address newOwner = address(0x0B);
        bounty.transferOwnership(newOwner);

        uint256 bountyId = _createBounty();
        assertEq(token.balanceOf(newFeeRecipient), CREATION_FEE);

        vm.prank(submitter);
        uint256 submissionId = bounty.submitBountySolution(bountyId, "", keccak256("perf"), 90, 1200);
        bounty.verifySubmission(bountyId, submissionId, true, submitter);
        // #3625 integration: completion happens when the challenge-period
        // payout is claimed, not inside verifySubmission.
        vm.warp(bounty.payoutChallengeDeadline(submissionId));
        bounty.claimBountyPayout(bountyId, submissionId);

        assertEq(token.balanceOf(newFeeRecipient), CREATION_FEE + COMPLETION_FEES);
        // nothing extra leaked to the new owner
        assertEq(token.balanceOf(newOwner), 0);
    }

    /// The headline defect: renouncing used to brick every completion.
    function test_RenounceOwnershipReverts() public {
        vm.expectRevert("AgentBounty: renounceOwnership disabled; transfer ownership instead");
        bounty.renounceOwnership();
    }

    function test_SetFeeRecipientRejectsZeroAndStrangers() public {
        vm.expectRevert("Fee recipient cannot be zero address");
        bounty.setFeeRecipient(address(0));

        vm.prank(submitter);
        vm.expectRevert(); // OZ onlyOwner
        bounty.setFeeRecipient(submitter);
    }
}
