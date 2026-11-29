// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/DynamicPricing.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3513 pins: expireDispute must not settle a consumer-filed dispute at
/// the missing-performance SLA penalty that the dispute freeze itself
/// caused. Disputed status blocks submitPerformance, so an agreement that
/// never got a performance on record re-opens the submission window from
/// the dispute expiry instead of paying out immediately.
contract AIPowerRentalExpireDispute3513Test is Test {
    AIPowerRental public rental;
    DynamicPricing public energyPricing;
    AIToken public token;
    MockPerfVerifier3513 public verifier;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address publisher = makeAddr("publisher");
    address stranger = makeAddr("stranger");

    uint256 constant PRICE = 200e18;
    uint256 constant DURATION = 3600;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        verifier = new MockPerfVerifier3513();
        rental = new AIPowerRental(
            address(token),
            address(verifier),
            address(new Groth16Verifier())
        );
        energyPricing = new DynamicPricing(address(0), address(0), address(token));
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

    /// Headline: consumer disputes at start, provider is frozen out of
    /// submitPerformance for the whole DISPUTE_TIMEOUT, dispute expires —
    /// the provider must get a fresh submission window and can then prove
    /// SLA for the full price instead of eating the 50% penalty.
    function test_DisputeExpiryReopensWindowProviderProvesSla() public {
        uint256 id = _createAndStart();
        vm.prank(consumer);
        rental.disputeRental(id, "consumer disputes at start");

        vm.warp(block.timestamp + rental.DISPUTE_TIMEOUT() + 1);
        vm.prank(stranger);
        rental.expireDispute(id);

        AIPowerRental.DisputeInfo memory di = rental.getDisputeInfo(id);
        assertTrue(di.resolved);
        // Not settled yet — the submission window was re-opened.
        assertEq(uint8(_status(id)), uint8(AIPowerRental.RentalStatus.Active));
        assertEq(token.balanceOf(provider), 0);
        assertEq(token.balanceOf(consumer), 0);

        // Provider attests performance inside the re-opened window.
        verifier.setResult(true);
        vm.prank(provider);
        rental.submitPerformance(id, 100, 99, 99, 100, "proof");
        vm.prank(consumer);
        rental.completeRental(id);

        assertEq(uint8(_status(id)), uint8(AIPowerRental.RentalStatus.Completed));
        // withinSLA -> full price to provider, no consumer refund.
        assertEq(token.balanceOf(provider), PRICE);
        assertEq(token.balanceOf(consumer), 0);
    }

    /// Same freeze, but the provider never submits: after the re-opened
    /// window lapses the agreement settles at the normal penalty economics.
    function test_DisputeExpiryNoSubmissionStillPenalizes() public {
        uint256 id = _createAndStart();
        vm.prank(consumer);
        rental.disputeRental(id, "consumer disputes at start");

        vm.warp(block.timestamp + rental.DISPUTE_TIMEOUT() + 1);
        vm.prank(stranger);
        rental.expireDispute(id);

        // Nothing paid out at expiry — the freeze no longer produces an
        // instant penalty settlement.
        assertEq(token.balanceOf(provider), 0);
        assertEq(token.balanceOf(consumer), 0);

        // Settlement before the re-opened deadline reverts.
        vm.prank(consumer);
        vm.expectRevert("Performance submission window open");
        rental.completeRental(id);

        vm.warp(block.timestamp + rental.performanceSubmissionWindow() + 1);
        vm.prank(consumer);
        rental.completeRental(id);

        uint256 expectedProvider = (PRICE * (10000 - rental.slaPenaltyBps())) / 10000;
        assertEq(token.balanceOf(provider), expectedProvider);
        assertEq(token.balanceOf(consumer), PRICE - expectedProvider);
    }

    /// Guard: a dispute on an agreement that already has a performance
    /// record settles immediately at expiry — the freeze harmed no one.
    function test_DisputeExpiryWithPerformanceSettlesImmediately() public {
        uint256 id = _createAndStart();
        verifier.setResult(true);
        vm.prank(provider);
        rental.submitPerformance(id, 100, 99, 99, 100, "proof");

        vm.prank(consumer);
        rental.disputeRental(id, "late dispute");
        vm.warp(block.timestamp + rental.DISPUTE_TIMEOUT() + 1);
        vm.prank(stranger);
        rental.expireDispute(id);

        assertEq(uint8(_status(id)), uint8(AIPowerRental.RentalStatus.Completed));
        assertEq(token.balanceOf(provider), PRICE);
    }

    /// Guard: a provider that submits a failing (unverified) record inside
    /// the re-opened window still settles at the penalty rate.
    function test_ReopenedWindowFailingSubmissionPenalizes() public {
        uint256 id = _createAndStart();
        vm.prank(consumer);
        rental.disputeRental(id, "consumer disputes at start");
        vm.warp(block.timestamp + rental.DISPUTE_TIMEOUT() + 1);
        vm.prank(stranger);
        rental.expireDispute(id);

        // verifier defaults to false -> unverified record -> withinSLA=false
        vm.prank(provider);
        rental.submitPerformance(id, 99999, 1, 1, 1, "bad");
        vm.prank(consumer);
        rental.completeRental(id);

        uint256 expectedProvider = (PRICE * (10000 - rental.slaPenaltyBps())) / 10000;
        assertEq(token.balanceOf(provider), expectedProvider);
        assertEq(token.balanceOf(consumer), PRICE - expectedProvider);
    }
}

contract MockPerfVerifier3513 {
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
