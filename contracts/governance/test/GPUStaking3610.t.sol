// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/GPUStaking.sol";
import "./GPUStaking.t.sol";

/// #3610 pins (AUDIT-CT-GOV-GPUSTAKING-PAUSE-FREEZES-PRINCIPAL-1):
/// emergencyPause() used to freeze EVERYTHING — unstakeGPU and
/// claimRewards carried validPool, so a paused pool trapped staked
/// principal and banked rewards indefinitely, and rewardPool funding had
/// no withdrawal path at all. isActive==false is exclusively the pause
/// state (no close path exists), so exits now gate on poolExists:
/// unstakeGPU/claimRewards stay open while paused, entry points stay
/// frozen, pause/unpause emit events, and the owner can recover
/// rewardPool funding not owed to settled claims via
/// withdrawUnallocatedRewards (bounded by poolBankedTotal).
contract GPUStaking3610Test is Test {
    StakingMockToken token;
    GPUStaking staking;

    address provider = address(0xA);
    address provider2 = address(0xB);

    uint256 constant STAKE = 100e18;
    uint256 constant POWER = 100;

    // Mirror the contract events for vm.expectEmit.
    event EmergencyPauseActivated(uint256 poolCount, uint256 timestamp);
    event EmergencyPauseDeactivated(uint256 poolCount, uint256 timestamp);
    event UnallocatedRewardsWithdrawn(uint256 indexed poolId, uint256 amount);

    function setUp() public {
        token = new StakingMockToken();
        staking = new GPUStaking(address(token));

        token.transfer(provider, 1_000e18);
        token.transfer(provider2, 1_000e18);

        // Full utilization so rewards accrue at the pool rate.
        staking.updateUtilizationRate(1, 10000);
    }

    function _stake(address who, uint256 poolId, uint256 power, uint256 amount) internal {
        vm.startPrank(who);
        token.approve(address(staking), amount);
        staking.stakeGPU(poolId, power, amount, 7 days, "{}");
        vm.stopPrank();
    }

    function _fundPool(uint256 poolId, uint256 amount) internal {
        token.approve(address(staking), amount);
        staking.updateRewardPool(poolId, amount);
    }

    /// Pause must not trap principal: unstakeGPU returns the provider's
    /// pool contribution in full while the pool is paused, and the
    /// rewards it banks on the way out stay claimable.
    function test_PauseStillAllowsFullUnstake() public {
        uint256 t0 = block.timestamp;
        _stake(provider, 1, POWER, STAKE);
        _fundPool(1, 1_000e18);

        vm.warp(t0 + 8 days); // past the 7-day lock, rewards accrued
        uint256 accrued = staking.getPendingRewards(provider, 1);
        assertGt(accrued, 0);

        staking.emergencyPause();

        uint256 balBefore = token.balanceOf(provider);
        vm.prank(provider);
        staking.unstakeGPU(1, POWER);

        // Full principal back — the pre-fix code reverted "Invalid pool".
        assertEq(token.balanceOf(provider), balBefore + STAKE);
        (uint256 gp, uint256 st, , uint256 active) = staking.getPoolStats(1);
        assertEq(gp, 0);
        assertEq(st, 0);
        assertEq(active, 0);

        // The exit settled accrued rewards into the bank; they remain
        // claimable while paused (an exited provider has no stake left,
        // so getPendingRewards now reports exactly the banked amount).
        assertEq(staking.poolBankedTotal(1), accrued);
        assertEq(staking.getPendingRewards(provider, 1), accrued);
    }

    /// Pause must not freeze banked/pending reward claims: claimRewards
    /// pays out normally while the pool is paused.
    function test_PauseStillAllowsRewardClaims() public {
        uint256 t0 = block.timestamp;
        _stake(provider, 1, POWER, STAKE);
        _stake(provider2, 1, POWER, STAKE);
        _fundPool(1, 500e18);

        vm.warp(t0 + 10_000); // accrue at 100% utilization; still locked
        uint256 pending = staking.getPendingRewards(provider, 1);
        assertGt(pending, 0);
        assertLt(pending, 500e18); // fully covered by the reward pool

        staking.emergencyPause();

        uint256 balBefore = token.balanceOf(provider);
        vm.prank(provider);
        staking.claimRewards(1);
        assertEq(token.balanceOf(provider), balBefore + pending);

        // provider2's share is untouched and equally claimable.
        uint256 pending2 = staking.getPendingRewards(provider2, 1);
        assertGt(pending2, 0);
        uint256 bal2Before = token.balanceOf(provider2);
        vm.prank(provider2);
        staking.claimRewards(1);
        assertEq(token.balanceOf(provider2), bal2Before + pending2);
    }

    /// Entry stays frozen: stakeGPU and the owner funding/config paths
    /// still require an ACTIVE pool — pause blocks new money in.
    function test_PauseBlocksEntryPoints() public {
        _stake(provider, 1, POWER, STAKE);
        staking.emergencyPause();

        vm.prank(provider);
        token.approve(address(staking), STAKE);
        vm.expectRevert("Invalid pool");
        vm.prank(provider);
        staking.stakeGPU(1, POWER, STAKE, 7 days, "{}");

        vm.expectRevert("Invalid pool");
        staking.updateRewardPool(1, 1e18);

        vm.expectRevert("Invalid pool");
        staking.updateUtilizationRate(1, 5000);
    }

    /// emergencyPause/emergencyUnpause emit pool-count + timestamp.
    function test_PauseEmitsEvents() public {
        uint256 t0 = block.timestamp;

        vm.expectEmit(false, false, false, true);
        emit EmergencyPauseActivated(1, t0);
        staking.emergencyPause();

        vm.expectEmit(false, false, false, true);
        emit EmergencyPauseDeactivated(1, t0);
        staking.emergencyUnpause();
    }

    /// After unpause, normal operation resumes end to end.
    function test_UnpauseRestoresNormalOperation() public {
        uint256 t0 = block.timestamp;
        _stake(provider, 1, POWER, STAKE);
        _fundPool(1, 100e18);

        staking.emergencyPause();
        staking.emergencyUnpause();

        // New stakes work again.
        _stake(provider2, 1, POWER, STAKE);
        (uint256 gp, uint256 st, , uint256 active) = staking.getPoolStats(1);
        assertEq(gp, 2 * POWER);
        assertEq(st, 2 * STAKE);
        assertEq(active, 2);

        // Claims still work.
        vm.warp(t0 + 10_000);
        uint256 pending = staking.getPendingRewards(provider, 1);
        assertGt(pending, 0);
        vm.prank(provider);
        staking.claimRewards(1);
        assertGt(token.balanceOf(provider), 1_000e18 - STAKE);
    }

    /// withdrawUnallocatedRewards recovers rewardPool funding above the
    /// aggregate banked obligation — and the bound is exact: one wei over
    /// reverts. Banked claims stay fully payable afterwards.
    function test_WithdrawUnallocatedRewardsBoundedByBanked() public {
        uint256 t0 = block.timestamp;
        _stake(provider, 1, POWER, STAKE);
        _fundPool(1, 5e18); // deliberately underfunded

        vm.warp(t0 + 10_000); // ~10e18 pending vs 5e18 reward pool

        // Settle + partial claim: 5e18 paid, ~5e18 stays banked.
        vm.prank(provider);
        staking.claimRewards(1);
        uint256 banked = staking.poolBankedTotal(1);
        assertGt(banked, 0);

        // Refill the pool; unallocated = rewardPool - bankedTotal.
        _fundPool(1, 20e18);
        (, , uint256 rewardPool, , , , , , ) = staking.stakingPools(1);
        assertEq(rewardPool, 20e18);
        uint256 unallocated = 20e18 - banked;
        assertGt(unallocated, 0);

        // One wei over the bound reverts.
        vm.expectRevert("Exceeds unallocated rewards");
        staking.withdrawUnallocatedRewards(1, unallocated + 1);

        // Exactly the unallocated excess is recoverable, with an event.
        uint256 ownerBefore = token.balanceOf(address(this));
        vm.expectEmit(true, false, false, true);
        emit UnallocatedRewardsWithdrawn(1, unallocated);
        staking.withdrawUnallocatedRewards(1, unallocated);
        assertEq(token.balanceOf(address(this)), ownerBefore + unallocated);

        // rewardPool now equals the banked obligation exactly.
        (, , rewardPool, , , , , , ) = staking.stakingPools(1);
        assertEq(rewardPool, banked);
        assertEq(staking.poolBankedTotal(1), banked);

        // The banked claim is still paid in full — the withdraw could
        // not touch settled obligations.
        uint256 balBefore = token.balanceOf(provider);
        vm.prank(provider);
        staking.claimRewards(1);
        assertEq(token.balanceOf(provider), balBefore + banked);
        assertEq(staking.poolBankedTotal(1), 0);
        (, , rewardPool, , , , , , ) = staking.stakingPools(1);
        assertEq(rewardPool, 0);
    }

    /// With no banked obligations the whole rewardPool is unallocated;
    /// pending-but-unbanked accruals are NOT reserved (documented
    /// shortfall semantics — same as claims already had).
    function test_WithdrawUnallocatedRewardsNoBanked() public {
        uint256 t0 = block.timestamp;
        _stake(provider, 1, POWER, STAKE);
        _fundPool(1, 100e18);
        vm.warp(t0 + 10_000); // accrues pending, but nothing is banked yet
        assertEq(staking.poolBankedTotal(1), 0);

        staking.withdrawUnallocatedRewards(1, 100e18);
        (, , uint256 rewardPool, , , , , , ) = staking.stakingPools(1);
        assertEq(rewardPool, 0);

        // A later claim settles pending but the pool holds nothing —
        // the documented first-come shortfall, not a new failure mode.
        vm.prank(provider);
        staking.claimRewards(1);
        assertEq(token.balanceOf(provider), 1_000e18 - STAKE);
    }

    /// Owner recovery works while the pool is paused — poolExists, not
    /// validPool, gates it.
    function test_WithdrawUnallocatedRewardsWorksWhilePaused() public {
        _fundPool(1, 50e18);
        staking.emergencyPause();

        (, , uint256 rewardPool, , , , , , ) = staking.stakingPools(1);
        assertEq(rewardPool, 50e18);

        uint256 ownerBefore = token.balanceOf(address(this));
        staking.withdrawUnallocatedRewards(1, 50e18);
        assertEq(token.balanceOf(address(this)), ownerBefore + 50e18);
        (, , rewardPool, , , , , , ) = staking.stakingPools(1);
        assertEq(rewardPool, 0);
    }

    /// poolExists still rejects ids outside 1..poolCounter — for exits
    /// and for the owner withdraw alike.
    function test_NonexistentPoolStillRejected() public {
        // poolCounter == 1: ids 0 and 2 do not exist.
        vm.prank(provider);
        vm.expectRevert("Invalid pool");
        staking.unstakeGPU(0, POWER);

        vm.prank(provider);
        vm.expectRevert("Invalid pool");
        staking.claimRewards(2);

        vm.expectRevert("Invalid pool");
        staking.withdrawUnallocatedRewards(0, 1);

        vm.expectRevert("Invalid pool");
        staking.withdrawUnallocatedRewards(2, 1);
    }
}
