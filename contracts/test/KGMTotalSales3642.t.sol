// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/KnowledgeGraphMarket.sol";
import "../contracts/AIToken.sol";

/// #3642 pins: totalSales must not count refunded purchases — buy, refund,
/// buy again nets one sale, not two.
contract KGMTotalSales3642Test is Test {
    AIToken token;
    KnowledgeGraphMarket market;
    address creator = makeAddr("creator");
    address buyer = makeAddr("buyer");
    address buyer2 = makeAddr("buyer2");

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        market = new KnowledgeGraphMarket(address(token));
        token.mint(buyer, 200e18);
        vm.prank(buyer);
        token.transfer(buyer2, 100e18); // mint cooldown: fund buyer2 by transfer
        vm.startPrank(buyer);
        token.approve(address(market), 100e18);
        vm.stopPrank();
        vm.startPrank(buyer2);
        token.approve(address(market), 100e18);
        vm.stopPrank();
    }

    function _list() internal returns (uint256 id) {
        vm.prank(creator);
        id = market.listGraph("QmX", "uri", 10e18);
    }

    function _sales(uint256 id) internal view returns (uint256) {
        (, , , , , uint256 totalSales, ) = market.graphs(id);
        return totalSales;
    }

    function test_BuyRefundBuyNetsOneSale() public {
        uint256 id = _list();

        vm.prank(buyer);
        market.purchaseGraph(id, type(uint256).max);
        assertEq(_sales(id), 1);

        vm.warp(block.timestamp + market.DELIVERY_WINDOW() + 1);
        vm.prank(buyer);
        market.refundPurchase(id);
        assertEq(_sales(id), 0);

        // Re-purchase after refund counts once more, not cumulatively.
        vm.prank(buyer);
        market.purchaseGraph(id, type(uint256).max);
        assertEq(_sales(id), 1);
    }

    function test_DeliveredSaleCountsOnce() public {
        uint256 id = _list();
        vm.prank(buyer);
        market.purchaseGraph(id, type(uint256).max);
        vm.prank(creator);
        market.deliverDecryptionKey(id, buyer, "k");
        // Delivered purchases cannot be refunded — the count stands.
        assertEq(_sales(id), 1);
        vm.prank(buyer);
        vm.expectRevert("Key delivered");
        market.refundPurchase(id);
    }

    function test_MultipleBuyersCountIndependently() public {
        uint256 id = _list();
        vm.prank(buyer);
        market.purchaseGraph(id, type(uint256).max);
        vm.prank(buyer2);
        market.purchaseGraph(id, type(uint256).max);
        assertEq(_sales(id), 2);

        vm.warp(block.timestamp + market.DELIVERY_WINDOW() + 1);
        vm.prank(buyer2);
        market.refundPurchase(id);
        assertEq(_sales(id), 1);
    }
}
