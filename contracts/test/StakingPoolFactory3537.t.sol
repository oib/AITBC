// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/StakingPoolFactory.sol";
import "../contracts/RewardDistributor.sol";
import "../contracts/ContractRegistry.sol";
import "../contracts/AIToken.sol";

/// #3537 pins: unstake rewards are paid only out of the explicit
/// rewardReserve funded by depositRewards — never out of other stakers'
/// principal. With an empty reserve the rewards leg must file no claim;
/// with a reserve the claim is capped at what the reserve actually holds.

contract MockPerformanceAggregator {
    uint256 public multiplier = 10000;

    function getReputationScore(address) external pure returns (uint256) {
        return 100;
    }

    function calculateAPYMultiplier(uint256) external view returns (uint256) {
        return multiplier;
    }
}

contract StakingPoolFactory3537Test is Test {
    // Mirror declaration so expectEmit can encode the expected topics —
    // identical signature produces an identical event hash.
    event RewardReserveDeposited(address indexed funder, uint256 amount);

    ContractRegistry registry;
    StakingPoolFactory factory;
    RewardDistributor distributor;
    AIToken token;
    MockPerformanceAggregator agg;
    address staker = address(0x5);
    address other = address(0x6);
    address funder = address(0x7);
    uint256 constant STAKE = 1000e18;

    function setUp() public {
        registry = new ContractRegistry();
        token = new AIToken(10_000_000e18);
        factory = new StakingPoolFactory(address(token));
        distributor = new RewardDistributor();
        agg = new MockPerformanceAggregator();

        registry.registerContract(keccak256("StakingPoolFactory"), address(factory));
        registry.registerContract(keccak256("PerformanceAggregator"), address(agg));
        registry.registerContract(keccak256("RewardDistributor"), address(distributor));
        factory.initialize(address(registry));
        distributor.initialize(address(registry));

        factory.createPool("p", 1000, 30 days);
        // Deliberately NO reward float: pre-#3537 tests seeded one via a
        // raw transfer, which hid that every reward claim was paid out of
        // other stakers' principal. `other` stakes too so the factory holds
        // principal beyond the position under test — exactly the balance
        // the old code silently spent rewards from.
        token.transfer(staker, STAKE);
        token.transfer(other, STAKE);
        vm.prank(staker);
        token.approve(address(factory), type(uint256).max);
        vm.prank(staker);
        factory.stakeInPool(1, STAKE);
        vm.prank(other);
        token.approve(address(factory), type(uint256).max);
        vm.prank(other);
        factory.stakeInPool(1, STAKE);
        vm.warp(block.timestamp + 31 days); // lock over, rewards accrued
    }

    function _poolTotalStaked() internal view returns (uint256) {
        (, , , uint256 totalStaked, , , , ) = factory.getPoolDetails(1);
        return totalStaked;
    }

    function _fundReserve(uint256 amount) internal {
        token.transfer(funder, amount);
        vm.startPrank(funder);
        token.approve(address(factory), amount);
        factory.depositRewards(amount);
        vm.stopPrank();
    }

    function test_NoReservePaysNoRewardsAndKeepsPrincipalWhole() public {
        uint256 factoryBalBefore = token.balanceOf(address(factory));
        uint256 stakerBalBefore = token.balanceOf(staker);

        vm.prank(staker);
        factory.unstakeFromPool(1, STAKE);

        // Principal only — exactly STAKE back, no reward tokens.
        assertEq(token.balanceOf(staker) - stakerBalBefore, STAKE, "staker must receive principal only");
        // Empty reserve => the rewards leg must not file any claim.
        assertEq(distributor.getUserClaims(staker).length, 0, "no reserve => no reward claim");
        // The factory lost exactly the returned principal: its balance
        // still equals the remaining staked principal (other's position).
        assertEq(token.balanceOf(address(factory)), factoryBalBefore - STAKE);
        assertEq(token.balanceOf(address(factory)) - _poolTotalStaked(), 0, "balance must equal staked principal");
    }

    function test_ReserveFundsRewardClaim() public {
        _fundReserve(100e18);

        vm.prank(staker);
        factory.unstakeFromPool(1, STAKE);

        uint256[] memory claims = distributor.getUserClaims(staker);
        assertEq(claims.length, 1, "reserve must back a real claim");
        (, , address recipient, uint256 amount, , bool claimed, ) = distributor.rewardClaims(claims[0]);
        assertEq(recipient, staker);
        assertGt(amount, 0);
        assertFalse(claimed);
        // Structural invariant: excess factory balance over staked
        // principal is exactly the remaining reserve.
        assertEq(
            token.balanceOf(address(factory)) - _poolTotalStaked(),
            factory.rewardReserve(),
            "balance - totalStaked must equal rewardReserve"
        );
    }

    function test_ReserveCapsPayout() public {
        // Exactly MIN_REWARD_AMOUNT (1e18) — below the ~8.5 AIT accrued, so
        // the leg must pay the reserve, not the computed rewards.
        _fundReserve(1e18);

        vm.prank(staker);
        factory.unstakeFromPool(1, STAKE);

        uint256[] memory claims = distributor.getUserClaims(staker);
        assertEq(claims.length, 1);
        (, , , uint256 amount, , , ) = distributor.rewardClaims(claims[0]);
        assertEq(amount, 1e18, "claim must be capped at the reserve, not full accrual");
        assertEq(factory.rewardReserve(), 0, "reserve fully consumed");
    }

    function test_DepositRewardsMovesTokensAndCounts() public {
        uint256 factoryBalBefore = token.balanceOf(address(factory));
        uint256 amount = 50e18;
        token.transfer(funder, amount);

        vm.startPrank(funder);
        token.approve(address(factory), amount);
        vm.expectEmit(true, false, false, true);
        emit RewardReserveDeposited(funder, amount);
        factory.depositRewards(amount);
        vm.stopPrank();

        assertEq(factory.rewardReserve(), amount);
        assertEq(token.balanceOf(address(factory)) - factoryBalBefore, amount, "factory must hold the deposit");
        assertEq(token.balanceOf(funder), 0, "funder must be drained");
    }
}
