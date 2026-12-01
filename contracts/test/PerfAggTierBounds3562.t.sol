// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/PerformanceAggregator.sol";

/// #3562 pins: updatePerformanceTier must enforce the same bounds
/// addPerformanceTier does — minScore <= maxScore and apyMultiplier <= 5x.
contract PerfAggTierBounds3562Test is Test {
    PerformanceAggregator agg;

    function setUp() public {
        agg = new PerformanceAggregator();
    }

    function test_UpdateTierRejectsInvertedScoreRange() public {
        vm.expectRevert("Invalid score range");
        agg.updatePerformanceTier(1, 5000, 1000, 10000, "Bad");
    }

    function test_UpdateTierRejectsMultiplierAbove5x() public {
        vm.expectRevert("Multiplier too high");
        agg.updatePerformanceTier(1, 0, 2000, 50001, "Bad");
    }

    function test_UpdateTierAcceptsValidBounds() public {
        agg.updatePerformanceTier(1, 0, 2000, 50000, "Capped");
        (uint256 minScore, uint256 maxScore, uint256 apyMultiplier, ) = agg.performanceTiers(1);
        assertEq(minScore, 0);
        assertEq(maxScore, 2000);
        assertEq(apyMultiplier, 50000);
    }

    function test_AddTierStillEnforcesSameBounds() public {
        vm.expectRevert("Invalid score range");
        agg.addPerformanceTier(9000, 1000, 10000, "Bad");
        vm.expectRevert("Multiplier too high");
        agg.addPerformanceTier(0, 1000, 99999, "Bad");
    }
}
