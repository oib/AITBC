// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/DynamicPricing.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// Verifier double returning empty returndata — the #3522 case: try/catch
/// cannot catch the bool decode failure, so pre-fix the whole
/// submitPerformance reverted instead of recording an unverified
/// submission.
contract EmptyReturndataVerifier {
    fallback() external {}
}

/// Verifier double returning a malformed 32-byte word (2 — neither the
/// canonical false nor true encoding).
contract MalformedWordVerifier {
    fallback() external {
        assembly {
            mstore(0, 2)
            return(0, 32)
        }
    }
}

/// #3522 pins: submitPerformance documents that malformed verifier
/// returndata lands as an unverified submission. The low-level staticcall
/// + raw-word check must treat empty, short, reverting, and malformed
/// responses identically — metrics recorded, withinSLA=false.
contract AIPowerRentalMalformedReturndata3522Test is Test {
    AIToken token;
    DynamicPricing energyPricing;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address publisher = makeAddr("publisher");

    uint256 constant PRICE = 200e18;
    uint256 constant DURATION = 3600;
    bytes32 constant QUOTE_DIGEST = bytes32(uint256(0xC0FFEE));
    string constant RESOURCE = "gpu-001";
    string constant MODEL = "rtx-4060-ti";

    function _deploy(address verifierAddr) internal returns (AIPowerRental rental) {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        rental = new AIPowerRental(address(token), verifierAddr, address(new Groth16Verifier()));
        energyPricing = new DynamicPricing();
        energyPricing.setEnergyPublisher(publisher);
        rental.setEnergyPricing(address(energyPricing));
        rental.authorizeProvider(provider);
        rental.authorizeConsumer(consumer);
        energyPricing.registerEnergyProfile(RESOURCE, provider, MODEL, 165, 300_000_000_000_000_000);
        vm.prank(publisher);
        energyPricing.publishEnergyRate(4_000_000_000_000_000_000, block.timestamp, "operator_reference");
    }

    function _activeAgreement(AIPowerRental rental) internal returns (uint256 id) {
        uint256 fee = (PRICE * rental.platformFeePercentage()) / 10000;
        uint256 total = PRICE + fee;
        token.mint(consumer, total);
        vm.prank(consumer);
        id = rental.createProtectedRental(
            provider, consumer, RESOURCE, MODEL, 1, DURATION, PRICE, total, 1e18, QUOTE_DIGEST
        );
        vm.prank(provider);
        rental.acceptAgreement(id);
        vm.startPrank(consumer);
        token.approve(address(rental), total);
        rental.startRental(id);
        vm.stopPrank();
    }

    function _assertUnverified(AIPowerRental rental, uint256 id) internal {
        vm.prank(provider);
        rental.submitPerformance(id, 100, 99, 99, 100, "proof");
        (uint256 rt, uint256 acc, , , bool withinSLA, ) = rental.getRentalPerformance(id);
        assertFalse(withinSLA);
        assertEq(rt, 100);
        assertEq(acc, 99);
    }

    /// Empty returndata: pre-fix the bool decode reverted the submission.
    function test_EmptyReturndataRecordsUnverified() public {
        AIPowerRental rental = _deploy(address(new EmptyReturndataVerifier()));
        uint256 id = _activeAgreement(rental);
        _assertUnverified(rental, id);
    }

    /// A malformed 32-byte word (value 2) must not verify and must not
    /// revert via abi.decode — only canonical true counts.
    function test_MalformedWordRecordsUnverified() public {
        AIPowerRental rental = _deploy(address(new MalformedWordVerifier()));
        uint256 id = _activeAgreement(rental);
        _assertUnverified(rental, id);
    }

    /// The always-reverting production stub still lands unverified.
    function test_RevertingVerifierRecordsUnverified() public {
        AIPowerRental rental = _deploy(address(new ZKReceiptVerifier()));
        uint256 id = _activeAgreement(rental);
        _assertUnverified(rental, id);
    }
}
