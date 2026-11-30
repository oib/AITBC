// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/DynamicPricing.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3523 pins: AIPowerRental.startRental must not overwrite the
/// creation-time rate/profile snapshot. The pinned floor and quote digest
/// are frozen at creation; overwriting tbpWatts/eurPerKwh/aitPerEur/
/// rateVersion/rateObservedAt/rateSubmittedAt/rateSourceKind/
/// profileRevision at funding leaves the stored energy terms internally
/// inconsistent. This file references only fields that exist on the
/// unfixed contract so the pins die behaviourally, not at compile time.
contract AIPowerRentalSnapshotImmutable3523Test is Test {
    AIPowerRental public rental;
    DynamicPricing public energyPricing;
    AIToken public token;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address publisher = makeAddr("publisher");

    uint256 constant PRICE = 200e18;
    uint256 constant DURATION = 3600;
    bytes32 constant QUOTE_DIGEST = bytes32(uint256(0xC0FFEE));
    string constant RESOURCE = "gpu-001";
    string constant MODEL = "rtx-4060-ti";

    uint256 constant CRE_TBP = 165;
    uint256 constant CRE_EUR = 300_000_000_000_000_000;
    uint256 constant CRE_AIT = 4_000_000_000_000_000_000;
    uint256 constant FUND_TBP = 250;
    uint256 constant FUND_EUR = 350_000_000_000_000_000;
    uint256 constant FUND_AIT = 5_000_000_000_000_000_000;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        rental = new AIPowerRental(
            address(token),
            address(new ZKReceiptVerifier()),
            address(new Groth16Verifier())
        );
        energyPricing = new DynamicPricing();
        energyPricing.setEnergyPublisher(publisher);
        rental.setEnergyPricing(address(energyPricing));

        rental.authorizeProvider(provider);
        rental.authorizeConsumer(consumer);

        energyPricing.registerEnergyProfile(RESOURCE, provider, MODEL, CRE_TBP, CRE_EUR);
        vm.prank(publisher);
        energyPricing.publishEnergyRate(CRE_AIT, block.timestamp, "operator_reference");
    }

    function _total() internal view returns (uint256) {
        uint256 fee = (PRICE * rental.platformFeePercentage()) / 10000;
        return PRICE + fee;
    }

    /// Rotate the oracle inputs between creation and funding so the two
    /// snapshots observably differ.
    function _rotateOracle() internal {
        energyPricing.registerEnergyProfile(RESOURCE, provider, MODEL, FUND_TBP, FUND_EUR);
        vm.prank(publisher);
        energyPricing.publishEnergyRate(FUND_AIT, block.timestamp, "funding_observation");
    }

    function test_CreationSnapshotSurvivesFunding() public {
        uint256 total = _total();
        token.mint(consumer, total);
        vm.prank(consumer);
        uint256 id = rental.createProtectedRental(
            provider, consumer, RESOURCE, MODEL, 1, DURATION, PRICE, total, 1e18, QUOTE_DIGEST
        );

        vm.warp(block.timestamp + 1 hours);
        _rotateOracle();

        vm.prank(provider);
        rental.acceptAgreement(id);
        vm.startPrank(consumer);
        token.approve(address(rental), total);
        rental.startRental(id);
        vm.stopPrank();

        AIPowerRental.RentalEnergyTerms memory terms = rental.getRentalEnergyTerms(id);
        // Creation-time snapshot must be untouched by funding.
        assertEq(terms.tbpWatts, CRE_TBP, "tbpWatts overwritten at funding");
        assertEq(terms.eurPerKwh, CRE_EUR, "eurPerKwh overwritten at funding");
        assertEq(terms.aitPerEur, CRE_AIT, "aitPerEur overwritten at funding");
        assertEq(terms.rateVersion, 1, "rateVersion overwritten at funding");
        assertEq(terms.profileRevision, 1, "profileRevision overwritten at funding");
        assertEq(terms.rateSourceKind, "operator_reference", "rateSourceKind overwritten");
        assertEq(terms.quoteDigest, QUOTE_DIGEST);
        assertGt(terms.fundedAt, terms.createdAt, "fundedAt not stamped");
    }

    function test_FloorAndDigestStillPinnedAfterFunding() public {
        uint256 total = _total();
        token.mint(consumer, total);
        vm.prank(consumer);
        uint256 id = rental.createProtectedRental(
            provider, consumer, RESOURCE, MODEL, 1, DURATION, PRICE, total, 1e18, QUOTE_DIGEST
        );
        uint256 floorAtCreate = rental.getRentalEnergyTerms(id).netEnergyFloor;
        assertGt(floorAtCreate, 0);

        vm.warp(block.timestamp + 1 hours);
        _rotateOracle();

        vm.prank(provider);
        rental.acceptAgreement(id);
        vm.startPrank(consumer);
        token.approve(address(rental), total);
        rental.startRental(id);
        vm.stopPrank();

        AIPowerRental.RentalEnergyTerms memory terms = rental.getRentalEnergyTerms(id);
        assertEq(terms.netEnergyFloor, floorAtCreate, "floor drifted");
        assertEq(terms.quoteDigest, QUOTE_DIGEST);
        // The snapshot that produced the floor must still describe it:
        // funding-time values must not have replaced it.
        assertEq(terms.aitPerEur, CRE_AIT);
        assertEq(terms.eurPerKwh, CRE_EUR);
    }
}
