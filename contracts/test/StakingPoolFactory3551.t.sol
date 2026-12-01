// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/StakingPoolFactory.sol";
import "../contracts/RewardDistributor.sol";
import "../contracts/ContractRegistry.sol";
import "../contracts/AIToken.sol";

/// #3551 pins: StakingPoolFactory.emergencyWithdraw must not let the owner
/// pull stakers' principal — only the surplus above totalPrincipalStaked.

contract MockPerformanceAggregator3551 {
    function getReputationScore(address) external pure returns (uint256) {
        return 100;
    }

    function calculateAPYMultiplier(uint256) external pure returns (uint256) {
        return 10000;
    }
}

contract StakingPoolFactory3551Test is Test {
    ContractRegistry registry;
    StakingPoolFactory factory;
    RewardDistributor distributor;
    AIToken token;
    address staker = address(0x5);
    uint256 constant STAKE = 1000e18;
    uint256 constant FLOAT = 100e18;

    function setUp() public {
        registry = new ContractRegistry();
        token = new AIToken(10_000_000e18);
        factory = new StakingPoolFactory(address(token));
        distributor = new RewardDistributor();
        MockPerformanceAggregator3551 agg = new MockPerformanceAggregator3551();

        registry.registerContract(keccak256("StakingPoolFactory"), address(factory));
        registry.registerContract(keccak256("PerformanceAggregator"), address(agg));
        registry.registerContract(keccak256("RewardDistributor"), address(distributor));
        factory.initialize(address(registry));
        distributor.initialize(address(registry));

        factory.createPool("p", 1000, 30 days);
        // Reward float + staker wallet (the stake itself adds principal).
        token.transfer(address(factory), FLOAT);
        token.transfer(staker, STAKE);
        vm.prank(staker);
        token.approve(address(factory), STAKE);
        vm.prank(staker);
        factory.stakeInPool(1, STAKE);
    }

    function test_EmergencyWithdrawCannotTouchPrincipal() public {
        // Balance = FLOAT + STAKE; reserved = STAKE → unreserved = FLOAT.
        vm.expectRevert(
            abi.encodeWithSelector(
                StakingPoolFactory.InsufficientBalance.selector,
                FLOAT + 1,
                FLOAT
            )
        );
        factory.emergencyWithdraw(address(token), FLOAT + 1);
    }

    function test_EmergencyWithdrawAllowsSurplus() public {
        factory.emergencyWithdraw(address(token), FLOAT);
        assertEq(token.balanceOf(address(factory)), STAKE);
        assertEq(factory.totalPrincipalStaked(), STAKE);
    }

    function test_EmergencyWithdrawFreesPrincipalAfterUnstake() public {
        vm.warp(block.timestamp + 31 days);
        vm.prank(staker);
        factory.unstakeFromPool(1, STAKE);
        assertEq(factory.totalPrincipalStaked(), 0);
        // Everything left is surplus now.
        uint256 bal = token.balanceOf(address(factory));
        factory.emergencyWithdraw(address(token), bal);
        assertEq(token.balanceOf(address(factory)), 0);
    }

    function test_PrincipalCounterTracksPartialUnstake() public {
        vm.warp(block.timestamp + 31 days);
        vm.prank(staker);
        factory.unstakeFromPool(1, STAKE / 2);
        assertEq(factory.totalPrincipalStaked(), STAKE / 2);
        // Unreserved shrank by the released half.
        uint256 bal = token.balanceOf(address(factory));
        uint256 unreserved = bal - factory.totalPrincipalStaked();
        vm.expectRevert(
            abi.encodeWithSelector(
                StakingPoolFactory.InsufficientBalance.selector,
                unreserved + 1,
                unreserved
            )
        );
        factory.emergencyWithdraw(address(token), unreserved + 1);
    }
}
