// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3519 pins: both contracts pay platform fees to owner() — a renounce
/// would brick every release (fee transfer to address(0) reverts).
/// renounceOwnership now reverts, matching the #3070/#3627 pattern.
contract EscrowRenounceOwnership3519Test is Test {
    AIToken token;
    AIPowerRental rental;
    PaymentProcessor processor;
    EscrowService escrow;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        processor = new PaymentProcessor(address(token), address(rental));
        escrow = new EscrowService(address(token), address(rental), address(processor));
    }

    /// EscrowService releases pay fees to owner() — renouncing must revert.
    /// Dies unfixed (OZ renounceOwnership succeeds, owner() becomes 0).
    function test_EscrowServiceRenounceReverts() public {
        vm.expectRevert("EscrowService: renounceOwnership disabled; transfer ownership instead");
        escrow.renounceOwnership();
        assertEq(escrow.owner(), address(this));
    }

    /// PaymentProcessor dispute payouts and fee claims pay owner() — same.
    function test_PaymentProcessorRenounceReverts() public {
        vm.expectRevert("PaymentProcessor: renounceOwnership disabled; transfer ownership instead");
        processor.renounceOwnership();
        assertEq(processor.owner(), address(this));
    }

    /// Non-owners still cannot call it at all (onlyOwner preserved).
    function test_RenounceStillOwnerGated() public {
        vm.prank(makeAddr("rando"));
        vm.expectRevert();
        escrow.renounceOwnership();
        vm.prank(makeAddr("rando"));
        vm.expectRevert();
        processor.renounceOwnership();
    }
}
