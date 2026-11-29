// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3505 pins: the emergency-release approval tally and its threshold must
/// be on the same scale.
///
/// Pre-fix the tally was computed in basis points
/// (`votesFor * 10000 / totalVotes`) but compared against a percent
/// threshold (default 66, setter bounds 51..100). Any single "for" vote
/// produced >= 100 bps >= 66, so once quorum was reached the release was
/// approved even when every other arbiter voted against.
contract EscrowVoteThreshold3505Test is Test {
    AIToken token;
    AIPowerRental rental;
    PaymentProcessor processor;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address beneficiary = makeAddr("beneficiary");
    address arb1 = makeAddr("arb1");
    address arb2 = makeAddr("arb2");
    address arb3 = makeAddr("arb3");

    uint256 constant AMOUNT = 1e18;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken MINTING_COOLDOWN is 1 day
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        processor = new PaymentProcessor(address(token), address(rental));
        escrow = new EscrowService(address(token), address(rental), address(processor));

        token.mint(depositor, 100e18);
        vm.prank(depositor);
        token.approve(address(escrow), 100e18);

        escrow.authorizeArbiter(arb1);
        escrow.authorizeArbiter(arb2);
        escrow.authorizeArbiter(arb3);
    }

    function _createStandard() internal returns (uint256 id) {
        vm.prank(depositor);
        id = escrow.createEscrow(
            beneficiary,
            address(0),
            AMOUNT,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.Manual,
            0,
            "pin"
        );
        vm.prank(depositor);
        escrow.requestEmergencyRelease(id, "stuck");
    }

    /// The headline bug: quorum (3) reached with 1 for + 2 against must NOT
    /// approve — 33% is below the 66% threshold. Pre-fix this approved
    /// (3333 bps >= 66) and executeEmergencyRelease paid the beneficiary.
    function test_OneForTwoAgainstDoesNotApprove() public {
        uint256 id = _createStandard();

        vm.prank(arb1);
        escrow.voteEmergencyRelease(id, true);
        vm.prank(arb2);
        escrow.voteEmergencyRelease(id, false);
        vm.prank(arb3);
        escrow.voteEmergencyRelease(id, false);

        vm.warp(block.timestamp + escrow.emergencyReleaseTimelock());
        vm.expectRevert("Emergency release not approved");
        escrow.executeEmergencyRelease(id);

        assertEq(token.balanceOf(beneficiary), 0);
    }

    /// Boundary pin: exactly 2/3 = 66% meets the 66% threshold and approves —
    /// the fix must not over-tighten legitimate majorities.
    function test_TwoForOneAgainstApprovesAtThreshold() public {
        uint256 id = _createStandard();

        vm.prank(arb1);
        escrow.voteEmergencyRelease(id, true);
        vm.prank(arb2);
        escrow.voteEmergencyRelease(id, true);
        vm.prank(arb3);
        escrow.voteEmergencyRelease(id, false);

        vm.warp(block.timestamp + escrow.emergencyReleaseTimelock());
        escrow.executeEmergencyRelease(id);

        assertEq(token.balanceOf(beneficiary), AMOUNT);
    }

    /// Zero for-votes must never approve, at any quorum size — guards the
    /// other end of the scale.
    function test_AllAgainstDoesNotApprove() public {
        uint256 id = _createStandard();

        vm.prank(arb1);
        escrow.voteEmergencyRelease(id, false);
        vm.prank(arb2);
        escrow.voteEmergencyRelease(id, false);
        vm.prank(arb3);
        escrow.voteEmergencyRelease(id, false);

        vm.warp(block.timestamp + escrow.emergencyReleaseTimelock());
        vm.expectRevert("Emergency release not approved");
        escrow.executeEmergencyRelease(id);
    }
}
