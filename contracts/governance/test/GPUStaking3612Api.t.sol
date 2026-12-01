// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/GPUStaking.sol";
import "./GPUStaking.t.sol";

/// #3612 API-shape pins: the phantom accounting surface is gone —
/// getProviderInfo returns only live fields, stakingPools() exposes the
/// real activeProviderCount, and gpuResources() no longer carries
/// rewardRate/reputation. These compile against the fixed ABI and fail
/// to compile against the pre-#3612 one.
contract GPUStaking3612ApiTest is Test {
    StakingMockToken token;
    GPUStaking staking;

    address provider = address(0xA);
    address provider2 = address(0xB);

    uint256 constant STAKE = 100e18;
    uint256 constant POWER = 100;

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

    /// getProviderInfo reports only live fields — the phantom
    /// reputation/rewardRate legs are gone (4-tuple unfixed → compile
    /// error against this destructuring).
    function test_GetProviderInfoReturnsLiveFields() public {
        _stake(provider, 1, POWER, STAKE);
        (uint256 gpuPower, uint256 stakeAmount) = staking.getProviderInfo(provider);
        assertEq(gpuPower, POWER);
        assertEq(stakeAmount, STAKE);
    }

    /// The pool getter exposes the real activeProviderCount as its ninth
    /// component (8 unfixed → compile error against this destructuring).
    function test_PoolGetterExposesActiveProviderCount() public {
        _stake(provider, 1, POWER, STAKE);
        _stake(provider2, 1, POWER, STAKE);

        (
            uint256 totalGPUPower,
            uint256 totalStaked,
            uint256 rewardPool,
            uint256 rewardRate,
            uint256 utilizationRate,
            bool isActive,
            uint256 rewardPerToken,
            uint256 lastRewardUpdate,
            uint256 activeProviderCount
        ) = staking.stakingPools(1);

        assertEq(totalGPUPower, 2 * POWER);
        assertEq(totalStaked, 2 * STAKE);
        assertEq(utilizationRate, 10000);
        assertTrue(isActive);
        assertEq(activeProviderCount, 2);
        assertGt(rewardRate, 0);
        assertGe(rewardPerToken, 0);
        assertGe(lastRewardUpdate, 0);
        assertEq(rewardPool, 0);
    }

    /// The gpuResources getter no longer carries rewardRate/reputation —
    /// 8 components fixed vs 10 unfixed (compile-fail against old ABI).
    function test_GpuResourceGetterHasNoDeadFields() public {
        _stake(provider, 1, POWER, STAKE);
        (
            address resProvider,
            uint256 gpuPower,
            uint256 lockPeriod,
            uint256 stakeAmount,
            uint256 startTime,
            uint256 lastRewardTime,
            bool isActive,
            string memory gpuSpecs
        ) = staking.gpuResources(provider);
        assertEq(resProvider, provider);
        assertEq(gpuPower, POWER);
        assertEq(stakeAmount, STAKE);
        assertEq(lockPeriod, 7 days);
        assertTrue(isActive);
        assertEq(gpuSpecs, "{}");
        assertGt(startTime, 0);
        assertEq(lastRewardTime, startTime);
    }
}
