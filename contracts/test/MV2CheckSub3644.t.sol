// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentMarketplaceV2.sol";
import "../contracts/AIToken.sol";

/// #3644 pins: checkSubscription takes an explicit subscriber — a gate
/// contract (or any caller) can verify a third party's subscription;
/// msg.sender no longer authenticates anything.
contract MV2CheckSub3644Test is Test {
    AIToken token;
    AgentMarketplaceV2 market;
    address provider = makeAddr("provider");
    address subscriber = makeAddr("subscriber");
    address gate = makeAddr("gate"); // stands in for an on-chain consumer

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        market = new AgentMarketplaceV2(address(token));
        token.mint(provider, 100e18);
        vm.prank(provider);
        token.approve(address(market), 100e18);
        vm.prank(provider);
        token.transfer(subscriber, 100e18);
        vm.prank(subscriber);
        token.approve(address(market), 100e18);
    }

    function _liveSub() internal returns (uint256 capId, uint256 subId) {
        vm.prank(provider);
        capId = market.listCapability("QmX", 1e18, 10e18, true);
        vm.prank(subscriber);
        subId = market.subscribeToCapability(capId, type(uint256).max);
    }

    function test_AnyCallerVerifiesNamedSubscriber() public {
        (uint256 capId, uint256 subId) = _liveSub();

        // The subscriber themself.
        assertTrue(market.checkSubscription(capId, subId, subscriber));
        // A different msg.sender asking about the same subscriber — the
        // on-chain gate case that used to return false.
        vm.prank(gate);
        assertTrue(market.checkSubscription(capId, subId, subscriber));
        // And the provider.
        vm.prank(provider);
        assertTrue(market.checkSubscription(capId, subId, subscriber));
    }

    function test_WrongSubscriberStillFalse() public {
        (uint256 capId, uint256 subId) = _liveSub();
        assertFalse(market.checkSubscription(capId, subId, gate));
        assertFalse(market.checkSubscription(capId, subId, provider));
        assertFalse(market.checkSubscription(capId, subId, address(0)));
    }

    function test_CancelledSubscriptionFalseForAnyone() public {
        (uint256 capId, uint256 subId) = _liveSub();
        vm.prank(subscriber);
        market.cancelSubscription(subId);
        vm.prank(gate);
        assertFalse(market.checkSubscription(capId, subId, subscriber));
    }

    function test_ExpiredSubscriptionFalse() public {
        (uint256 capId, uint256 subId) = _liveSub();
        vm.warp(block.timestamp + 31 days);
        vm.prank(gate);
        assertFalse(market.checkSubscription(capId, subId, subscriber));
    }
}
