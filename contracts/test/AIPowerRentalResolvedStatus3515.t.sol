// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3515 pins: resolveDispute must leave a terminal RentalStatus.
/// Disputed (3) is not terminal — the coordinator's funded-readback accepts
/// it, so a dispute-refunded agreement could pass as still escrowed.
contract AIPowerRentalResolvedStatus3515Test is Test {
    AIPowerRental public rental;
    AIToken public token;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address owner = address(this);

    uint256 constant PRICE = 100e18;
    uint256 constant FEE = 2.5e18;
    uint256 constant DEPOSIT = PRICE + FEE;
    uint256 constant DURATION = 3600;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        rental.authorizeProvider(provider);
        rental.authorizeConsumer(consumer);
    }

    function _fundAndStart() internal returns (uint256 agreementId) {
        token.mint(consumer, DEPOSIT);
        vm.prank(consumer);
        agreementId = rental.createRental(provider, consumer, DURATION, PRICE, "GPU", 1);
        vm.startPrank(consumer);
        token.approve(address(rental), DEPOSIT);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(consumer);
        rental.startRental(agreementId);
        vm.stopPrank();
    }

    function _status(uint256 agreementId) internal view returns (AIPowerRental.RentalStatus) {
        (, , , , , , , , AIPowerRental.RentalStatus status, , , ) = rental.getRentalAgreement(agreementId);
        return status;
    }

    /// An unresolved dispute keeps status Disputed — the deposit is still held.
    function test_UnresolvedDisputeStaysDisputed() public {
        _fundAndStart();
        vm.prank(provider);
        rental.disputeRental(0, "bad service");
        assertEq(uint8(_status(0)), uint8(AIPowerRental.RentalStatus.Disputed));
    }

    /// Provider win: terminal Completed — the agreement settled, it is not
    /// still sitting in Disputed limbo.
    function test_ProviderWinResolvesToCompleted() public {
        _fundAndStart();
        vm.prank(provider);
        rental.disputeRental(0, "bad service");
        rental.resolveDispute(0, PRICE, true);

        assertEq(uint8(_status(0)), uint8(AIPowerRental.RentalStatus.Completed));
        // Terminal: the agreement can neither be re-disputed nor re-settled.
        vm.prank(consumer);
        vm.expectRevert("Cannot dispute this agreement");
        rental.disputeRental(0, "again");
        vm.prank(consumer);
        vm.expectRevert();
        rental.completeRental(0);
    }

    /// Consumer win: terminal Cancelled — the deposit was refunded, so the
    /// agreement must read as not-funded to the coordinator's live-status
    /// set {Active, Completed, Disputed}.
    function test_ConsumerWinResolvesToCancelled() public {
        _fundAndStart();
        vm.prank(consumer);
        rental.disputeRental(0, "bad service");
        rental.resolveDispute(0, 0, false);

        assertEq(uint8(_status(0)), uint8(AIPowerRental.RentalStatus.Cancelled));
        assertEq(token.balanceOf(consumer), DEPOSIT);
        vm.prank(provider);
        vm.expectRevert("Cannot dispute this agreement");
        rental.disputeRental(0, "again");
    }
}
