// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3527 pins: createEscrow/createPayment checked balance+allowance for the
/// principal only, then pulled principal + fees — an exact-amount approval
/// failed with the token's generic error instead of the custom one.
contract EscrowFees3527Test is Test {
    AIToken token;
    AIPowerRental rental;
    PaymentProcessor processor;
    EscrowService escrow;

    address user = makeAddr("user");
    address poor = makeAddr("poor");
    address payee = makeAddr("payee");
    address beneficiary = makeAddr("beneficiary");

    uint256 constant AMOUNT = 1e18;
    // EscrowService fee 0.5% -> 5e15; PaymentProcessor 2.5% + 1% -> 3.5e16.
    uint256 constant ESCROW_TOTAL = 1_005e15;
    uint256 constant PAYMENT_TOTAL = 1_035e15;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken MINTING_COOLDOWN is 1 day
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        processor = new PaymentProcessor(address(token), address(rental));
        escrow = new EscrowService(address(token), address(rental), address(processor));

        processor.authorizePayee(payee);
        processor.authorizePayer(user);
        processor.authorizePayer(poor);
        token.mint(user, 2e18);
        vm.warp(block.timestamp + 1 days + 1); // AIToken MINTING_COOLDOWN is global
        token.mint(poor, AMOUNT); // principal only — fees push the pull over
    }

    // --- EscrowService.createEscrow (pulls amount + 0.5% fee) ---

    function test_EscrowCreate_RevertsInsufficientBalance_WithCustomError() public {
        // balance covers principal only; fee pushes the pull over.
        vm.prank(poor);
        vm.expectRevert("Insufficient balance");
        escrow.createEscrow(
            beneficiary,
            address(0),
            AMOUNT,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.Manual,
            0,
            "pin"
        );
    }

    function test_EscrowCreate_RevertsInsufficientAllowance_WithCustomError() public {
        vm.prank(user);
        token.approve(address(escrow), AMOUNT); // principal only
        vm.prank(user);
        vm.expectRevert("Insufficient allowance");
        escrow.createEscrow(
            beneficiary,
            address(0),
            AMOUNT,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.Manual,
            0,
            "pin"
        );
    }

    function test_EscrowCreate_Succeeds_WithPrincipalPlusFeeApproved() public {
        vm.prank(user);
        token.approve(address(escrow), ESCROW_TOTAL);
        vm.prank(user);
        uint256 id = escrow.createEscrow(
            beneficiary,
            address(0),
            AMOUNT,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.Manual,
            0,
            "pin"
        );
        assertEq(token.balanceOf(address(escrow)), ESCROW_TOTAL);
        assertEq(id, 1); // #3525: payment ids start at 1 — id 0 is never valid
    }

    // --- PaymentProcessor.createPayment (pulls amount + 2.5% + 1% fees) ---

    function test_PaymentCreate_RevertsInsufficientBalance_WithCustomError() public {
        vm.prank(poor);
        vm.expectRevert("Insufficient balance");
        processor.createPayment(payee, AMOUNT, bytes32(0), "pin", PaymentProcessor.ReleaseCondition.Immediate);
    }

    function test_PaymentCreate_RevertsInsufficientAllowance_WithCustomError() public {
        vm.prank(user);
        token.approve(address(processor), AMOUNT); // principal only
        vm.prank(user);
        vm.expectRevert("Insufficient allowance");
        processor.createPayment(payee, AMOUNT, bytes32(0), "pin", PaymentProcessor.ReleaseCondition.Immediate);
    }

    function test_PaymentCreate_Succeeds_WithPrincipalPlusFeesApproved() public {
        vm.prank(user);
        token.approve(address(processor), PAYMENT_TOTAL);
        vm.prank(user);
        uint256 id = processor.createPayment(payee, AMOUNT, bytes32(0), "pin", PaymentProcessor.ReleaseCondition.Immediate);
        assertEq(token.balanceOf(address(processor)), PAYMENT_TOTAL);
        assertEq(id, 1); // #3525: payment ids start at 1 — id 0 is never valid
    }
}
