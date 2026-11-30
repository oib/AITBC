// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/StakingPoolFactory.sol";
import "../contracts/RewardDistributor.sol";
import "../contracts/ContractRegistry.sol";
import "../contracts/AIToken.sol";

/// #3552 pins: unstakeFromPool must not book-and-emit rewards that are
/// never paid. Sub-minimum, unwired, or failed payouts accrue into
/// owedRewards and stay claimable via claimOwedRewards; Unstaked emits
/// the amount actually submitted to the distributor.

contract MockPerformanceAggregator3552 {
    function getReputationScore(address) external pure returns (uint256) {
        return 100;
    }

    function calculateAPYMultiplier(uint256) external pure returns (uint256) {
        return 10000;
    }
}

contract StakingPoolFactory3552Test is Test {
    ContractRegistry registry;
    StakingPoolFactory factory;
    RewardDistributor distributor;
    AIToken token;
    address staker = address(0x5);
    uint256 constant STAKE = 100e18;
    uint256 constant FLOAT = 100e18;
    // rewardDistributor is slot 7 (Ownable/ReentrancyGuard/Pausable take 0-2).
    bytes32 constant DISTRIBUTOR_SLOT = bytes32(uint256(7));

    function setUp() public {
        registry = new ContractRegistry();
        token = new AIToken(10_000_000e18);
        factory = new StakingPoolFactory(address(token));
        distributor = new RewardDistributor();
        MockPerformanceAggregator3552 agg = new MockPerformanceAggregator3552();

        registry.registerContract(keccak256("StakingPoolFactory"), address(factory));
        registry.registerContract(keccak256("PerformanceAggregator"), address(agg));
        registry.registerContract(keccak256("RewardDistributor"), address(distributor));
        factory.initialize(address(registry));
        distributor.initialize(address(registry));

        // Minimum lock (30 days) and minimum stake (100 AIT): 10% APY
        // accrues ~0.82 AIT per cycle — below the 1 AIT distributor minimum.
        factory.createPool("p", 1000, 30 days);

        // Composition with #3537: unstake rewards pay only out of the
        // explicit rewardReserve, so these pins — written against the
        // pre-#3537 general-balance payout — fund the reserve the way the
        // post-#3537 world does. 100 AIT never binds the payout sizes
        // exercised here (~1-2 AIT); the reserve cap itself is pinned by
        // #3537's own pin file.
        token.approve(address(factory), FLOAT);
        factory.depositRewards(FLOAT);
        token.transfer(staker, 100 * STAKE);
        vm.prank(staker);
        token.approve(address(factory), type(uint256).max);
    }

    function _cycle() internal {
        vm.prank(staker);
        factory.stakeInPool(1, STAKE);
        vm.warp(block.timestamp + 30 days + 1);
        vm.prank(staker);
        factory.unstakeFromPool(1, STAKE);
    }

    function _claims() internal view returns (uint256) {
        return distributor.getUserClaims(staker).length;
    }

    function test_SubMinimumRewardsAccrueAsOwed() public {
        _cycle();
        uint256 owed = factory.owedRewards(staker);
        assertGt(owed, 0);
        assertLt(owed, distributor.MIN_REWARD_AMOUNT());
        assertEq(_claims(), 0, "no claim may be created below the minimum");
        // claimOwedRewards cannot pay out a sub-minimum balance.
        vm.prank(staker);
        vm.expectRevert(StakingPoolFactory.RewardPayoutUnavailable.selector);
        factory.claimOwedRewards();
    }

    function test_OwedBatchesIntoNextPayout() public {
        _cycle(); // owed ~0.82 AIT
        _cycle(); // payout = rewards + owed >= 1 AIT -> paid, owed cleared
        assertEq(factory.owedRewards(staker), 0);
        assertEq(_claims(), 1);
        // The claim covers the batched amount, not just this cycle's rewards.
        uint256[] memory claims = distributor.getUserClaims(staker);
        (,,, uint256 amount, , , ) = distributor.rewardClaims(claims[0]);
        assertGe(amount, distributor.MIN_REWARD_AMOUNT());
    }

    function test_UnwiredDistributorAccruesThenPaysOnRewire() public {
        // Simulate the Sepolia state: distributor slot zeroed.
        vm.store(address(factory), DISTRIBUTOR_SLOT, bytes32(0));
        assertEq(address(factory.rewardDistributor()), address(0));

        _cycle();
        _cycle();
        uint256 owed = factory.owedRewards(staker);
        assertGe(owed, distributor.MIN_REWARD_AMOUNT());
        assertEq(_claims(), 0);

        vm.prank(staker);
        vm.expectRevert(StakingPoolFactory.RewardPayoutUnavailable.selector);
        factory.claimOwedRewards();

        // Re-wire and claim — the accrued balance pays out in full.
        vm.store(
            address(factory),
            DISTRIBUTOR_SLOT,
            bytes32(uint256(uint160(address(distributor))))
        );
        vm.prank(staker);
        factory.claimOwedRewards();
        assertEq(factory.owedRewards(staker), 0);
        assertEq(_claims(), 1);
    }
}
