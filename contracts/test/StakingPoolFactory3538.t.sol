// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/StakingPoolFactory.sol";
import "../contracts/RewardDistributor.sol";
import "../contracts/ContractRegistry.sol";
import "../contracts/AIToken.sol";

/// #3538 pins: unstakeFromPool must require only that the pool exists.
/// deactivatePool (permanent, no reactivate) and pause() must block new
/// stakes but never freeze user exits — principal was otherwise locked
/// behind owner emergencyWithdraw + manual refunds.

contract MockPerformanceAggregator3538 {
    function getReputationScore(address) external pure returns (uint256) {
        return 100;
    }

    function calculateAPYMultiplier(uint256) external pure returns (uint256) {
        return 10000;
    }
}

contract StakingPoolFactory3538Test is Test {
    ContractRegistry registry;
    StakingPoolFactory factory;
    RewardDistributor distributor;
    AIToken token;
    MockPerformanceAggregator3538 agg;
    address staker = address(0x5);
    uint256 constant STAKE = 1000e18;
    uint256 constant POOL = 1;

    function setUp() public {
        registry = new ContractRegistry();
        token = new AIToken(10_000_000e18);
        factory = new StakingPoolFactory(address(token));
        distributor = new RewardDistributor();
        agg = new MockPerformanceAggregator3538();

        registry.registerContract(keccak256("StakingPoolFactory"), address(factory));
        registry.registerContract(keccak256("PerformanceAggregator"), address(agg));
        registry.registerContract(keccak256("RewardDistributor"), address(distributor));
        factory.initialize(address(registry));
        distributor.initialize(address(registry));

        assertEq(factory.createPool("p", 1000, 30 days), POOL);
        token.transfer(address(factory), 1_000_000e18); // reward float
        token.transfer(staker, 1_000_000e18);
        vm.prank(staker);
        token.approve(address(factory), type(uint256).max);
        vm.prank(staker);
        factory.stakeInPool(POOL, STAKE);
        vm.warp(block.timestamp + 31 days); // lock over, rewards accrued
    }

    function _unstake(uint256 amount) internal {
        vm.prank(staker);
        factory.unstakeFromPool(POOL, amount);
    }

    function test_UnstakeWorksAfterPoolDeactivation() public {
        factory.deactivatePool(POOL); // test contract is owner -> onlyAuthorized
        uint256 before = token.balanceOf(staker);
        _unstake(STAKE);
        assertEq(token.balanceOf(staker), before + STAKE, "principal must exit");
    }

    function test_UnstakeWorksWhileContractPaused() public {
        factory.pause();
        uint256 before = token.balanceOf(staker);
        _unstake(STAKE);
        assertEq(token.balanceOf(staker), before + STAKE);
    }

    function test_StakeStillBlockedAfterPoolDeactivation() public {
        factory.deactivatePool(POOL);
        vm.prank(staker);
        vm.expectRevert(abi.encodeWithSelector(StakingPoolFactory.PoolNotActive.selector, POOL));
        factory.stakeInPool(POOL, STAKE);
    }

    function test_StakeStillBlockedWhilePaused() public {
        factory.pause();
        vm.prank(staker);
        vm.expectRevert();
        factory.stakeInPool(POOL, STAKE);
    }

    function test_UnstakeUnknownPoolStillReverts() public {
        vm.prank(staker);
        vm.expectRevert(abi.encodeWithSelector(StakingPoolFactory.PoolNotFound.selector, 999));
        factory.unstakeFromPool(999, STAKE);
    }
}
