// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/GPUStaking.sol";
import "./GPUStaking.t.sol";

/// #3612 behavioral pins: getPoolStats().activeProviders used to always
/// report 0 (now a real per-pool count) and RewardsClaimed lacked the
/// poolId. Both compile against the unfixed ABI and fail there.
contract GPUStaking3612BehaviorTest is Test {
    StakingMockToken token;
    GPUStaking staking;

    address provider = address(0xA);
    address provider2 = address(0xB);

    uint256 constant STAKE = 100e18;
    uint256 constant POWER = 100;

    event RewardsClaimed(address indexed provider, uint256 indexed poolId, uint256 rewardAmount);

    function setUp() public {
        token = new StakingMockToken();
        staking = new GPUStaking(address(token));

        token.transfer(provider, 1_000e18);
        token.transfer(provider2, 1_000e18);
        staking.updateUtilizationRate(1, 10000);
    }

    function _stake(address who, uint256 poolId, uint256 power, uint256 amount) internal {
        vm.startPrank(who);
        token.approve(address(staking), amount);
        staking.stakeGPU(poolId, power, amount, 7 days, "{}");
        vm.stopPrank();
    }

    /// activeProviders counts providers with a nonzero contribution to the
    /// pool — 2 after two stakes, 1 after one full exit, 0 when empty.
    /// Unfixed always reports 0.
    function test_ActiveProviderCountTracksPositions() public {
        _stake(provider, 1, POWER, STAKE);
        _stake(provider2, 1, POWER, STAKE);

        (, , , uint256 active) = staking.getPoolStats(1);
        assertEq(active, 2);

        // A second stake by the same provider must not double-count.
        _stake(provider, 1, POWER, STAKE);
        (, , , active) = staking.getPoolStats(1);
        assertEq(active, 2);

        vm.warp(block.timestamp + 8 days); // past the 7-day lock
        vm.prank(provider);
        staking.unstakeGPU(1, 2 * POWER); // exits pool 1 entirely
        (, , , active) = staking.getPoolStats(1);
        assertEq(active, 1);

        vm.prank(provider2);
        staking.unstakeGPU(1, POWER);
        (, , , active) = staking.getPoolStats(1);
        assertEq(active, 0);
    }

    /// RewardsClaimed names the pool the payout came from. The unfixed
    /// two-argument event has a different topic0, so this expectation
    /// cannot be satisfied by it.
    function test_RewardsClaimedIncludesPoolId() public {
        _stake(provider, 1, POWER, STAKE);
        token.approve(address(staking), 50e18);
        staking.updateRewardPool(1, 50e18);

        vm.warp(block.timestamp + 10_000);
        uint256 pending = staking.getPendingRewards(provider, 1);
        assertGt(pending, 0);

        vm.expectEmit(true, true, false, true);
        emit RewardsClaimed(provider, 1, pending);
        vm.prank(provider);
        staking.claimRewards(1);
    }

}
