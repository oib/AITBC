// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/DynamicPricing.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3523 pins: funding-time oracle observations are recorded in the
/// separate funded* fields while the creation-time snapshot stays
/// immutable. On the unfixed contract the funded* fields do not exist, so
/// this file fails to compile — the behavioural pins live in
/// AIPowerRentalSnapshotImmutable3523.t.sol.
contract AIPowerRentalFundedFields3523Test is Test {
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

    function test_FundedFieldsRecordFundingTimeObservations() public {
        uint256 total = _total();
        token.mint(consumer, total);
        vm.prank(consumer);
        uint256 id = rental.createProtectedRental(
            provider, consumer, RESOURCE, MODEL, 1, DURATION, PRICE, total, 1e18, QUOTE_DIGEST
        );

        vm.warp(block.timestamp + 1 hours);
        uint256 fundTime = block.timestamp;
        energyPricing.registerEnergyProfile(RESOURCE, provider, MODEL, FUND_TBP, FUND_EUR);
        vm.prank(publisher);
        energyPricing.publishEnergyRate(FUND_AIT, fundTime, "funding_observation");

        vm.prank(provider);
        rental.acceptAgreement(id);
        vm.startPrank(consumer);
        token.approve(address(rental), total);
        rental.startRental(id);
        vm.stopPrank();

        AIPowerRental.RentalEnergyTerms memory terms = rental.getRentalEnergyTerms(id);
        assertEq(terms.fundedAt, fundTime);
        assertEq(terms.fundedTbpWatts, FUND_TBP);
        assertEq(terms.fundedEurPerKwh, FUND_EUR);
        assertEq(terms.fundedAitPerEur, FUND_AIT);
        assertEq(terms.fundedRateVersion, 2);
        assertEq(terms.fundedRateObservedAt, fundTime);
        assertEq(terms.fundedRateSubmittedAt, fundTime);
        assertEq(terms.fundedRateSourceKind, "funding_observation");
        assertEq(terms.fundedProfileRevision, 2);

        // Creation-time fields remain the creation snapshot.
        assertEq(terms.tbpWatts, CRE_TBP);
        assertEq(terms.aitPerEur, CRE_AIT);
        assertEq(terms.rateVersion, 1);
        assertEq(terms.profileRevision, 1);
        assertEq(terms.rateSourceKind, "operator_reference");
    }

    function test_UnfundedAgreementHasZeroFundedFields() public {
        uint256 total = _total();
        token.mint(consumer, total);
        vm.prank(consumer);
        uint256 id = rental.createProtectedRental(
            provider, consumer, RESOURCE, MODEL, 1, DURATION, PRICE, total, 1e18, QUOTE_DIGEST
        );

        AIPowerRental.RentalEnergyTerms memory terms = rental.getRentalEnergyTerms(id);
        assertEq(terms.fundedAt, 0);
        assertEq(terms.fundedTbpWatts, 0);
        assertEq(terms.fundedEurPerKwh, 0);
        assertEq(terms.fundedAitPerEur, 0);
        assertEq(terms.fundedRateVersion, 0);
        assertEq(terms.fundedRateObservedAt, 0);
        assertEq(terms.fundedRateSubmittedAt, 0);
        assertEq(terms.fundedProfileRevision, 0);
        assertEq(terms.fundedRateSourceKind, "");
    }
}
