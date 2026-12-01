// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import "../contracts/KnowledgeGraphMarket.sol";
import "../contracts/AgentMarketplaceV2.sol";

contract MarketHygiene3649Token is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10**18);
    }
}

/// #3649 pins:
///  - KGM delivered key is buyer-readable only (internal purchases map,
///    key-free KeyDelivered event, getPurchase omits the key).
///  - KGM constructor/withdrawal zero checks and bounded fee setter.
///  - MV2 rejects price-less listings and zero-price subscriptions,
///    subscriptions can be cancelled, fee withdrawal emits an event.
contract MarketHygiene3649Test is Test {
    // Mirrors the events under test (same signatures -> same topics).
    event KeyDelivered(uint256 indexed id, address indexed buyer);
    event PlatformFeeUpdated(uint256 newFeePercentage);
    event PlatformFeesWithdrawn(address indexed to, uint256 amount);
    event SubscriptionCancelled(uint256 indexed subscriptionId, uint256 indexed capabilityId, address indexed subscriber);

    MarketHygiene3649Token token;
    KnowledgeGraphMarket kgm;
    AgentMarketplaceV2 mv2;
    address creator = makeAddr("creator");
    address buyer = makeAddr("buyer");
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address stranger = makeAddr("stranger");

    function setUp() public {
        token = new MarketHygiene3649Token();
        kgm = new KnowledgeGraphMarket(address(token));
        mv2 = new AgentMarketplaceV2(address(token));
        token.transfer(buyer, 100_000 * 10**18);
        token.transfer(consumer, 100_000 * 10**18);
    }

    // ---- KGM ---------------------------------------------------------------

    function test_KgmConstructorRejectsZeroToken() public {
        vm.expectRevert("Invalid token address");
        new KnowledgeGraphMarket(address(0));
    }

    function test_KgmDeliveredKeyBuyerOnly() public {
        vm.prank(creator);
        uint256 id = kgm.listGraph("QmX", "uri", 10e18);
        vm.startPrank(buyer);
        token.approve(address(kgm), 10e18);
        kgm.purchaseGraph(id, 10e18);
        vm.stopPrank();

        vm.prank(creator);
        vm.expectEmit(true, true, false, true);
        emit KeyDelivered(id, buyer);
        kgm.deliverDecryptionKey(id, buyer, "secret-key");

        // Buyer reads the key; anyone else cannot.
        vm.prank(buyer);
        assertEq(kgm.getMyPurchaseKey(id), "secret-key");
        vm.prank(stranger);
        vm.expectRevert("Not purchased");
        kgm.getMyPurchaseKey(id);

        // getPurchase exposes no key material.
        (,, , , bool delivered, bool refunded) = kgm.getPurchase(id, buyer);
        assertTrue(delivered && !refunded);
    }

    function test_KgmFeeSetterBounded() public {
        vm.expectRevert("Fee too high");
        kgm.updatePlatformFee(1001);
        vm.expectEmit(false, false, false, true);
        emit PlatformFeeUpdated(500);
        kgm.updatePlatformFee(500);
        assertEq(kgm.platformFeePercentage(), 500);
    }

    function test_KgmWithdrawRejectsZeroRecipient() public {
        // Accrue a fee first.
        vm.prank(creator);
        uint256 id = kgm.listGraph("QmX", "uri", 10e18);
        vm.startPrank(buyer);
        token.approve(address(kgm), 10e18);
        kgm.purchaseGraph(id, 10e18);
        vm.stopPrank();
        vm.prank(creator);
        kgm.deliverDecryptionKey(id, buyer, "k");
        assertGt(kgm.accruedPlatformFees(), 0);

        vm.expectRevert("Invalid fee recipient");
        kgm.withdrawPlatformFees(address(0));
    }

    // ---- MV2 ----------------------------------------------------------------

    function _listMv2(uint256 callPrice, uint256 subPrice, bool subEnabled) internal returns (uint256) {
        vm.prank(provider);
        return mv2.listCapability("ipfs://cap", callPrice, subPrice, subEnabled);
    }

    function test_Mv2RejectsListingWithNoPaidPath() public {
        vm.expectRevert("Capability has no paid path");
        _listMv2(0, 0, false);
        vm.expectRevert("Capability has no paid path");
        _listMv2(0, 5e18, false); // subscription price set but subscriptions disabled
    }

    function test_Mv2RejectsZeroPriceSubscription() public {
        uint256 id = _listMv2(1e18, 10e18, true);
        // Provider zeroes the subscription price after listing.
        vm.prank(provider);
        mv2.updateCapability(id, 1e18, 0, true, true);

        vm.startPrank(consumer);
        token.approve(address(mv2), 100e18);
        vm.expectRevert("Free subscription not allowed");
        mv2.subscribeToCapability(id, type(uint256).max);
        vm.stopPrank();
    }

    function test_Mv2CancelSubscription() public {
        uint256 id = _listMv2(1e18, 10e18, true);
        vm.startPrank(consumer);
        token.approve(address(mv2), 100e18);
        uint256 subId = mv2.subscribeToCapability(id, type(uint256).max);
        assertTrue(mv2.checkSubscription(id, subId, consumer));

        vm.expectEmit(true, true, false, true);
        emit SubscriptionCancelled(subId, id, consumer);
        mv2.cancelSubscription(subId);
        assertFalse(mv2.checkSubscription(id, subId, consumer));

        vm.expectRevert("Subscription not active");
        mv2.cancelSubscription(subId);
        vm.stopPrank();

        vm.prank(stranger);
        vm.expectRevert("Not subscriber");
        mv2.cancelSubscription(subId);
    }

    function test_Mv2WithdrawEmitsEvent() public {
        uint256 id = _listMv2(1e18, 0, false);
        vm.startPrank(consumer);
        token.approve(address(mv2), 100e18);
        mv2.purchaseCall(id, type(uint256).max);
        vm.stopPrank();

        uint256 balance = token.balanceOf(address(mv2));
        assertGt(balance, 0);
        vm.expectEmit(true, false, false, true);
        emit PlatformFeesWithdrawn(address(this), balance);
        mv2.withdrawPlatformFees();
        assertEq(token.balanceOf(address(mv2)), 0);
    }
}
