// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/AIToken.sol";

/// #3796 pins: PaymentProcessor.pause() gated only createPayment/
/// createEscrow — the three settlement-completion paths (releasePayment,
/// releaseEscrow, resolveDispute) still moved funds while paused, so a
/// paused contract could settle in-flight payments/escrows/disputes.
/// Per the pause ruling (completions gate, exits/recourse stay open):
/// those three now carry whenNotPaused; refundEscrow, cancelPayment,
/// initiateDispute, the approve* arming flags, confirmPayment and the
/// onlyOwner admin/pause functions deliberately stay open.
contract PaymentProcessorPause3796Test is Test {
    AIToken token;
    PaymentProcessor processor;

    address payer = makeAddr("payer");
    address payee = makeAddr("payee");

    uint256 constant AMOUNT = 1e18;
    bytes32 constant AGREEMENT = keccak256("pause-3796");
    bytes32 constant TX_HASH = keccak256("tx-hash");

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken MINTING_COOLDOWN is 1 day
        // _aiPowerRental is accepted for deploy-script compatibility but
        // never read by the contract (#3528) — address(0) deploys cleanly.
        processor = new PaymentProcessor(address(token), address(0));

        token.mint(payer, 100e18);
        vm.prank(payer);
        token.approve(address(processor), type(uint256).max);

        processor.authorizePayer(payer);
        processor.authorizePayee(payee);
    }

    /// Confirmed-path payment in HeldInEscrow (Manual condition), ready
    /// for releasePayment / initiateDispute.
    function _createConfirmedPayment() internal returns (uint256 id) {
        vm.prank(payer);
        id = processor.createPayment(
            payee,
            AMOUNT,
            AGREEMENT,
            "pause release pin",
            PaymentProcessor.ReleaseCondition.Manual
        );
        vm.prank(payer);
        processor.confirmPayment(id, TX_HASH);
    }

    /// Standard escrow with releaseTime == 0 — releasable immediately,
    /// still refundable by the depositor (the open exit).
    function _createStandardEscrow() internal returns (uint256 id) {
        vm.prank(payer);
        id = processor.createEscrow(
            payee,
            AMOUNT,
            0,
            PaymentProcessor.EscrowType.Standard,
            bytes32(0)
        );
    }

    function test_PauseBlocksReleasePayment() public {
        uint256 id = _createConfirmedPayment();

        processor.pause();
        vm.prank(payer);
        vm.expectRevert("Pausable: paused");
        processor.releasePayment(id);

        processor.unpause();
        vm.prank(payer);
        processor.releasePayment(id);
        assertEq(token.balanceOf(payee), AMOUNT);
    }

    function test_PauseBlocksReleaseEscrow() public {
        uint256 id = _createStandardEscrow();

        processor.pause();
        vm.prank(payee);
        vm.expectRevert("Pausable: paused");
        processor.releaseEscrow(id);

        processor.unpause();
        vm.prank(payee);
        processor.releaseEscrow(id);
        assertEq(token.balanceOf(payee), AMOUNT);
    }

    function test_PauseBlocksResolveDispute() public {
        uint256 id = _createConfirmedPayment();

        processor.pause();
        // Recourse stays open during a pause: either participant can still
        // open a dispute on an in-flight payment.
        vm.prank(payee);
        processor.initiateDispute(id, "service not delivered");

        vm.expectRevert("Pausable: paused");
        processor.resolveDispute(id, AMOUNT / 2, false);

        processor.unpause();
        processor.resolveDispute(id, AMOUNT / 2, false);

        // _resolveInFavorOfPayer = false → payee (payment.to) wins
        // AMOUNT/2, payer is refunded the rest, owner takes the dispute fee.
        assertEq(token.balanceOf(payee), AMOUNT / 2);
        assertEq(token.balanceOf(address(this)), AMOUNT / 100); // 1% dispute fee
    }

    /// @dev refundEscrow returns funds to the depositor — the user exit
    /// must stay open during a pause (same ruling as the #3795 pins).
    function test_PauseKeepsRefundEscrowOpen() public {
        uint256 id = _createStandardEscrow();

        processor.pause();
        vm.prank(payer);
        processor.refundEscrow(id, "depositor exit during pause");

        assertEq(token.balanceOf(payee), 0);
        assertEq(token.balanceOf(payer), 100e18); // mint minus escrow pull
    }
}
