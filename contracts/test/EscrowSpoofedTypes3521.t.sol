// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3521: createEscrow accepted every EscrowType unchecked.
 *  - ProtectedCompute skipped every energy-floor/profile/buyer-cap check
 *    in createComputeEscrow and left computeEscrowTerms zeroed, so the
 *    release path's netEnergyFloor require passed vacuously.
 *  - TimeLocked recorded timeLockReleases but no release path enforced
 *    the lock unless the condition was TimeBased; with releaseTime 0 the
 *    _releaseTime - block.timestamp duration underflowed (panic).
 * The fix rejects ProtectedCompute outright (createComputeEscrow is the
 * guarded entry) and requires TimeLocked to carry the TimeBased condition.
 */
contract EscrowSpoofedTypes3521Test is Test {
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

    /// ProtectedCompute via the generic path bypassed every energy check.
    /// Dies unfixed (creation succeeds, terms stay zeroed).
    function test_ProtectedComputeViaCreateEscrowRejected() public {
        vm.expectRevert("ProtectedCompute escrows must use createComputeEscrow");
        _create(
            EscrowService.EscrowType.ProtectedCompute,
            EscrowService.ReleaseCondition.TimeBased,
            block.timestamp + 30 days
        );
    }

    /// TimeLocked with a non-TimeBased condition recorded a lock nothing
    /// enforced — now rejected.
    function test_TimeLockedRequiresTimeBasedCondition() public {
        vm.expectRevert("TimeLocked escrow requires TimeBased release condition");
        _create(
            EscrowService.EscrowType.TimeLocked,
            EscrowService.ReleaseCondition.Manual,
            block.timestamp + 30 days
        );
    }

    /// TimeLocked + TimeBased + releaseTime 0 used to panic on the
    /// underflowing duration; the shape check rejects it cleanly.
    function test_TimeLockedZeroReleaseTimeRejected() public {
        vm.expectRevert("TimeBased escrow requires a release time");
        _create(
            EscrowService.EscrowType.TimeLocked,
            EscrowService.ReleaseCondition.TimeBased,
            0
        );
    }

    /// The legitimate TimeLocked shape (TimeBased + real release time)
    /// still works end to end.
    function test_LegitTimeLockedStillWorks() public {
        uint256 releaseTime = block.timestamp + 30 days;
        uint256 id = _create(
            EscrowService.EscrowType.TimeLocked,
            EscrowService.ReleaseCondition.TimeBased,
            releaseTime
        );

        vm.warp(releaseTime + 1);
        vm.prank(beneficiary);
        escrow.releaseEscrow(id, "lock expired");
        assertEq(token.balanceOf(beneficiary), AMOUNT);
    }
}
