// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIToken.sol";

/// #3795 pins: EscrowService.pause() gated only escrow creation — all four
/// release paths (releaseEscrow, verifyCondition, submitSignature,
/// executeEmergencyRelease) reached _releaseEscrow/_payout while paused,
/// so a paused contract could still settle in-flight escrows to the
/// beneficiary. Per the pause ruling (completions gate, exits stay open):
/// the four release paths now carry whenNotPaused; refundEscrow stays
/// open as the depositor exit, as do the emergency-request flow and the
/// per-escrow freeze controls.
contract EscrowPauseRelease3795Test is Test {
    AIToken token;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address beneficiary = makeAddr("beneficiary");
    address arbiter = makeAddr("arbiter");
    address oracle = makeAddr("oracle");

    uint256 constant AMOUNT = 1e18;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        escrow = new EscrowService(address(token), address(1), address(2));

        token.mint(depositor, 100e18);
        vm.prank(depositor);
        token.approve(address(escrow), type(uint256).max);
        escrow.authorizeOracle(oracle);
    }

    function _createManual() internal returns (uint256 id) {
        vm.prank(depositor);
        id = escrow.createEscrow(
            beneficiary,
            arbiter,
            AMOUNT,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.Manual,
            0,
            "pause release pin"
        );
    }

    function test_PauseBlocksReleaseEscrow() public {
        uint256 id = _createManual();

        escrow.pause();
        vm.prank(depositor);
        vm.expectRevert("Pausable: paused");
        escrow.releaseEscrow(id, "release while paused");

        escrow.unpause();
        vm.prank(depositor);
        escrow.releaseEscrow(id, "release after unpause");
        assertEq(token.balanceOf(beneficiary), AMOUNT);
    }

    function test_PauseBlocksVerifyCondition() public {
        uint256 id = _createManual();

        escrow.pause();
        vm.prank(oracle);
        vm.expectRevert("Pausable: paused");
        escrow.verifyCondition(id, true, 100);
    }

    function test_PauseBlocksSubmitSignature() public {
        uint256 id = _createManual();

        escrow.pause();
        vm.prank(depositor);
        vm.expectRevert("Pausable: paused");
        escrow.submitSignature(id);
    }

    function test_PauseBlocksExecuteEmergencyRelease() public {
        uint256 id = _createManual();

        escrow.pause();
        vm.expectRevert("Pausable: paused");
        escrow.executeEmergencyRelease(id);
    }

    /// @dev refundEscrow returns funds to the depositor — the user exit
    /// must stay open during a pause (same ruling as cancelBridge).
    function test_PauseKeepsRefundOpen() public {
        uint256 id = _createManual();

        escrow.pause();
        vm.prank(depositor);
        escrow.refundEscrow(id, "depositor exit during pause");
        assertEq(token.balanceOf(beneficiary), 0);
        assertGt(token.balanceOf(depositor), 0);
    }
}
