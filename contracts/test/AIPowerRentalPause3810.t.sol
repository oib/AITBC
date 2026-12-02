// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/DynamicPricing.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3810 pins: AIPowerRental.pause() gated create/start but every
/// settlement completion stayed live — completeRental paid the provider,
/// resolveDispute paid the winner, and expireDispute fell through to the
/// same settlement. Per the pause ruling (completions gate, exits/recourse
/// stay open) those three now carry whenNotPaused; cancelRental,
/// disputeRental, acceptAgreement and the admin setters deliberately stay
/// open.
contract AIPowerRentalPause3810Test is Test {
    AIPowerRental public rental;
    DynamicPricing public energyPricing;
    AIToken public token;
    MockPerfVerifier3810 public verifier;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address publisher = makeAddr("publisher");
    address stranger = makeAddr("stranger");

    uint256 constant PRICE = 200e18;
    uint256 constant DURATION = 3600;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        verifier = new MockPerfVerifier3810();
        rental = new AIPowerRental(
            address(token),
            address(verifier),
            address(new Groth16Verifier())
        );
        energyPricing = new DynamicPricing();
        energyPricing.setEnergyPublisher(publisher);
        rental.setEnergyPricing(address(energyPricing));

        rental.authorizeProvider(provider);
        rental.authorizeConsumer(consumer);
        energyPricing.registerEnergyProfile("gpu-001", provider, "rtx-4060-ti", 165, 300_000_000_000_000_000);
        vm.prank(publisher);
        energyPricing.publishEnergyRate(4_000_000_000_000_000_000, block.timestamp, "operator_reference");
    }

    function _total() internal view returns (uint256) {
        uint256 fee = (PRICE * rental.platformFeePercentage()) / 10000;
        return PRICE + fee;
    }

    function _createAndStart() internal returns (uint256 id) {
        token.mint(consumer, _total());
        vm.prank(consumer);
        id = rental.createRental(provider, consumer, DURATION, PRICE, "GPU", 1);
        vm.prank(provider);
        rental.acceptAgreement(id);
        vm.startPrank(consumer);
        token.approve(address(rental), _total());
        rental.startRental(id);
        vm.stopPrank();
    }

    function _status(uint256 id) internal view returns (AIPowerRental.RentalStatus) {
        (, , , , , , , , AIPowerRental.RentalStatus status, , , ) = rental.getRentalAgreement(id);
        return status;
    }

    /// Active agreement, SLA proven, past endTime — ready to complete.
    function _readyToComplete() internal returns (uint256 id) {
        id = _createAndStart();
        verifier.setResult(true);
        vm.prank(provider);
        rental.submitPerformance(id, 100, 99, 99, 100, "proof");
        vm.warp(block.timestamp + 2 days);
    }

    function test_PauseBlocksCompleteRental() public {
        uint256 id = _readyToComplete();

        rental.pause();
        vm.prank(consumer);
        vm.expectRevert("Pausable: paused");
        rental.completeRental(id);

        rental.unpause();
        vm.prank(consumer);
        rental.completeRental(id);
        assertEq(uint8(_status(id)), uint8(AIPowerRental.RentalStatus.Completed));
        assertEq(token.balanceOf(provider), PRICE);
    }

    function test_PauseBlocksExpireDispute() public {
        uint256 id = _createAndStart();
        vm.prank(consumer);
        rental.disputeRental(id, "consumer disputes");
        vm.warp(block.timestamp + rental.DISPUTE_TIMEOUT() + 1);

        rental.pause();
        vm.prank(stranger);
        vm.expectRevert("Pausable: paused");
        rental.expireDispute(id);

        rental.unpause();
        vm.prank(stranger);
        rental.expireDispute(id);
        assertTrue(rental.getDisputeInfo(id).resolved);
    }

    function test_PauseBlocksResolveDispute() public {
        uint256 id = _createAndStart();
        vm.prank(consumer);
        rental.disputeRental(id, "consumer disputes");

        rental.pause();
        vm.expectRevert("Pausable: paused");
        rental.resolveDispute(id, PRICE, true);

        rental.unpause();
        rental.resolveDispute(id, PRICE, true);
        assertEq(uint8(_status(id)), uint8(AIPowerRental.RentalStatus.Completed));
        assertGt(token.balanceOf(provider), 0);
    }

    /// User exits and the arming flag stay open while paused — only
    /// value-moving completions gate.
    function test_PauseLeavesAcceptAgreementOpen() public {
        token.mint(consumer, _total());
        vm.prank(consumer);
        uint256 id = rental.createRental(provider, consumer, DURATION, PRICE, "GPU", 1);

        rental.pause();
        vm.prank(provider);
        rental.acceptAgreement(id);
        assertTrue(rental.providerAccepted(id));
    }

    function test_PauseLeavesDisputeRentalOpen() public {
        uint256 id = _createAndStart();

        rental.pause();
        vm.prank(consumer);
        rental.disputeRental(id, "recourse stays open");
        assertEq(uint8(_status(id)), uint8(AIPowerRental.RentalStatus.Disputed));
    }

    function test_PauseLeavesCancelRentalOpen() public {
        token.mint(consumer, _total());
        vm.prank(consumer);
        uint256 id = rental.createRental(provider, consumer, DURATION, PRICE, "GPU", 1);

        rental.pause();
        vm.prank(consumer);
        rental.cancelRental(id);
        assertEq(uint8(_status(id)), uint8(AIPowerRental.RentalStatus.Cancelled));
    }
}

contract MockPerfVerifier3810 {
    bool public result;

    function setResult(bool _result) external { result = _result; }

    function verifyPerformanceProof(
        uint256,
        uint256,
        uint256,
        uint256,
        uint256,
        bytes memory
    ) external view returns (bool) {
        return result;
    }
}
