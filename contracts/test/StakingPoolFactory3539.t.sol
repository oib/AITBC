// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/StakingPoolFactory.sol";
import "../contracts/RewardDistributor.sol";
import "../contracts/ContractRegistry.sol";
import "../contracts/AIToken.sol";

/// #3539 pins: _updatePoolPerformance must not iterate the pool's lifetime
/// poolStakers array on the stake/unstake path. Retention is now computed
/// in O(1) from pool.totalStakers (live positions) over
/// poolStakers[poolId].length (positions ever opened).

contract MockPerformanceAggregator3539 {
    function getReputationScore(address) external pure returns (uint256) {
        return 100;
    }

    function calculateAPYMultiplier(uint256) external pure returns (uint256) {
        return 10000;
    }
}

contract StakingPoolFactory3539Test is Test {
    ContractRegistry registry;
    StakingPoolFactory factory;
    RewardDistributor distributor;
    AIToken token;
    MockPerformanceAggregator3539 agg;
    address staker = address(0x5);
    uint256 constant STAKE = 1000e18;
    uint256 constant POOL = 1;

    function setUp() public {
        registry = new ContractRegistry();
        token = new AIToken(10_000_000e18);
        factory = new StakingPoolFactory(address(token));
        distributor = new RewardDistributor();
        agg = new MockPerformanceAggregator3539();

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
    }

    function _stake(uint256 amount) internal {
        vm.prank(staker);
        factory.stakeInPool(POOL, amount);
    }

    function _unstake(uint256 amount) internal {
        vm.prank(staker);
        factory.unstakeFromPool(POOL, amount);
    }

    function _retention() internal view returns (uint256) {
        (, , uint256 retentionRate, , , ) = factory.poolPerformance(POOL);
        return retentionRate;
    }

    function test_RetentionRateCountsLifetimePositions() public {
        _stake(STAKE);
        _stake(STAKE); // second position: lifetime 2, live 2
        assertEq(_retention(), 10000);
        vm.warp(block.timestamp + 31 days);
        _unstake(STAKE); // drains first position: lifetime 2, live 1
        // Old code iterated poolStakers and divided live-by-live -> 10000.
        assertEq(_retention(), 5000);
    }

    function test_RetentionRateZeroWhenEveryPositionClosed() public {
        _stake(STAKE);
        vm.warp(block.timestamp + 31 days);
        _unstake(STAKE);
        // Old code skipped the update entirely at totalStakers == 0 and
        // kept the stale 10000; live/lifetime is now honestly 0.
        assertEq(_retention(), 0);
    }

    function test_FreshPoolAndSinglePositionStayFull() public {
        assertEq(_retention(), 10000); // never staked: init value kept
        _stake(STAKE);
        assertEq(_retention(), 10000); // 1 live / 1 lifetime
    }

    function test_StakeGasDoesNotGrowWithPoolHistory() public {
        uint256 t = block.timestamp;
        // Grow the lifetime position history first so both measurements
        // price stakeInPool against a large poolStakers array. Unstake is
        // deliberately not measured: its position-finder loop over
        // stakerPositions is a separate unbounded scan this row does not
        // touch, and it would mask the _updatePoolPerformance delta.
        for (uint256 i = 0; i < 64; i++) {
            _stake(STAKE);
            t += 31 days;
            vm.warp(t);
            _unstake(STAKE);
        }

        uint256 gasBefore = gasleft();
        _stake(STAKE);
        uint256 historyGas = gasBefore - gasleft();

        // Baseline on a fresh pool in the same test: deploy a second
        // factory+pool so the comparison shares compiler, libs and warm
        // slots but has an empty position history.
        ContractRegistry registry2 = new ContractRegistry();
        AIToken token2 = new AIToken(10_000_000e18);
        StakingPoolFactory factory2 = new StakingPoolFactory(address(token2));
        RewardDistributor distributor2 = new RewardDistributor();
        registry2.registerContract(keccak256("StakingPoolFactory"), address(factory2));
        registry2.registerContract(keccak256("PerformanceAggregator"), address(agg));
        registry2.registerContract(keccak256("RewardDistributor"), address(distributor2));
        factory2.initialize(address(registry2));
        distributor2.initialize(address(registry2));
        factory2.createPool("p2", 1000, 30 days);
        token2.transfer(address(factory2), 1_000_000e18);
        token2.transfer(staker, STAKE);
        vm.prank(staker);
        token2.approve(address(factory2), type(uint256).max);

        gasBefore = gasleft();
        vm.prank(staker);
        factory2.stakeInPool(1, STAKE);
        uint256 baselineGas = gasBefore - gasleft();

        emit log_named_uint("baseline stake gas", baselineGas);
        emit log_named_uint("history stake gas", historyGas);
        // Fixed path: stake cost is history-independent. The old loop paid
        // O(lifetime) memory copy + SLOADs — ~150k+ at 64 positions.
        assertLt(historyGas, baselineGas + 60_000);
    }
}
