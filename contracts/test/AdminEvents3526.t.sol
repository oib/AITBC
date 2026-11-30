// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3526 pins: admin/state-changing functions across the live money set
/// emitted no events. Each listed setter must now log.
contract AdminEvents3526Test is Test {
    AIToken token;
    AIPowerRental rental;
    PaymentProcessor processor;
    EscrowService escrow;

    address oracle = makeAddr("oracle");
    address arbiter = makeAddr("arbiter");
    address payee = makeAddr("payee");
    address payer = makeAddr("payer");
    address verifier = makeAddr("verifier");
    address pricing = makeAddr("pricing");
    address beneficiary = makeAddr("beneficiary");
    address depositor = makeAddr("depositor");

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        processor = new PaymentProcessor(address(token), address(rental));
        escrow = new EscrowService(address(token), address(rental), address(processor));
    }

    // getRecordedLogs drains the buffer on each call — snapshot once.
    function _hasTopic(Vm.Log[] memory logs, bytes32 topic) internal pure returns (bool) {
        for (uint256 i = 0; i < logs.length; i++) {
            if (logs[i].topics.length > 0 && logs[i].topics[0] == topic) return true;
        }
        return false;
    }

    function test_AdminFunctionsEmitEvents() public {
        vm.recordLogs();

        // EscrowService
        escrow.authorizeOracle(oracle);
        escrow.revokeOracle(oracle);
        escrow.setOracleVerificationThreshold(3);
        escrow.setOracleVerificationDelay(1 hours);
        escrow.setEmergencyReleaseVotingThreshold(60);
        escrow.setEmergencyReleaseQuorum(2);
        escrow.setEmergencyReleaseTimelock(1 hours);
        escrow.authorizeArbiter(arbiter);
        escrow.revokeArbiter(arbiter);
        escrow.setEnergyPricing(pricing);
        escrow.authorizeOracle(oracle);
        token.mint(depositor, 2e18);
        vm.warp(block.timestamp + 1 days + 1);
        vm.prank(depositor);
        token.approve(address(escrow), 2e18);
        address[] memory panel = new address[](1);
        panel[0] = oracle;
        vm.prank(depositor);
        uint256 escrowId = escrow.createEscrow(
            beneficiary, address(0), 1e18,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.Manual, 0, "pin"
        );
        escrow.assignMultipleOracles(escrowId, panel);

        // PaymentProcessor
        processor.authorizePayee(payee);
        processor.revokePayee(payee);
        processor.authorizePayer(payer);
        processor.revokePayer(payer);
        processor.authorizeReleaseVerifier(verifier);
        processor.revokeReleaseVerifier(verifier);
        processor.updatePlatformFee(100);

        // AIPowerRental setters
        rental.setEnergyPricing(pricing);
        rental.setFeeRecipient(payee);
        rental.updatePlatformFee(100);
        rental.updateSLAPenaltyBps(500);
        rental.updatePerformanceSubmissionWindow(2 hours);
        rental.setRequireProtectedRentals(true);

        bytes32[18] memory expected = [
            keccak256("OracleAuthorized(address)"),
            keccak256("OracleRevoked(address)"),
            keccak256("OracleVerificationThresholdUpdated(uint256)"),
            keccak256("OracleVerificationDelayUpdated(uint256)"),
            keccak256("EmergencyReleaseVotingThresholdUpdated(uint256)"),
            keccak256("EmergencyReleaseQuorumUpdated(uint256)"),
            keccak256("EmergencyReleaseTimelockUpdated(uint256)"),
            keccak256("ArbiterAuthorized(address)"),
            keccak256("ArbiterRevoked(address)"),
            keccak256("EnergyPricingUpdated(address)"),
            keccak256("OraclesAssigned(uint256,uint256)"),
            keccak256("PayeeAuthorized(address)"),
            keccak256("PayeeRevoked(address)"),
            keccak256("PayerAuthorized(address)"),
            keccak256("PayerRevoked(address)"),
            keccak256("ReleaseVerifierAuthorized(address)"),
            keccak256("ReleaseVerifierRevoked(address)"),
            keccak256("PlatformFeeUpdated(uint256)")
        ];
        Vm.Log[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < expected.length; i++) {
            assertTrue(_hasTopic(logs, expected[i]), "missing event topic");
        }
    }

    // AIPowerRental-only signatures (distinct topics from PaymentProcessor's
    // identically-named PlatformFeeUpdated are impossible — same signature,
    // so assert the rental-specific ones separately).
    function test_RentalAdminEventsEmit() public {
        vm.recordLogs();
        rental.setFeeRecipient(payee);
        rental.updateSLAPenaltyBps(500);
        rental.updatePerformanceSubmissionWindow(2 hours);
        rental.setRequireProtectedRentals(true);
        rental.updatePlatformFee(100);

        bytes32[5] memory expected = [
            keccak256("FeeRecipientUpdated(address)"),
            keccak256("SLAPenaltyUpdated(uint256)"),
            keccak256("PerformanceSubmissionWindowUpdated(uint256)"),
            keccak256("RequireProtectedRentalsUpdated(bool)"),
            keccak256("PlatformFeeUpdated(uint256)")
        ];
        Vm.Log[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < expected.length; i++) {
            assertTrue(_hasTopic(logs, expected[i]), "missing rental event topic");
        }
    }
}
