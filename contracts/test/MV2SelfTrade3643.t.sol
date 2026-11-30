// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentMarketplaceV2.sol";
import "../contracts/AIToken.sol";

/// #3643 pins: a provider must not buy its own capability — self-purchases
/// and self-subscriptions inflated totalCalls/totalRevenue at only the
/// platform-fee cost (wash trading).
contract MV2SelfTrade3643Test is Test {
    AIToken token;
    AgentMarketplaceV2 market;
    address provider = makeAddr("provider");
    address buyer = makeAddr("buyer");

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        market = new AgentMarketplaceV2(address(token));
        token.mint(provider, 200e18);
        vm.prank(provider);
        token.approve(address(market), 100e18);
        vm.prank(provider);
        token.transfer(buyer, 100e18); // mint cooldown: fund buyer by transfer
        vm.prank(buyer);
        token.approve(address(market), 100e18);
    }

    function _list(uint256 callPrice, uint256 subPrice, bool subs) internal returns (uint256) {
        vm.prank(provider);
        return market.listCapability("QmX", callPrice, subPrice, subs);
    }

    function test_ProviderCannotPurchaseOwnCall() public {
        uint256 id = _list(10e18, 0, false);

        vm.prank(provider);
        vm.expectRevert("Cannot buy own capability");
        market.purchaseCall(id, type(uint256).max);

        // Stats untouched by the rejected self-trade.
        (, , , , , , , uint256 totalCalls, uint256 totalRevenue, ) = market.capabilities(id);
        assertEq(totalCalls, 0);
        assertEq(totalRevenue, 0);
    }

    function test_ProviderCannotSubscribeToOwnCapability() public {
        uint256 id = _list(0, 10e18, true);

        vm.prank(provider);
        vm.expectRevert("Cannot subscribe to own capability");
        market.subscribeToCapability(id, type(uint256).max);

        (, , , , , , , , uint256 totalRevenue, ) = market.capabilities(id);
        assertEq(totalRevenue, 0);
    }

    function test_ThirdPartyStillTrades() public {
        uint256 id = _list(10e18, 20e18, true);

        vm.prank(buyer);
        market.purchaseCall(id, type(uint256).max);
        (, , , , , , , uint256 totalCalls, uint256 totalRevenue, ) = market.capabilities(id);
        assertEq(totalCalls, 1);
        assertGt(totalRevenue, 0);

        vm.prank(buyer);
        market.subscribeToCapability(id, type(uint256).max);
        assertGt(market.subscriptionCounter(), 0);
    }
}
