// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/mocks/MockEnergyPricing.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3509:
 *  - createComputeEscrow took a caller-chosen settlementUnitScale with no
 *    bounds. At scale=1 the energy floor collapses (the mock — now
 *    scale-sensitive like DynamicPricing — returns ~0) and a dust escrow is
 *    recorded as a protected compute escrow.
 *  - The fix bounds the scale to [1e18, 1e36], the same range
 *    AIPowerRental enforces for createProtectedRental (#3070 HIGH-2).
 */
contract EscrowComputeScale3509Test is Test {
    AIToken token;
    MockEnergyPricing energy;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address provider = makeAddr("provider");

    uint256 constant FLOOR = 0.5e18; // mock floor at 1e18 scale
    uint256 constant AMOUNT = 1e18;   // above the floor at proper scale

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        energy = new MockEnergyPricing(provider, "rtx4090", FLOOR, 1);
        escrow = new EscrowService(address(token), address(1), address(2));
        escrow.setEnergyPricing(address(energy));

        token.mint(depositor, 100e18);
        vm.startPrank(depositor);
        token.approve(address(escrow), type(uint256).max);
        vm.stopPrank();
    }

    function _create(uint256 scale, uint256 amount) internal returns (uint256) {
        vm.prank(depositor);
        return escrow.createComputeEscrow(
            provider, "gpu-1", "rtx4090", 1, 3600, amount, amount * 2, scale
        );
    }

    /// The headline: scale=1 must be rejected — pre-fix it sailed through and
    /// the floor collapsed to ~0 atomic units.
    function test_ScaleOneRejected() public {
        vm.expectRevert("Settlement unit scale out of range");
        _create(1, AMOUNT);
    }

    function test_ScaleBelowMinimumRejected() public {
        vm.expectRevert("Settlement unit scale out of range");
        _create(1e18 - 1, AMOUNT);
    }

    function test_ScaleAboveMaximumRejected() public {
        vm.expectRevert("Settlement unit scale out of range");
        _create(1e36 + 1, AMOUNT);
    }

    /// Boundary values are accepted. At 1e36 the scale gate passes — the
    /// create then fails later on the energy floor itself (0.5e18 floor ×
    /// 1e36/1e18 scale = 0.5e36 atomic, far above maxEscrowAmount), which is
    /// the correct economic outcome, not a scale rejection.
    function test_ScaleBoundariesAccepted() public {
        uint256 idLo = _create(1e18, AMOUNT);
        (, , , , uint256 scaleLo,,,,,,,) = escrow.getComputeEscrowTerms(idLo);
        assertEq(scaleLo, 1e18);

        vm.expectRevert("Amount below energy floor"); // passed the scale gate
        _create(1e36, AMOUNT);
    }

    /// The row's example end-to-end: a 0.001 AIT dust escrow at the minimum
    /// legal scale still cannot slip under the energy floor — the floor at
    /// 1e18 is 0.5 AIT. Pre-fix scale=1 made the floor ~0 and this succeeded.
    function test_DustEscrowStillBelowFloor() public {
        uint256 dust = escrow.minEscrowAmount(); // 0.001 AIT — legal minimum
        vm.expectRevert("Amount below energy floor");
        _create(1e18, dust);
    }

    /// Mock floor sanity: the mock is scale-sensitive like the real
    /// DynamicPricing — floor ∝ scale, invalid scales rejected.
    function test_MockFloorScalesWithUnitScale() public {
        (uint256 f1e18, bool v1, ) = energy.getEnergyFloor("gpu-1", 1, 3600, 1e18);
        (uint256 f1, bool v2, ) = energy.getEnergyFloor("gpu-1", 1, 3600, 1);
        (uint256 fBad, bool v3, ) = energy.getEnergyFloor("gpu-1", 1, 3600, 0);
        assertEq(f1e18, FLOOR);
        assertLt(f1, f1e18); // scale=1 collapses the floor — why the bound matters
        assertFalse(v3);
        assertTrue(v1 && v2);
        assertEq(fBad, 0);
    }
}
