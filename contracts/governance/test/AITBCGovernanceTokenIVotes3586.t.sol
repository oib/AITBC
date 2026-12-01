// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AITBCGovernanceToken.sol";

/**
 * Pins issue #3586: AITBCGovernanceToken gained the ERC-6372/IERC5805
 * read surface (clock, CLOCK_MODE, getVotes, getPastVotes,
 * getPastTotalSupply) so the OZ Governor stack in AgentDAO can govern —
 * the live Sepolia AgentDAO reverted on every propose/vote because none
 * of these existed. The surface is read-only compatibility: it forwards
 * to the existing checkpoint machinery and must not change power math.
 */
contract AITBCGovernanceTokenIVotes3586Test is Test {
    AITBCGovernanceToken token;
    address user = address(0x1);
    address user2 = address(0x2);

    uint256 constant SUPPLY = 1_000_000_000 * 10**18;

    function setUp() public {
        token = new AITBCGovernanceToken();
    }

    /// ERC-6372: the clock is the timestamp and the mode string advertises
    /// timestamp-from-default — Governor delay/period are seconds.
    function test_ClockIsTimestamp() public {
        assertEq(token.clock(), uint48(block.timestamp));
        // solhint-disable-next-line func-name-mixedcase
        assertEq(token.CLOCK_MODE(), "mode=timestamp&from=default");
    }

    /// getVotes is the live power — identical to getVotingPower, including
    /// the address(this) == 0 rule and the stake multiplier.
    function test_GetVotesMatchesGetVotingPower() public {
        token.transfer(user, 1000 * 10**18);
        vm.prank(user);
        token.stake(400 * 10**18, 30 days);

        uint256 expected = token.getVotingPower(user);
        assertEq(token.getVotes(user), expected);
        // 600e18 liquid balance + 400e18 stake * 2x multiplier = 1400e18.
        assertEq(expected, 1400 * 10**18);
        // The pooled-stake contract itself is not a voter.
        assertEq(token.getVotes(address(token)), 0);
        assertEq(token.getVotes(address(0xdead)), 0);
    }

    /// getPastVotes is strictly-before: a checkpoint at exactly the
    /// timepoint is excluded (#1118), and it does NOT revert on a future
    /// timepoint (returns latest-before) — the documented deviation from
    /// OZ ERC20Votes that keeps quorum views total.
    function test_GetPastVotesStrictlyBefore() public {
        uint256 t0 = block.timestamp;
        token.transfer(user, 500 * 10**18); // checkpoint at t0

        // Same-timestamp lookup excludes the checkpoint.
        assertEq(token.getPastVotes(user, t0), 0);
        // One second later it counts.
        assertEq(token.getPastVotes(user, t0 + 1), 500 * 10**18);
        // Future timepoint: no revert, latest-before answer.
        assertEq(token.getPastVotes(user, t0 + 365 days), 500 * 10**18);
        // Never-held address: 0 at any timepoint.
        assertEq(token.getPastVotes(user2, t0 + 1), 0);
    }

    /// getPastVotes tracks balance changes: a transfer after the snapshot
    /// must not move the recorded power. Absolute warp targets + literal
    /// query timepoints — via_ir can rematerialize a block.timestamp
    /// captured before a warp, so captured-then-reused timestamps are
    /// fragile (#3586 test-only note).
    function test_GetPastVotesTracksCheckpoints() public {
        vm.warp(1_000);
        token.transfer(user, 500 * 10**18); // checkpoint @1000
        vm.warp(1_001);
        vm.prank(user);
        token.transfer(user2, 300 * 10**18); // user -> user2, checkpoint @1001

        assertEq(token.getPastVotes(user, 1_000), 0);
        assertEq(token.getPastVotes(user, 1_001), 500 * 10**18);
        assertEq(token.getPastVotes(user, 1_002), 200 * 10**18);
        assertEq(token.getPastVotes(user2, 1_001), 0);
        assertEq(token.getPastVotes(user2, 1_002), 300 * 10**18);
    }

    /// getPastTotalSupply = fixed TOTAL_SUPPLY + past-staked * (mult-1):
    /// TOTAL_SUPPLY before any stake, supply+stake after, back to
    /// TOTAL_SUPPLY after a full unstake — all strictly-before. Absolute
    /// warp targets + literal query timepoints (see the via_ir note in
    /// test_GetPastVotesTracksCheckpoints).
    function test_GetPastTotalSupplyTracksStakeHistory() public {
        vm.warp(2_000);
        // No stake yet: past supply is the bare TOTAL_SUPPLY.
        assertEq(token.getPastTotalSupply(2_001), SUPPLY);

        token.transfer(user, 1000 * 10**18);
        vm.warp(2_001);
        vm.prank(user);
        token.stake(600 * 10**18, 30 days); // stake checkpoint @2001

        // Strictly before the stake: still bare supply.
        assertEq(token.getPastTotalSupply(2_001), SUPPLY);
        // At/after the stake: TOTAL_SUPPLY + 600e18 * (2-1).
        uint256 withStake = SUPPLY + 600 * 10**18;
        assertEq(token.getPastTotalSupply(2_002), withStake);
        assertEq(token.getPastTotalSupply(2_001 + 365 days), withStake);

        // Second staker compounds the series.
        token.transfer(user2, 500 * 10**18);
        vm.warp(2_002);
        vm.prank(user2);
        token.stake(500 * 10**18, 30 days); // stake checkpoint @2002
        assertEq(
            token.getPastTotalSupply(2_003),
            SUPPLY + 1100 * 10**18
        );

        // Unstake requires the lock to lapse; warp past both locks then
        // unstake everything. The unstake checkpoint lands AT the unstake
        // timestamp, so a strictly-before query there still sees the
        // staked total — the bare supply only appears one timestamp later.
        uint256 unstakeTime = 2_002 + 31 days;
        vm.warp(unstakeTime);
        vm.prank(user);
        token.unstake(600 * 10**18);
        vm.prank(user2);
        token.unstake(500 * 10**18);
        // unstake writes one total-stake checkpoint per call at `unstakeTime`
        // (same timestamp, last write wins: total = 0 after both unstakes).
        assertEq(token.getPastTotalSupply(unstakeTime), SUPPLY + 1100 * 10**18);
        assertEq(token.getPastTotalSupply(unstakeTime + 1), SUPPLY);
    }

    /// Live total possible power still agrees with the past series at
    /// "now" — getTotalVotingPower() == getPastTotalSupply(now+1).
    function test_PastTotalSupplyAgreesWithLiveTotal() public {
        token.transfer(user, 1000 * 10**18);
        vm.prank(user);
        token.stake(600 * 10**18, 30 days);
        assertEq(
            token.getPastTotalSupply(block.timestamp + 1),
            token.getTotalVotingPower()
        );
    }
}
