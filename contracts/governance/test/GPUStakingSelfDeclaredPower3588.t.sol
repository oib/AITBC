// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/GPUStaking.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract Power3588Token is ERC20 {
    constructor() ERC20("Mock AITBC", "MAIT") {
        _mint(msg.sender, 10_000_000 * 10 ** 18);
    }
}

/// #3588 pins: stakeGPU took gpuPower as an unverified caller input that
/// alone set the reward share — a minimum-stake provider declaring
/// gpuPower 1e30 took ~100% of a pool's emission. Reward weight now comes
/// from staked tokens, and declared power is capped per unit of stake.
contract GPUStakingSelfDeclaredPower3588Test is Test {
    Power3588Token token;
    GPUStaking staking;

    address attacker = address(0xA);
    address honest = address(0xB);
    address honest2 = address(0xC);

    function setUp() public {
        token = new Power3588Token();
        staking = new GPUStaking(address(token));
        token.transfer(attacker, 1_000e18);
        token.transfer(honest, 1_000e18);
        token.transfer(honest2, 1_000e18);
        staking.updateUtilizationRate(1, 10000);
    }

    function _stake(address who, uint256 power, uint256 amount) internal {
        vm.startPrank(who);
        token.approve(address(staking), amount);
        staking.stakeGPU(1, power, amount, 7 days, "{}");
        vm.stopPrank();
    }

    // Pin 1 (the audit repro): minimum stake + absurd declared power must
    // revert — pre-fix this staked successfully and took ~100% share.
    function test_MinStakeCannotDeclareAbsurdPower() public {
        vm.startPrank(attacker);
        token.approve(address(staking), 100e18);
        vm.expectRevert("GPU power exceeds stake cap");
        staking.stakeGPU(1, 1e30, 100e18, 7 days, "{}");
        vm.stopPrank();
    }

    // Pin 2: the cap is exactly stake-proportional — 100e18 stake allows
    // 100 power (the rate existing tests use), 101 reverts.
    function test_PowerCapIsStakeProportional() public {
        _stake(attacker, 100, 100e18); // at cap: ok
        vm.startPrank(honest);
        token.approve(address(staking), 100e18);
        vm.expectRevert("GPU power exceeds stake cap");
        staking.stakeGPU(1, 101, 100e18, 7 days, "{}");
        vm.stopPrank();
        // Double the stake, double the cap.
        _stake(honest, 200, 200e18);
    }

    // Pin 3: reward weight comes from staked tokens, not declared power.
    // honest2 stakes 3x the tokens for the same declared power — under the
    // old power-weighted share both accrued equally; now honest2 earns ~3x.
    function test_RewardShareFollowsStakeNotDeclaredPower() public {
        _stake(attacker, 100, 100e18);
        _stake(honest2, 100, 300e18);
        token.approve(address(staking), 1_000e18);
        staking.updateRewardPool(1, 1_000e18);

        vm.warp(block.timestamp + 10_000);
        uint256 small = staking.getPendingRewards(attacker, 1);
        uint256 big = staking.getPendingRewards(honest2, 1);
        assertGt(small, 0);
        // 300/400 vs 100/400 stake share -> exactly 3x (same power, same time).
        assertEq(big, small * 3);
    }

    // Pin 4: the cap is owner-adjustable and emits an event.
    function test_OwnerCanAdjustPowerPerToken() public {
        staking.setGpuPowerPerToken(10);
        assertEq(staking.gpuPowerPerToken(), 10);
        _stake(attacker, 1_000, 100e18); // 100e18 * 10 = 1000 power allowed
    }
}
