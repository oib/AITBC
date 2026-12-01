// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DynamicPricing.sol";

/// #3640 pins: smoothingFactor is 5000 (50%), not 50 (0.5%), and the new
/// bounded setter actually moves the blend — 0 tracks the computed price,
/// 10000 freezes it at the previous price, 5000 averages the two.
contract DynamicPricingSmoothing3640Test is Test {
    DynamicPricing pricing;
    address oracle = address(0x0A);

    function setUp() public {
        pricing = new DynamicPricing();
        pricing.authorizePriceOracle(oracle);
    }

    function _update(uint256 supply, uint256 demand) internal {
        vm.prank(oracle);
        pricing.updateMarketData(supply, demand, 10, 5, 1e6, 100, 50, 90, 50);
    }

    function _latestPrice() internal view returns (uint256) {
        (, , , , uint256 avgPrice, , , , , , , , , ) = pricing.getMarketData(0);
        return avgPrice;
    }

    function test_SmoothingFactorDefaultsTo50Percent() public {
        assertEq(pricing.smoothingFactor(), 5000);
    }

    function test_SetSmoothingFactorBounds() public {
        vm.expectRevert("Smoothing factor out of bounds");
        pricing.setSmoothingFactor(10001);
        pricing.setSmoothingFactor(10000);
        assertEq(pricing.smoothingFactor(), 10000);
        pricing.setSmoothingFactor(0);
        assertEq(pricing.smoothingFactor(), 0);
    }

    function test_SmoothingFactorBlendsPreviousPrice() public {
        // First update has no previous price, so it lands on the raw
        // computed (high-demand) price gHigh.
        _update(1000, 2000);
        uint256 gHigh = _latestPrice();

        // 0% smoothing: next update lands on the raw computed (glut) price.
        pricing.setSmoothingFactor(0);
        _update(3000, 1000);
        uint256 gLow = _latestPrice();
        assertLt(gLow, gHigh, "glut price should sit below the premium price");

        // 100% smoothing: price freezes at the previous one regardless of
        // the new computed value.
        pricing.setSmoothingFactor(10000);
        _update(3000, 1000);
        assertEq(_latestPrice(), gLow, "100% smoothing keeps previous price");

        // 50% smoothing on the high-demand inputs: exact midpoint of the
        // two computed levels.
        pricing.setSmoothingFactor(5000);
        _update(1000, 2000);
        assertEq(_latestPrice(), (gHigh + gLow) / 2, "50% smoothing averages");
    }
}
