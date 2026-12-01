// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/RewardDistributor.sol";
import "../contracts/ContractRegistry.sol";
import "../contracts/AIToken.sol";

/// #3558 pins: deactivatePool must release the never-distributable
/// remainder (totalRewards - distributedRewards) from reservedByToken —
/// outstanding claims stay reserved until claimed, and the freed surplus
/// becomes emergencyWithdraw-able instead of locked forever.

contract RewardDistributor3558Test is Test {
    ContractRegistry registry;
    RewardDistributor distributor;
    AIToken token;
    address claimant = address(0xC3);

    uint256 constant POOL = 1000e18;
    uint256 constant DISTRIBUTED = 400e18;

    function setUp() public {
        registry = new ContractRegistry();
        token = new AIToken(1_000_000e18);
        distributor = new RewardDistributor();
        registry.registerContract(keccak256("RewardDistributor"), address(distributor));
        distributor.initialize(address(registry));
        token.approve(address(distributor), type(uint256).max);
    }

    function test_DeactivateReleasesUndistributedReserve() public {
        uint256 poolId = distributor.createRewardPool(address(token), POOL);
        address[] memory recipients = new address[](1);
        recipients[0] = claimant;
        uint256[] memory amounts = new uint256[](1);
        amounts[0] = DISTRIBUTED;
        distributor.distributeRewards(poolId, recipients, amounts);
        assertEq(distributor.reservedByToken(address(token)), POOL);

        distributor.deactivatePool(poolId);
        // Only the outstanding claim (400) stays reserved; the
        // undistributed 600 is released.
        assertEq(distributor.reservedByToken(address(token)), DISTRIBUTED);

        // The created claim is still payable after deactivation.
        uint256[] memory claims = distributor.getUserClaims(claimant);
        assertEq(claims.length, 1);
        vm.prank(claimant);
        distributor.claimReward(claims[0]);
        assertEq(distributor.reservedByToken(address(token)), 0);

        // The freed surplus is now withdrawable by the owner.
        uint256 bal = token.balanceOf(address(distributor));
        distributor.emergencyWithdraw(address(token), bal);
        assertEq(token.balanceOf(address(distributor)), 0);
    }

    function test_DeactivateCannotRunTwice() public {
        uint256 poolId = distributor.createRewardPool(address(token), POOL);
        distributor.deactivatePool(poolId);
        assertEq(distributor.reservedByToken(address(token)), 0);
        vm.expectRevert(); // PoolNotActive via validPool
        distributor.deactivatePool(poolId);
    }

    function test_UndistributedOnlyPoolFullyReleases() public {
        uint256 poolId = distributor.createRewardPool(address(token), POOL);
        distributor.deactivatePool(poolId);
        assertEq(distributor.reservedByToken(address(token)), 0);
    }
}
