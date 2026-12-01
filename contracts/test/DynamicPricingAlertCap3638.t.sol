// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../contracts/DynamicPricing.sol";

/// #3638 pins: the alert cap is bound to msg.sender (a caller-chosen
/// _subscriber no longer bypasses it), and alert types the scan does not
/// evaluate are rejected at creation.
contract DynamicPricingAlertCap3638Test is Test {
    DynamicPricing public pricing;
    address public caller = address(0xCA11);
    address public caller2 = address(0xCA12);
    address public sub = address(0x5B);

    function setUp() public {
        pricing = new DynamicPricing();
    }

    function _alert(address subscriber, DynamicPricing.PriceAlertType alertType) internal returns (uint256) {
        return pricing.createPriceAlert(subscriber, alertType, 1e15, "email");
    }

    function test_CallerCapBindsAcrossSubscribers() public {
        vm.startPrank(caller);
        for (uint256 i = 0; i < pricing.MAX_ALERTS_PER_CALLER(); i++) {
            // Rotate subscriber ids — the old per-subscriber cap never hit.
            _alert(address(uint160(0x1000 + i)), DynamicPricing.PriceAlertType.PriceAbove);
        }
        vm.expectRevert("Caller alert cap reached");
        _alert(sub, DynamicPricing.PriceAlertType.PriceAbove);
        vm.stopPrank();
    }

    function test_DifferentCallersGetSeparateCaps() public {
        vm.startPrank(caller);
        for (uint256 i = 0; i < pricing.MAX_ALERTS_PER_CALLER(); i++) {
            _alert(sub, DynamicPricing.PriceAlertType.PriceAbove);
        }
        vm.expectRevert("Alert cap reached"); // subscriber cap hits first for `sub`
        _alert(sub, DynamicPricing.PriceAlertType.PriceAbove);
        vm.stopPrank();

        // A different caller is not bound by caller's quota — but `sub`'s
        // subscriber cap is shared, so use a fresh subscriber.
        address sub2 = address(0x5C);
        vm.prank(caller2);
        _alert(sub2, DynamicPricing.PriceAlertType.PriceAbove);
        assertEq(pricing.creatorAlertCount(caller2), 1);
    }

    function test_CancelFreesCallerSlot() public {
        vm.startPrank(caller);
        uint256 id = _alert(sub, DynamicPricing.PriceAlertType.PriceAbove);
        for (uint256 i = 1; i < pricing.MAX_ALERTS_PER_CALLER(); i++) {
            _alert(address(uint160(0x2000 + i)), DynamicPricing.PriceAlertType.PriceBelow);
        }
        assertEq(pricing.creatorAlertCount(caller), pricing.MAX_ALERTS_PER_CALLER());

        vm.expectRevert("Caller alert cap reached");
        _alert(sub, DynamicPricing.PriceAlertType.PriceAbove);
        vm.stopPrank();

        pricing.cancelPriceAlert(id); // owner = test contract
        assertEq(pricing.creatorAlertCount(caller), pricing.MAX_ALERTS_PER_CALLER() - 1);

        vm.prank(caller);
        _alert(sub, DynamicPricing.PriceAlertType.PriceAbove); // slot freed
    }

    function test_OwnerCancelFreesCallerSlot() public {
        vm.prank(caller);
        uint256 id = _alert(sub, DynamicPricing.PriceAlertType.PriceAbove);
        // fill the rest under caller
        vm.startPrank(caller);
        for (uint256 i = 1; i < pricing.MAX_ALERTS_PER_CALLER(); i++) {
            _alert(address(uint160(0x3000 + i)), DynamicPricing.PriceAlertType.PriceAbove);
        }
        vm.stopPrank();

        pricing.cancelPriceAlert(id); // owner = test contract
        assertEq(pricing.creatorAlertCount(caller), pricing.MAX_ALERTS_PER_CALLER() - 1);
    }

    function test_UnevaluatedAlertTypesRejected() public {
        vm.expectRevert("Unsupported alert type");
        _alert(sub, DynamicPricing.PriceAlertType.VolatilityHigh);

        vm.expectRevert("Unsupported alert type");
        _alert(sub, DynamicPricing.PriceAlertType.TrendChange);
    }

    function test_EvaluatedTypesStillAccepted() public {
        uint256 above = _alert(sub, DynamicPricing.PriceAlertType.PriceAbove);
        uint256 below = _alert(sub, DynamicPricing.PriceAlertType.PriceBelow);
        assertTrue(above != below);
        assertEq(pricing.activePriceAlertCount(), 2);
    }
}
