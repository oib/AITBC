// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3506 pins: setReleaseCondition is write-once and depositor-only.
///
/// Pre-fix any participant (depositor, beneficiary, arbiter) could call it
/// repeatedly. Each call reset conditionMet, verificationCount,
/// verificationTime and finalVerificationTime and pushed another oracle
/// onto assignedOracles — while oracleHasVerified latches stayed set, so
/// the panel could never vote again. The attack: an OracleVerified escrow
/// whose panel voted "met" during the release delay could be reset by the
/// depositor and then refunded — the beneficiary is paid nothing.
contract EscrowReleaseConditionWriteOnce3506Test is Test {
    AIToken token;
    AIPowerRental rental;
    PaymentProcessor processor;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address beneficiary = makeAddr("beneficiary");
    address arbiter = makeAddr("arbiter");
    address oracle1 = makeAddr("oracle1");
    address oracle2 = makeAddr("oracle2");

    uint256 constant AMOUNT = 1e18;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken MINTING_COOLDOWN is 1 day
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        processor = new PaymentProcessor(address(token), address(rental));
        escrow = new EscrowService(address(token), address(rental), address(processor));

        token.mint(depositor, 100e18);
        vm.prank(depositor);
        token.approve(address(escrow), 100e18);

        escrow.authorizeOracle(oracle1);
        escrow.authorizeOracle(oracle2);
    }

    function _createOracleVerified() internal returns (uint256 id) {
        vm.prank(depositor);
        id = escrow.createEscrow(
            beneficiary,
            arbiter,
            AMOUNT,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.OracleVerified,
            0,
            "pin"
        );
        vm.prank(depositor);
        escrow.setReleaseCondition(id, keccak256("perf>=99"), address(0), "perf proof");

        address[] memory panel = new address[](2);
        panel[0] = oracle1;
        panel[1] = oracle2;
        escrow.assignMultipleOracles(id, panel);
    }

    /// The headline attack: panel votes met, release delay pending, depositor
    /// tries to wipe the verdict and refund. Pre-fix the reset succeeded and
    /// refundEscrow then paid the depositor while the latched oracles could
    /// never vote again.
    function test_DepositorCannotResetMetVerdict() public {
        uint256 id = _createOracleVerified();

        vm.prank(oracle1);
        escrow.verifyCondition(id, true, 95);
        vm.prank(oracle2);
        escrow.verifyCondition(id, true, 95);

        // Verdict is met; release is inside the oracle delay window.
        vm.prank(depositor);
        vm.expectRevert("Release condition already set");
        escrow.setReleaseCondition(id, keccak256("other"), oracle1, "reset");

        // The verified release still pays the beneficiary after the delay.
        vm.warp(block.timestamp + escrow.oracleVerificationDelay());
        vm.prank(depositor);
        escrow.releaseEscrow(id, "verified");
        assertEq(token.balanceOf(beneficiary), AMOUNT);
    }

    /// Write-once means once — even before any verdict the condition cannot
    /// be rewritten (no oracle swap, no condition-hash change).
    function test_SecondSetRejectedEvenBeforeVerdict() public {
        uint256 id = _createOracleVerified();

        vm.prank(depositor);
        vm.expectRevert("Release condition already set");
        escrow.setReleaseCondition(id, keccak256("other"), oracle2, "rewrite");
    }

    /// Non-depositor participants (beneficiary, arbiter) must not set or
    /// reset the condition at all.
    function test_NonDepositorCannotSetCondition() public {
        vm.prank(depositor);
        uint256 id = escrow.createEscrow(
            beneficiary,
            arbiter,
            AMOUNT,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.OracleVerified,
            0,
            "pin"
        );

        vm.prank(beneficiary);
        vm.expectRevert("Only depositor sets release condition");
        escrow.setReleaseCondition(id, keccak256("perf>=99"), oracle1, "perf proof");

        vm.prank(arbiter);
        vm.expectRevert("Only depositor sets release condition");
        escrow.setReleaseCondition(id, keccak256("perf>=99"), oracle1, "perf proof");
    }
}
