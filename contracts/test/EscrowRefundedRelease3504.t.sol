// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3504 pins: a refunded escrow must never be paid out a second time.
///
/// Pre-fix, _releaseEscrow had no isRefunded check and neither
/// submitSignature nor verifyCondition carried escrowNotRefunded — a
/// depositor could refund a MultiSignature/OracleVerified escrow, then
/// re-collect the amount through the signature/oracle path, paid out of
/// OTHER users' escrowed deposits (the contract's pooled token balance).
contract EscrowRefundedRelease3504Test is Test {
    AIToken token;
    AIPowerRental rental;
    PaymentProcessor processor;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address beneficiary = makeAddr("beneficiary");
    address arbiter = makeAddr("arbiter");
    address oracle1 = makeAddr("oracle1");
    address oracle2 = makeAddr("oracle2");
    address other = makeAddr("other-depositor");
    address otherBeneficiary = makeAddr("other-beneficiary");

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
        vm.warp(block.timestamp + 1 days); // AIToken MINTING_COOLDOWN is global
        token.mint(other, 10e18);
        vm.prank(depositor);
        token.approve(address(escrow), 100e18);
        vm.prank(other);
        token.approve(address(escrow), 10e18);

        escrow.authorizeOracle(oracle1);
        escrow.authorizeOracle(oracle2);
    }

    function _panel2() internal view returns (address[] memory panel) {
        panel = new address[](2);
        panel[0] = oracle1;
        panel[1] = oracle2;
    }

    /// The headline attack: refund a MultiSignature escrow, then have the
    /// depositor + beneficiary (both "controlled" by the attacker) sign it
    /// to release the amount a second time.
    function test_RefundedMultiSigCannotBeSignedOutAgain() public {
        vm.prank(depositor);
        uint256 id = escrow.createEscrow(
            beneficiary,
            arbiter,
            AMOUNT,
            EscrowService.EscrowType.MultiSignature,
            EscrowService.ReleaseCondition.MultiSignature,
            0,
            "refund-then-sign pin"
        );

        // Depositor refunds — allowed for MultiSignature escrows.
        vm.prank(depositor);
        escrow.refundEscrow(id, "buyer changed mind");
        assertEq(token.balanceOf(beneficiary), 0);

        // Both required signers now try to release the refunded escrow.
        vm.prank(depositor);
        vm.expectRevert("Escrow already refunded");
        escrow.submitSignature(id);
        vm.prank(beneficiary);
        vm.expectRevert("Escrow already refunded");
        escrow.submitSignature(id);

        // No second payout happened anywhere.
        assertEq(token.balanceOf(beneficiary), 0);
        (,,,,,,, bool isReleased, bool isRefunded) = escrow.getEscrowAccount(id);
        assertFalse(isReleased);
        assertTrue(isRefunded);
    }

    /// Same class through the oracle path: refund an OracleVerified escrow,
    /// satisfy the panel, and the delayed release must revert.
    function test_RefundedOracleEscrowCannotBeReleasedByOracles() public {
        vm.prank(depositor);
        uint256 id = escrow.createEscrow(
            beneficiary,
            address(0),
            AMOUNT,
            EscrowService.EscrowType.Conditional,
            EscrowService.ReleaseCondition.OracleVerified,
            0,
            "refund-then-oracle pin"
        );
        escrow.assignMultipleOracles(id, _panel2());

        vm.prank(depositor);
        escrow.refundEscrow(id, "condition moot");

        // Oracles keep voting — every call must revert at the guard.
        vm.prank(oracle1);
        vm.expectRevert("Escrow already refunded");
        escrow.verifyCondition(id, true, 90);
        vm.prank(oracle2);
        vm.expectRevert("Escrow already refunded");
        escrow.verifyCondition(id, true, 90);

        assertEq(token.balanceOf(beneficiary), 0);
        (,,,,,,, bool isReleased, bool isRefunded) = escrow.getEscrowAccount(id);
        assertFalse(isReleased);
        assertTrue(isRefunded);
    }

    /// The payout must come out of the refunded escrow's own funds only —
    /// fund a second live escrow so the contract holds OTHER users' money,
    /// then prove the refunded one's re-release attempts cannot touch it.
    function test_RefundedReleaseCannotSpendOtherDeposits() public {
        vm.prank(depositor);
        uint256 id1 = escrow.createEscrow(
            beneficiary,
            arbiter,
            AMOUNT,
            EscrowService.EscrowType.MultiSignature,
            EscrowService.ReleaseCondition.MultiSignature,
            0,
            "refunded one"
        );
        vm.prank(other);
        uint256 id2 = escrow.createEscrow(
            otherBeneficiary,
            arbiter,
            5e17,
            EscrowService.EscrowType.TimeLocked,
            EscrowService.ReleaseCondition.TimeBased,
            block.timestamp + 30 days,
            "live one"
        );

        vm.prank(depositor);
        escrow.refundEscrow(id1, "refund first");

        // Attacker retries the release paths on id1.
        vm.prank(depositor);
        vm.expectRevert("Escrow already refunded");
        escrow.submitSignature(id1);
        vm.prank(depositor);
        vm.expectRevert("Escrow already refunded");
        escrow.releaseEscrow(id1, "manual retry");

        // id2 is untouched and still releasable by its own rules.
        (,,,,,,, bool rel1, bool ref1) = escrow.getEscrowAccount(id1);
        assertFalse(rel1);
        assertTrue(ref1);
        (,, , uint256 amt2, , , , bool rel2, bool ref2) = escrow.getEscrowAccount(id2);
        assertFalse(rel2);
        assertFalse(ref2);
        assertEq(amt2, 5e17);
    }
}
