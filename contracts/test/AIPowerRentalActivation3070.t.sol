// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/DynamicPricing.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// Verifier double for #3070 HIGH-6 pins: returns a configurable bool or
/// reverts, so the contract's failure semantics can be exercised without the
/// always-reverting production stub.
contract MockPerfVerifier {
    bool public result;
    bool public shouldRevert;

    function setResult(bool _result) external { result = _result; }
    function setRevert(bool _revert) external { shouldRevert = _revert; }

    function verifyPerformanceProof(
        uint256,
        uint256,
        uint256,
        uint256,
        uint256,
        bytes memory
    ) external view returns (bool) {
        require(!shouldRevert, "verifier exploded");
        return result;
    }
}

/// #3070 AUDIT-EVM-RENTAL-ACTIVATION-1 pins: activation-blocker contract
/// fixes — settlement-unit-scale bounds, provider-bound performance
/// submission, uniform verifier failure semantics, provider consent,
/// revocation revalidation at funding, ownership-renunciation guard,
/// fee-recipient split, funding deadline, settlement-param snapshots, and
/// the dispute-timeout escape.
contract AIPowerRentalActivation3070Test is Test {
    AIPowerRental public rental;
    DynamicPricing public energyPricing;
    AIToken public token;
    MockPerfVerifier public verifier;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address publisher = makeAddr("publisher");
    address stranger = makeAddr("stranger");

    uint256 constant PRICE = 200e18;
    uint256 constant DURATION = 3600;
    bytes32 constant QUOTE_DIGEST = bytes32(uint256(0xC0FFEE));
    string constant RESOURCE = "gpu-001";
    string constant MODEL = "rtx-4060-ti";

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        verifier = new MockPerfVerifier();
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

        energyPricing.registerEnergyProfile(RESOURCE, provider, MODEL, 165, 300_000_000_000_000_000);
        vm.prank(publisher);
        energyPricing.publishEnergyRate(4_000_000_000_000_000_000, block.timestamp, "operator_reference");
    }

    function _total() internal view returns (uint256) {
        uint256 fee = (PRICE * rental.platformFeePercentage()) / 10000;
        return PRICE + fee;
    }

    function _createProtected() internal returns (uint256 agreementId) {
        uint256 total = _total();
        token.mint(consumer, total);
        vm.prank(consumer);
        agreementId = rental.createProtectedRental(
            provider,
            consumer,
            RESOURCE,
            MODEL,
            1,
            DURATION,
            PRICE,
            total,
            1e18,
            QUOTE_DIGEST
        );
    }

    function _createLegacy() internal returns (uint256 agreementId) {
        token.mint(consumer, _total());
        vm.prank(consumer);
        agreementId = rental.createRental(provider, consumer, DURATION, PRICE, "GPU", 1);
    }

    function _acceptAndStart(uint256 agreementId) internal {
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(consumer);
        token.approve(address(rental), _total());
        rental.startRental(agreementId);
        vm.stopPrank();
    }

    function _endTime(uint256 agreementId) internal view returns (uint256) {
        (, , , , , , uint256 endTime, , , , , ) = rental.getRentalAgreement(agreementId);
        return endTime;
    }

    // ---------------------------------------------------------------
    // HIGH-2: settlementUnitScale bounds
    // ---------------------------------------------------------------

    /// scale=1 passed DynamicPricing's own check but collapsed the floor —
    /// the contract must reject any scale below the token's atomic-per-token
    /// scale (1e18 for AITBC) and above DynamicPricing's ceiling.
    function test_SettlementUnitScaleBounds() public {
        uint256 total = _total();
        token.mint(consumer, total * 2);
        vm.prank(consumer);
        vm.expectRevert("Settlement unit scale out of range");
        rental.createProtectedRental(provider, consumer, RESOURCE, MODEL, 1, DURATION, PRICE, total, 1, QUOTE_DIGEST);

        vm.prank(consumer);
        vm.expectRevert("Settlement unit scale out of range");
        rental.createProtectedRental(
            provider, consumer, RESOURCE, MODEL, 1, DURATION, PRICE, total, 1e36 + 1, QUOTE_DIGEST
        );

        // Boundary value 1e18 is accepted.
        vm.prank(consumer);
        uint256 id = rental.createProtectedRental(
            provider, consumer, RESOURCE, MODEL, 1, DURATION, PRICE, total, 1e18, QUOTE_DIGEST
        );
        assertEq(id, 0);
    }

    // ---------------------------------------------------------------
    // CRIT-1 chain side: quote digest binding
    // ---------------------------------------------------------------

    function test_QuoteDigestStoredAndReadable() public {
        uint256 id = _createProtected();
        assertEq(rental.agreementQuoteDigest(id), QUOTE_DIGEST);
        AIPowerRental.RentalEnergyTerms memory terms = rental.getRentalEnergyTerms(id);
        assertEq(terms.quoteDigest, QUOTE_DIGEST);
        assertEq(terms.fundingDeadline, terms.createdAt + rental.MAX_FUNDING_DELAY());
    }

    function test_ZeroQuoteDigestRejected() public {
        uint256 total = _total();
        token.mint(consumer, total);
        vm.prank(consumer);
        vm.expectRevert("Quote digest required");
        rental.createProtectedRental(
            provider, consumer, RESOURCE, MODEL, 1, DURATION, PRICE, total, 1e18, bytes32(0)
        );
    }

    // ---------------------------------------------------------------
    // Provider consent + revocation revalidation
    // ---------------------------------------------------------------

    function test_StartRentalRequiresProviderConsent() public {
        uint256 id = _createLegacy();
        vm.startPrank(consumer);
        token.approve(address(rental), _total());
        vm.expectRevert("Provider has not accepted the agreement");
        rental.startRental(id);
        vm.stopPrank();

        vm.prank(provider);
        rental.acceptAgreement(id);
        vm.prank(consumer);
        rental.startRental(id);
        (, , , , , , , , AIPowerRental.RentalStatus status, , , ) = rental.getRentalAgreement(id);
        assertEq(uint8(status), uint8(AIPowerRental.RentalStatus.Active));
    }

    function test_AcceptAgreementRejectsWrongCallerAndDoubleAccept() public {
        uint256 id = _createLegacy();
        vm.prank(stranger);
        vm.expectRevert("Only agreement provider can accept");
        rental.acceptAgreement(id);

        vm.prank(provider);
        rental.acceptAgreement(id);
        vm.prank(provider);
        vm.expectRevert("Provider already accepted");
        rental.acceptAgreement(id);
    }

    function test_RevocationBetweenCreateAndStartBlocksFunding() public {
        uint256 id = _createLegacy();
        vm.prank(provider);
        rental.acceptAgreement(id);
        rental.revokeProvider(provider);
        vm.startPrank(consumer);
        token.approve(address(rental), _total());
        vm.expectRevert("Provider authorization revoked");
        rental.startRental(id);
        vm.stopPrank();
    }

    function test_ConsumerRevocationBlocksFunding() public {
        uint256 id = _createLegacy();
        vm.prank(provider);
        rental.acceptAgreement(id);
        rental.revokeConsumer(consumer);
        vm.startPrank(consumer);
        token.approve(address(rental), _total());
        vm.expectRevert("Consumer authorization revoked");
        rental.startRental(id);
        vm.stopPrank();
    }

    // ---------------------------------------------------------------
    // Funding deadline (protected only)
    // ---------------------------------------------------------------

    function test_FundingDeadlineBoundsStaleFloor() public {
        uint256 id = _createProtected();
        vm.prank(provider);
        rental.acceptAgreement(id);
        vm.warp(block.timestamp + rental.MAX_FUNDING_DELAY() + 1);
        vm.startPrank(consumer);
        token.approve(address(rental), _total());
        vm.expectRevert("Funding deadline passed");
        rental.startRental(id);
        vm.stopPrank();
    }

    // ---------------------------------------------------------------
    // HIGH-4 + HIGH-6: provider-bound performance, uniform failure path
    // ---------------------------------------------------------------

    function test_ForeignProviderCannotSubmitPerformance() public {
        uint256 id = _createLegacy();
        _acceptAndStart(id);
        address otherProvider = makeAddr("otherProvider");
        rental.authorizeProvider(otherProvider);
        vm.prank(otherProvider);
        vm.expectRevert("Only agreement provider can submit performance");
        rental.submitPerformance(id, 100, 99, 99, 100, "");
    }

    function test_VerifierFalseRecordsUnverifiedNotRevert() public {
        uint256 id = _createLegacy();
        _acceptAndStart(id);
        verifier.setResult(false);
        vm.prank(provider);
        rental.submitPerformance(id, 100, 99, 99, 100, "proof");
        (uint256 rt, , , , bool withinSLA, uint256 lastUpdate) = rental.getRentalPerformance(id);
        assertEq(rt, 100);
        assertFalse(withinSLA);
        assertGt(lastUpdate, 0);
    }

    function test_VerifierRevertRecordsUnverified() public {
        uint256 id = _createLegacy();
        _acceptAndStart(id);
        verifier.setRevert(true);
        vm.prank(provider);
        rental.submitPerformance(id, 100, 99, 99, 100, "proof");
        (, , , , bool withinSLA, uint256 lastUpdate) = rental.getRentalPerformance(id);
        assertFalse(withinSLA);
        assertGt(lastUpdate, 0);
    }

    function test_VerifierTrueGrantsSLAPath() public {
        uint256 id = _createLegacy();
        _acceptAndStart(id);
        verifier.setResult(true);
        vm.prank(provider);
        rental.submitPerformance(id, 100, 99, 99, 100, "proof");
        (,,,, bool withinSLA, ) = rental.getRentalPerformance(id);
        assertTrue(withinSLA);
        (, , , , , , , , , , , bytes32 proofHash) = rental.getRentalAgreement(id);
        assertTrue(proofHash != bytes32(0));
    }

    function test_OverwriteBySameProviderStillBound() public {
        // The named provider may resubmit (overwrite) — that is their right;
        // the pin is that ONLY they can.
        uint256 id = _createLegacy();
        _acceptAndStart(id);
        verifier.setResult(true);
        vm.prank(provider);
        rental.submitPerformance(id, 100, 99, 99, 100, "p1");
        vm.prank(provider);
        rental.submitPerformance(id, 5000, 50, 50, 1, "p2");
        (,,,, bool withinSLA, ) = rental.getRentalPerformance(id);
        assertFalse(withinSLA); // second submission's metrics fail SLA
    }

    // ---------------------------------------------------------------
    // Ownership renunciation + fee recipient
    // ---------------------------------------------------------------

    function test_RenounceOwnershipDisabled() public {
        vm.expectRevert("AIPowerRental: renounceOwnership disabled; transfer ownership instead");
        rental.renounceOwnership();
    }

    function test_FeeRecipientSeparatesFromOwner() public {
        uint256 id = _createLegacy();
        _acceptAndStart(id);
        address newRecipient = makeAddr("feeRecipient");
        rental.setFeeRecipient(newRecipient);
        uint256 endTime = _endTime(id);
        vm.warp(endTime + 1);
        vm.prank(provider);
        // verifier unset -> result=false -> unverified record -> penalty path
        rental.submitPerformance(id, 100, 99, 99, 100, "");
        vm.prank(consumer);
        rental.completeRental(id);
        uint256 fee = (PRICE * rental.platformFeePercentage()) / 10000;
        assertEq(token.balanceOf(newRecipient), fee);
        assertEq(token.balanceOf(address(this)), 0);
    }

    // ---------------------------------------------------------------
    // Settlement-param snapshots
    // ---------------------------------------------------------------

    function test_SlaPenaltySnapshotNotRetroactive() public {
        uint256 id = _createLegacy();
        _acceptAndStart(id);
        // Owner zeroes the penalty AFTER creation — the agreement must still
        // settle under the 5000 bps it was created with.
        rental.updateSLAPenaltyBps(0);
        uint256 endTime = _endTime(id);
        vm.warp(endTime + rental.performanceSubmissionWindow() + 1);
        vm.prank(consumer);
        rental.completeRental(id);
        uint256 expectedProvider = (PRICE * (10000 - 5000)) / 10000;
        assertEq(token.balanceOf(provider), expectedProvider);
    }

    // ---------------------------------------------------------------
    // Dispute timeout escape
    // ---------------------------------------------------------------

    function test_DisputeTimeoutSettlesThroughNormalPath() public {
        uint256 id = _createLegacy();
        _acceptAndStart(id);
        vm.prank(consumer);
        rental.disputeRental(id, "service dispute");

        // Past end + submission window but well inside DISPUTE_TIMEOUT:
        // the escape must not fire early.
        uint256 endTime = _endTime(id);
        vm.warp(endTime + rental.performanceSubmissionWindow() + 1);
        vm.expectRevert("Dispute timeout not reached");
        rental.expireDispute(id);

        // After the timeout anyone can unstick it — use a stranger to prove
        // the escape is permissionless. No performance was ever submitted,
        // so the dispute freeze re-opens the submission window (#3513)
        // instead of settling immediately.
        vm.warp(block.timestamp + rental.DISPUTE_TIMEOUT());
        vm.prank(stranger);
        rental.expireDispute(id);

        AIPowerRental.DisputeInfo memory di = rental.getDisputeInfo(id);
        assertTrue(di.resolved);
        (, , , , , , , , AIPowerRental.RentalStatus status, , , ) = rental.getRentalAgreement(id);
        assertEq(uint8(status), uint8(AIPowerRental.RentalStatus.Active));
        assertEq(token.balanceOf(provider), 0);

        // Once the re-opened window lapses with no submission, settlement
        // proceeds through the normal path at penalty economics.
        vm.warp(block.timestamp + rental.performanceSubmissionWindow() + 1);
        vm.prank(consumer);
        rental.completeRental(id);
        (, , , , , , , , status, , , ) = rental.getRentalAgreement(id);
        assertEq(uint8(status), uint8(AIPowerRental.RentalStatus.Completed));
        uint256 expectedProvider = (PRICE * (10000 - rental.slaPenaltyBps())) / 10000;
        assertEq(token.balanceOf(provider), expectedProvider);
    }
}
