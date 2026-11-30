// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/mocks/MockEnergyPricing.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3510:
 *  - refundEscrow let the buyer of a ProtectedCompute escrow take back 100%
 *    of principal and fee up to one second before the rental window ended —
 *    the provider delivered the compute and was paid nothing.
 *  - The fix bounds buyer cancellation to COMPUTE_CANCELLATION_WINDOW after
 *    funding; later refunds are pro-rated by elapsed delivery time — the
 *    provider keeps the elapsed share of principal, the platform keeps the
 *    elapsed share of the fee.
 */
contract EscrowComputeRefund3510Test is Test {
    AIToken token;
    MockEnergyPricing energy;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address provider = makeAddr("provider");
    address owner = address(this);

    uint256 constant FLOOR = 0.1e18; // reference floor: 1 GPU × 3600 s (#3528)
    // Mock floor now scales with duration: 1 day → 24 × FLOOR = 2.4e18.
    uint256 constant AMOUNT = 10e18;
    uint256 constant DURATION = 1 days;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        energy = new MockEnergyPricing(provider, "rtx4090", FLOOR, 1);
        escrow = new EscrowService(address(token), address(1), address(2));
        escrow.setEnergyPricing(address(energy));

        token.mint(depositor, 100e18);
        vm.startPrank(depositor);
        token.approve(address(escrow), type(uint256).max);
        vm.stopPrank();
    }

    function _create() internal returns (uint256 escrowId, uint256 fee) {
        fee = (AMOUNT * escrow.platformFeePercentage()) / 10000;
        vm.prank(depositor);
        escrowId = escrow.createComputeEscrow(
            provider, "gpu-1", "rtx4090", 1, DURATION, AMOUNT, AMOUNT + fee, 1e18
        );
    }

    /// Headline: one second before the window ends the buyer must NOT get
    /// 100% back — the provider keeps ~all of the principal.
    function test_RefundOneSecondBeforeEndIsProRated() public {
        (uint256 id,) = _create();
        uint256 created = block.timestamp;

        vm.warp(created + DURATION - 1);
        uint256 providerBefore = token.balanceOf(provider);
        uint256 depositorBefore = token.balanceOf(depositor);

        vm.prank(depositor);
        escrow.refundEscrow(id, "late cancel");

        uint256 providerGot = token.balanceOf(provider) - providerBefore;
        uint256 depositorGot = token.balanceOf(depositor) - depositorBefore;

        // Provider earned (DURATION-1)/DURATION of principal.
        uint256 expectedProvider = (AMOUNT * (DURATION - 1)) / DURATION;
        assertEq(providerGot, expectedProvider);
        // Depositor gets only the last second's worth of principal plus the
        // unearned fee share — nowhere near the full amount+fee.
        assertLt(depositorGot, AMOUNT / 100);
        assertGt(providerGot, AMOUNT / 2);
    }

    /// Mid-window refund splits principal roughly in half.
    function test_MidWindowRefundSplitsEvenly() public {
        (uint256 id,) = _create();
        uint256 created = block.timestamp;

        vm.warp(created + DURATION / 2);
        uint256 providerBefore = token.balanceOf(provider);
        uint256 depositorBefore = token.balanceOf(depositor);

        vm.prank(depositor);
        escrow.refundEscrow(id, "mid cancel");

        uint256 providerGot = token.balanceOf(provider) - providerBefore;
        uint256 depositorGot = token.balanceOf(depositor) - depositorBefore;
        uint256 fee = (AMOUNT * escrow.platformFeePercentage()) / 10000;

        assertEq(providerGot, AMOUNT / 2);
        // depositor: unearned principal half + unearned fee half
        assertApproxEqAbs(
            depositorGot,
            AMOUNT / 2 + fee - (fee / 2),
            2
        );
        assertEq(providerGot + depositorGot + (fee / 2), AMOUNT + fee);
    }

    /// Within the cancellation window the buyer still gets a full refund.
    function test_FullRefundInsideCancellationWindow() public {
        (uint256 id,) = _create();
        uint256 fee = (AMOUNT * escrow.platformFeePercentage()) / 10000;

        vm.warp(block.timestamp + 15 minutes - 1);
        uint256 depositorBefore = token.balanceOf(depositor);

        vm.prank(depositor);
        escrow.refundEscrow(id, "changed mind");

        assertEq(token.balanceOf(depositor) - depositorBefore, AMOUNT + fee);
        assertEq(token.balanceOf(provider), 0);
    }

    /// Just past the window the pro-rata rule already applies.
    function test_ProRatedRefundJustPastWindow() public {
        (uint256 id,) = _create();
        uint256 created = block.timestamp;

        vm.warp(created + 15 minutes + 1);
        uint256 providerBefore = token.balanceOf(provider);
        uint256 depositorBefore = token.balanceOf(depositor);

        vm.prank(depositor);
        escrow.refundEscrow(id, "just past window");

        uint256 providerGot = token.balanceOf(provider) - providerBefore;
        // elapsed ≈ 15min of 1 day → provider share is small but non-zero-path
        uint256 elapsed = 15 minutes + 1;
        assertEq(providerGot, (AMOUNT * elapsed) / DURATION);
        assertLt(token.balanceOf(depositor) - depositorBefore, AMOUNT);
    }

    /// The TimeBased release guard still applies — no refund after releaseTime.
    function test_RefundAfterReleaseTimeStillBlocked() public {
        (uint256 id,) = _create();
        vm.warp(block.timestamp + DURATION + 1);
        vm.prank(depositor);
        vm.expectRevert("Release time passed, cannot refund");
        escrow.refundEscrow(id, "too late");
    }

    /// Normal release at window end is unchanged: provider gets principal,
    /// owner gets the fee.
    function test_ReleaseAtWindowEndUnchanged() public {
        (uint256 id, uint256 fee) = _create();
        vm.warp(block.timestamp + DURATION + 1);

        uint256 ownerBefore = token.balanceOf(owner);
        vm.prank(depositor);
        escrow.releaseEscrow(id, "window over");

        assertEq(token.balanceOf(provider), AMOUNT);
        assertEq(token.balanceOf(owner) - ownerBefore, fee);
    }
}
