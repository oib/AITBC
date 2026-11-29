// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AITBCGovernanceToken.sol";

/**
 * Pins issue #3608: on the live Sepolia AITBCGovernanceToken the 2x
 * staking vote multiplier persisted after the lock ended — stake is
 * fully liquid post-lock yet kept double weight forever. Additionally
 * _update checkpointed address(this), leaving a phantom voter equal to
 * totalStakedTokens in the votingPower mapping, and getVotingPower
 * returned the stored (write-time) value which could never decay.
 *
 * refreshVotingPower is invoked via low-level call so this file still
 * compiles against the pre-fix contract and dies on assertions.
 */
contract AITBCGovernanceTokenMultiplier3608Test is Test {
    AITBCGovernanceToken token;
    address user = address(0x1);

    uint256 constant STAKE = 1000 * 10**18;

    function setUp() public {
        token = new AITBCGovernanceToken();
        token.transfer(user, STAKE);
    }

    function _stake() internal {
        vm.prank(user);
        token.stake(STAKE, 30 days);
    }

    /// While locked the multiplier is 2x; once stakeLockEnd passes the
    /// same stake must read 1x — the position is fully liquid.
    function test_MultiplierExpiresWithLock() public {
        _stake();
        assertEq(token.getVotingPower(user), STAKE * 2);

        vm.warp(block.timestamp + 30 days + 1);
        // No transaction touched the account — the view must still decay.
        assertEq(token.getVotingPower(user), STAKE);
    }

    /// THE stale-checkpoint case: warp past the lock with zero writes,
    /// then ask for power at a post-expiry snapshot. The stored
    /// checkpoint says 2x; the fix recomputes the multiplier at the
    /// query timestamp and answers 1x.
    function test_PastPowerExpiresAtQueryTime() public {
        _stake();
        uint256 stakeTime = block.timestamp;
        uint256 lockEnd = stakeTime + 30 days;

        // Sanity: a snapshot inside the lock still reads 2x.
        assertEq(
            token.getPastVotingPower(user, lockEnd - 1),
            STAKE * 2
        );

        // A snapshot after expiry must read 1x even though no write
        // ever refreshed the checkpoint.
        uint256 afterExpiry = lockEnd + 1 days;
        vm.warp(afterExpiry);
        assertEq(token.getPastVotingPower(user, afterExpiry), STAKE);
    }

    /// The staking contract is not a voter: _update must not checkpoint
    /// address(this) — pre-fix votingPower[token] equalled
    /// totalStakedTokens, a phantom holder for views and indexers.
    function test_TokenContractIsNotAVoter() public {
        _stake();
        assertEq(token.votingPower(address(token)), 0);
        assertEq(token.getVotingPower(address(token)), 0);
    }

    /// The stored votingPower mapping only updates on writes; the
    /// permissionless refresh crank converges it after expiry.
    function test_RefreshVotingPowerConvergesStoredValue() public {
        _stake();
        assertEq(token.votingPower(user), STAKE * 2);

        vm.warp(block.timestamp + 30 days + 1);
        // Stored value is still the write-time 2x...
        assertEq(token.votingPower(user), STAKE * 2);
        // ...while the live view already reads 1x.
        assertEq(token.getVotingPower(user), STAKE);

        (bool ok,) = address(token).call(
            abi.encodeWithSignature("refreshVotingPower(address)", user)
        );
        assertTrue(ok);
        assertEq(token.votingPower(user), STAKE);
    }
}
