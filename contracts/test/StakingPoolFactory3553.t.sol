// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/StakingPoolFactory.sol";
import "../contracts/RewardDistributor.sol";
import "../contracts/ContractRegistry.sol";
import "../contracts/AIToken.sol";

/// #3553 pin: _calculateRewards must not key a performance bonus on the
/// staker's own agent reputation — positions carry no agent binding, so
/// the bonus is dropped and every staker earns base APY only.

contract MockPerformanceAggregator3553 {
    // Would have doubled rewards before the fix.
    function getReputationScore(address) external pure returns (uint256) {
        return 10000;
    }

    function calculateAPYMultiplier(uint256) external pure returns (uint256) {
        return 20000;
    }
}

contract StakingPoolFactory3553Test is Test {
    ContractRegistry registry;
    StakingPoolFactory factory;
    RewardDistributor distributor;
    AIToken token;
    address staker = address(0x5);
    uint256 constant STAKE = 1000e18;

    function setUp() public {
        registry = new ContractRegistry();
        token = new AIToken(10_000_000e18);
        factory = new StakingPoolFactory(address(token));
        distributor = new RewardDistributor();
        MockPerformanceAggregator3553 agg = new MockPerformanceAggregator3553();

        registry.registerContract(keccak256("StakingPoolFactory"), address(factory));
        registry.registerContract(keccak256("PerformanceAggregator"), address(agg));
        registry.registerContract(keccak256("RewardDistributor"), address(distributor));
        factory.initialize(address(registry));
        distributor.initialize(address(registry));

        factory.createPool("p", 1000, 30 days);
        token.transfer(address(factory), 100e18); // reward float
        token.transfer(staker, STAKE);
        vm.prank(staker);
        token.approve(address(factory), STAKE);
        vm.prank(staker);
        factory.stakeInPool(1, STAKE);
    }

    function test_NoReputationBonusOnRewards() public {
        vm.warp(block.timestamp + 30 days + 1);
        vm.prank(staker);
        factory.unstakeFromPool(1, STAKE);

        uint256[] memory positions = factory.getUserPositions(staker);
        assertEq(positions.length, 1);
        (,, uint256 amount, uint256 lockStart, , uint256 apy, uint256 accumulated, , ) =
            factory.getPositionDetails(positions[0]);
        assertEq(amount, 0);
        assertEq(apy, 1000);

        // Base rewards only: amount * apy * elapsed / (10000 * 365 days).
        // The 2x-reputation mock must have no effect (#3553).
        uint256 elapsed = block.timestamp - lockStart;
        uint256 expected = (STAKE * apy * elapsed) / (10000 * 365 days);
        assertEq(accumulated, expected);
    }
}
