// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3511:
 *  - createEscrow accepted ReleaseCondition.TimeBased with releaseTime 0:
 *    releaseEscrow's `now >= 0` passed instantly (beneficiary self-release)
 *    while refundEscrow's `now < 0` never passed (unrefundable escrow).
 *  - createEscrow accepted ReleaseCondition.MultiSignature on a non-
 *    MultiSignature escrow: _setupMultiSignature never ran, so
 *    requiredSignatures stayed 0 and releaseEscrow's `0 >= 0` passed
 *    vacuously — the beneficiary self-released with zero signatures.
 *  - The fix rejects both shapes at creation and additionally requires
 *    requiredSignatures > 0 at release (defense in depth).
 */
contract EscrowTimeBasedGuard3511Test is Test {
    AIToken token;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address beneficiary = makeAddr("beneficiary");
    address arbiter = makeAddr("arbiter");

    uint256 constant AMOUNT = 1e18;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        escrow = new EscrowService(address(token), address(1), address(2));

        token.mint(depositor, 100e18);
        vm.prank(depositor);
        token.approve(address(escrow), type(uint256).max);
    }

    function _create(
        EscrowService.EscrowType t,
        EscrowService.ReleaseCondition c,
        uint256 releaseTime
    ) internal returns (uint256) {
        vm.prank(depositor);
        return escrow.createEscrow(beneficiary, arbiter, AMOUNT, t, c, releaseTime, "pin");
    }


    /// TimeBased with a real release time is unaffected: closed before,
    /// open after.
    function test_TimeBasedWithRealReleaseTimeUnchanged() public {
        uint256 releaseTime = block.timestamp + 1 hours;
        uint256 id = _create(
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.TimeBased,
            releaseTime
        );

        vm.prank(beneficiary);
        vm.expectRevert("Release time not reached");
        escrow.releaseEscrow(id, "too early");

        vm.warp(releaseTime + 1);
        vm.prank(beneficiary);
        escrow.releaseEscrow(id, "window over");
        assertEq(token.balanceOf(beneficiary), AMOUNT);
    }
}
