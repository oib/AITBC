// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/GPUStaking.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract RetroToken is ERC20 {
    constructor() ERC20("Mock AITBC", "MAIT") {
        _mint(msg.sender, 10_000_000 * 10 ** 18);
    }
}

/// #3589 pins: _calculatePendingRewards used to apply the CURRENT pool
/// share and utilization to each provider's whole unclaimed interval —
/// when one provider exited, the survivor's pending doubled; a utilization
/// change to 0 wiped everyone's accrual. Rewards now accrue through a
/// per-pool reward-per-stake accumulator advanced on every mutation.
contract GPUStakingRetroactiveShare3589Test is Test {
    RetroToken token;
    GPUStaking staking;

    address alice = address(0xA);
    address bob = address(0xB);

    function setUp() public {
        token = new RetroToken();
        staking = new GPUStaking(address(token));
        token.transfer(alice, 1_000e18);
        token.transfer(bob, 1_000e18);
        staking.updateUtilizationRate(1, 10000);
    }

    function _stake(address who, uint256 power, uint256 amount) internal {
        vm.startPrank(who);
        token.approve(address(staking), amount);
        staking.stakeGPU(1, power, amount, 7 days, "{}");
        vm.stopPrank();
    }

    // Pin 1 (the audit repro): bob exits mid-interval. Alice's pending must
    // reflect the 50% share for the pre-exit interval and 100% only after —
    // the old code re-applied the post-exit 100% share to the WHOLE
    // unclaimed interval and paid ~2x.
    function test_SurvivorPendingNotRetroactivelyDiluted() public {
        _stake(alice, 100, 100e18);
        _stake(bob, 100, 100e18); // totalStaked = 200e18, share 50/50

        vm.warp(block.timestamp + 7 days + 1000); // past the 7-day lock
        vm.prank(bob);
        staking.unstakeGPU(1, 100); // bob exits: totalStaked -> 100e18

        vm.warp(block.timestamp + 10_000);
        uint256 pending = staking.getPendingRewards(alice, 1);
        // rate 1e15 * 605800s at 50% + 1e15 * 10000s at 100%
        // = 3.029e20 + 1e19 = 3.129e20 — old code paid ~6.15e20.
        assertEq(pending, 312_900e15);
    }

    // Pin 2: a utilization drop must not wipe already-accrued rewards —
    // the accumulator banks the pre-change interval at the old rate.
    function test_UtilizationChangeIsNotRetroactive() public {
        _stake(alice, 100, 100e18);
        _stake(bob, 100, 100e18);

        vm.warp(block.timestamp + 10_000); // accrue at 100% util
        uint256 accrued = staking.getPendingRewards(alice, 1);
        assertGt(accrued, 0);

        staking.updateUtilizationRate(1, 0);
        vm.warp(block.timestamp + 10_000); // zero-util interval accrues 0

        // Old code recomputed the whole unclaimed interval at util 0 -> 0.
        assertEq(staking.getPendingRewards(alice, 1), accrued);
    }

    // Pin 3: total paid out across providers never exceeds what the pool
    // emission actually produced — the exit scenario end-to-end.
    function test_ExitScenarioTotalPayoutBounded() public {
        _stake(alice, 100, 100e18);
        _stake(bob, 100, 100e18);
        token.approve(address(staking), 1_000e18);
        staking.updateRewardPool(1, 1_000e18);

        vm.warp(block.timestamp + 7 days + 1000);
        vm.prank(bob);
        staking.unstakeGPU(1, 100);
        vm.warp(block.timestamp + 10_000);

        vm.prank(alice);
        staking.claimRewards(1);
        vm.prank(bob);
        staking.claimRewards(1);

        // Reward payouts only: alice kept 900e18 of her 1000e18 endowment
        // (100e18 staked), bob got his 100e18 stake back on exit.
        uint256 rewardsPaid = (token.balanceOf(alice) - 900e18)
            + (token.balanceOf(bob) - 1_000e18);
        // Emission over the whole window at 100% util:
        // 1e15 * (604800+1000+10000) = 6.158e20. The old code let alice
        // collect ~6.15e20 on top of bob's ~3e20 — >9e20 total.
        assertLt(rewardsPaid, 6.2e20);
        assertGt(rewardsPaid, 6e20); // sanity: the accrual is real
    }
}
