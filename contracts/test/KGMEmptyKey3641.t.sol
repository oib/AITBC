// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/KnowledgeGraphMarket.sol";
import "../contracts/AIToken.sol";

/// #3641 pins: deliverDecryptionKey must reject an empty key — it used to
/// pay the creator 97.5% of escrow and close the buyer's refund path.
contract KGMEmptyKey3641Test is Test {
    AIToken token;
    KnowledgeGraphMarket market;
    address creator = makeAddr("creator");
    address buyer = makeAddr("buyer");

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        market = new KnowledgeGraphMarket(address(token));
        token.mint(buyer, 100e18);
        vm.prank(buyer);
        token.approve(address(market), 100e18);
    }

    function _buy(uint256 price) internal returns (uint256 id) {
        vm.prank(creator);
        id = market.listGraph("QmX", "uri", price);
        vm.prank(buyer);
        market.purchaseGraph(id, type(uint256).max);
    }

    function test_EmptyKeyRevertsAndEscrowStays() public {
        uint256 id = _buy(10e18);

        vm.prank(creator);
        vm.expectRevert("Empty key");
        market.deliverDecryptionKey(id, buyer, "");

        // Nothing moved: escrow intact, refund path still open after the
        // delivery window lapses.
        assertEq(token.balanceOf(address(market)), 10e18);
        assertEq(token.balanceOf(creator), 0);
        assertTrue(market.hasPurchased(id, buyer));

        vm.warp(block.timestamp + market.DELIVERY_WINDOW() + 1);
        vm.prank(buyer);
        market.refundPurchase(id);
        assertEq(token.balanceOf(buyer), 100e18);
    }

    function test_NonEmptyKeyStillDelivers() public {
        uint256 id = _buy(10e18);
        vm.prank(creator);
        market.deliverDecryptionKey(id, buyer, "real-key");
        assertEq(token.balanceOf(creator), 10e18 - (10e18 * 250) / 10000);
        vm.prank(buyer);
        assertEq(market.getMyPurchaseKey(id), "real-key");
    }
}
