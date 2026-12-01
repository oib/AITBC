// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3520: freezeEscrow had no expiry — the owner or the escrow's
 * arbiter could lock funds indefinitely, and a quiet key stranded them
 * forever. The fix records frozenAt and makes escrowNotFrozen
 * timeout-aware (FREEZE_TIMEOUT): inside the window everything stays
 * frozen; after it the release/refund paths reopen. freezeEscrow keeps a
 * strict not-frozen check so a still-frozen escrow cannot be re-frozen to
 * reset the clock.
 */
contract EscrowFreezeTimeout3520Test is Test {
    AIToken token;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address beneficiary = makeAddr("beneficiary");
    address arbiter = makeAddr("arbiter");

    uint256 constant AMOUNT = 1e18;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        escrow = new EscrowService(address(token), address(1), address(2));

        token.mint(depositor, 100e18);
        vm.prank(depositor);
        token.approve(address(escrow), type(uint256).max);
    }

    function _create(uint256 releaseTime) internal returns (uint256) {
        vm.prank(depositor);
        return escrow.createEscrow(
            beneficiary,
            arbiter,
            AMOUNT,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.TimeBased,
            releaseTime,
            "pin"
        );
    }

    /// Inside the freeze window the depositor refund stays blocked; after
    /// FREEZE_TIMEOUT it reopens (releaseTime is still in the future).
    function test_FreezeExpires_RefundReopens() public {
        uint256 releaseTime = block.timestamp + 60 days;
        uint256 id = _create(releaseTime);

        vm.prank(arbiter);
        escrow.freezeEscrow(id, "dispute");

        vm.prank(depositor);
        vm.expectRevert("Escrow is frozen");
        escrow.refundEscrow(id, "too early");

        vm.warp(block.timestamp + escrow.FREEZE_TIMEOUT() + 1);
        assertLt(block.timestamp, releaseTime);

        vm.prank(depositor);
        escrow.refundEscrow(id, "freeze timed out");
        (, , , , , , , , bool isRefunded) = escrow.getEscrowAccount(id);
        assertTrue(isRefunded);
    }

    /// The release path also reopens after the timeout once releaseTime
    /// has passed — a quiet arbiter cannot hold the payout hostage.
    function test_FreezeExpires_ReleaseReopens() public {
        uint256 id = _create(block.timestamp + 40 days);

        vm.prank(arbiter);
        escrow.freezeEscrow(id, "hold");

        vm.warp(block.timestamp + 41 days); // past releaseTime AND timeout

        vm.prank(beneficiary);
        escrow.releaseEscrow(id, "freeze expired");
        assertEq(token.balanceOf(beneficiary), AMOUNT);
    }

    /// A still-frozen escrow cannot be re-frozen after the timeout to
    /// reset frozenAt — the strict check survives the modifier change.
    function test_RefreezeWhileFrozenReverts() public {
        uint256 id = _create(block.timestamp + 60 days);

        vm.prank(arbiter);
        escrow.freezeEscrow(id, "first");

        vm.warp(block.timestamp + escrow.FREEZE_TIMEOUT() + 1);

        vm.prank(arbiter);
        vm.expectRevert("Escrow is frozen");
        escrow.freezeEscrow(id, "extend");
    }

    /// Unfreeze still clears the freeze immediately (frozenAt reset).
    function test_UnfreezeClearsImmediately() public {
        uint256 id = _create(block.timestamp + 60 days);

        vm.prank(arbiter);
        escrow.freezeEscrow(id, "hold");
        vm.prank(arbiter);
        escrow.unfreezeEscrow(id, "cleared");

        vm.prank(depositor);
        escrow.refundEscrow(id, "unfrozen");
    }
}
