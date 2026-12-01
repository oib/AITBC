// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/RewardDistributor.sol";
import "../contracts/StakingPoolFactory.sol";
import "../contracts/ContractRegistry.sol";
import "../contracts/AIToken.sol";

/// #3559 pins: integration setters, performance rewards always become
/// real claims, and the factory retires each per-unstake reward pool so
/// activePoolIds cannot grow without bound.

contract MockPerformanceAggregator3559 {
    function getReputationScore(address) external pure returns (uint256) {
        return 100;
    }

    function calculateAPYMultiplier(uint256) external pure returns (uint256) {
        return 10000;
    }
}

contract RewardDistributorFactory3559Test is Test {
    ContractRegistry registry;
    RewardDistributor distributor;
    StakingPoolFactory factory;
    AIToken token;
    address staker = address(0x5);
    address agent = address(0xA6E);
    uint256 constant STAKE = 1000e18;

    function setUp() public {
        registry = new ContractRegistry();
        token = new AIToken(10_000_000e18);
        factory = new StakingPoolFactory(address(token));
        distributor = new RewardDistributor();
        MockPerformanceAggregator3559 agg = new MockPerformanceAggregator3559();

        // Register everything before either initialize so both sides
        // resolve their integrations.
        registry.registerContract(keccak256("StakingPoolFactory"), address(factory));
        registry.registerContract(keccak256("PerformanceAggregator"), address(agg));
        registry.registerContract(keccak256("RewardDistributor"), address(distributor));
        factory.initialize(address(registry));
        distributor.initialize(address(registry));
        token.approve(address(distributor), type(uint256).max);

        factory.createPool("p", 1000, 30 days);
        // Composition with #3537: reward payouts draw only on the explicit
        // rewardReserve — fund it instead of parking a loose float.
        token.approve(address(factory), 100e18);
        factory.depositRewards(100e18);
        token.transfer(staker, STAKE);
        vm.prank(staker);
        token.approve(address(factory), STAKE);
    }

    function test_IntegrationSettersUpdateAndGuard() public {
        address newAgg = address(0xA6);
        vm.expectRevert("Invalid address");
        distributor.setPerformanceAggregator(address(0));
        distributor.setPerformanceAggregator(newAgg);
        assertEq(distributor.performanceAggregator(), newAgg);

        address newFactory = address(0xF4C);
        distributor.setStakingPoolFactory(newFactory);
        assertEq(distributor.stakingPoolFactory(), newFactory);

        vm.prank(staker);
        vm.expectRevert();
        distributor.setStakingPoolFactory(address(0x1));
    }

    function test_PerformanceRewardBecomesRealClaim() public {
        uint256 poolId = distributor.createRewardPool(address(token), 100e18);
        distributor.createPerformanceReward(agent, 10e18, poolId);
        uint256 rewardId = distributor.performanceRewardCounter();
        distributor.distributePerformanceReward(rewardId);
        // The reward must have produced a claim the agent can actually
        // be paid — the deleted legacy branch only bumped a counter.
        uint256[] memory claims = distributor.getUserClaims(agent);
        assertEq(claims.length, 1);
    }

    function test_UnstakePoolIsRetiredAfterDistribution() public {
        vm.prank(staker);
        factory.stakeInPool(1, STAKE);
        vm.warp(block.timestamp + 30 days + 1);
        vm.prank(staker);
        factory.unstakeFromPool(1, STAKE);

        // The per-unstake pool was created, fully distributed, and
        // deactivated — activePoolIds stays empty.
        assertEq(distributor.getActivePoolIds().length, 0);
        (,,,,, bool active,,,) = distributor.rewardPools(1);
        assertFalse(active);
    }

    function test_UnstakeClaimStillPayableAfterRetire() public {
        vm.prank(staker);
        factory.stakeInPool(1, STAKE);
        vm.warp(block.timestamp + 30 days + 1);
        vm.prank(staker);
        factory.unstakeFromPool(1, STAKE);

        uint256[] memory claims = distributor.getUserClaims(staker);
        assertEq(claims.length, 1);
        vm.prank(staker);
        distributor.claimReward(claims[0]);
    }
}
