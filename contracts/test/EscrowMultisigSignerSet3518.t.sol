// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIToken.sol";

/// #3518 pins: the multisig signer set was never stored — submitSignature
/// counted ANY participant (arbiter included), so arbiter+beneficiary
/// could release without the depositor's signature, and the
/// MultiSigRelease record reported 0 signatures forever.
contract EscrowMultisigSignerSet3518Test is Test {
    AIToken token;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address beneficiary = makeAddr("beneficiary");
    address arbiter = makeAddr("arbiter");
    address stranger = makeAddr("stranger");

    uint256 constant AMOUNT = 1e18;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        escrow = new EscrowService(address(token), address(1), address(2));

        token.mint(depositor, 100e18);
        vm.prank(depositor);
        token.approve(address(escrow), type(uint256).max);
    }

    function _createMultisig() internal returns (uint256) {
        vm.prank(depositor);
        return escrow.createEscrow(
            beneficiary,
            arbiter,
            AMOUNT,
            EscrowService.EscrowType.MultiSignature,
            EscrowService.ReleaseCondition.MultiSignature,
            0,
            "signer set pin"
        );
    }

    /// Headline exploit: arbiter + beneficiary signed and released the
    /// escrow with zero depositor involvement. Post-fix the arbiter is
    /// outside the stored signer set {depositor, beneficiary}.
    /// Dies unfixed (the arbiter's signature counts toward the threshold).
    function test_ArbiterCannotSign() public {
        uint256 id = _createMultisig();

        vm.prank(arbiter);
        vm.expectRevert("Not a required signer");
        escrow.submitSignature(id);

        // And the beneficiary alone cannot reach the threshold either.
        vm.prank(beneficiary);
        escrow.submitSignature(id);
        vm.prank(arbiter);
        vm.expectRevert("Not a required signer");
        escrow.submitSignature(id);
        assertEq(token.balanceOf(beneficiary), 0);
    }

    /// A non-participant stranger is still refused by onlyParticipant
    /// before the signer-set check matters.
    function test_StrangerCannotSign() public {
        uint256 id = _createMultisig();
        vm.prank(stranger);
        vm.expectRevert("Not escrow participant");
        escrow.submitSignature(id);
    }

    /// The record the audit flagged: getMultiSigRelease reported
    /// currentSignatures=0 and isExecuted=false forever because
    /// submitSignature only bumped the EscrowAccount counters.
    function test_MultiSigRecordTracksSignatures() public {
        uint256 id = _createMultisig();

        vm.prank(depositor);
        escrow.submitSignature(id);

        (, uint256 required, uint256 current, , bool executed) = escrow.getMultiSigRelease(id);
        assertEq(required, 2);
        assertEq(current, 1);
        assertFalse(executed);

        vm.prank(beneficiary);
        escrow.submitSignature(id);

        (, required, current, , executed) = escrow.getMultiSigRelease(id);
        assertEq(current, 2);
        assertTrue(executed);
        assertEq(token.balanceOf(beneficiary), AMOUNT);
    }
}
