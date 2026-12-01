// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3531 pins: completeUnbonding charged the 10% "early unbond" penalty on
/// every completion before endTime + 30 days. But unbondStake requires
/// block.timestamp >= endTime, so an exit can never *begin* early — the
/// window penalised every prompt on-time exit (unbond at lock end,
/// complete after the 7-day unbonding) while stakers who waited 30+ days
/// escaped it. The penalty is removed; on-time exits pay full principal.
///
/// All warp targets are absolute timestamps computed by _times() BEFORE
/// the first cheatcode call — via_ir miscompiles fresh arithmetic (and
/// external calls) evaluated after vm.* calls.
contract AgentStakingEarlyPenalty3531Test is Test {
    AIToken token;
    AgentStaking staking;
    PerformanceVerifier pv;
    address agent = makeAddr("agent");
    address staker = makeAddr("staker");

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        pv = new PerformanceVerifier(address(0x11), address(0x12), address(0x13));
        staking = new AgentStaking(address(token), address(pv));
        staking.addSupportedAgent(agent, AgentStaking.PerformanceTier.BRONZE);
        token.mint(staker, 2000e18);
        vm.prank(staker);
        token.approve(address(staking), 2000e18);
    }

    /// Every timestamp this file needs, computed pre-cheatcode.
    function _times()
        internal
        view
        returns (
            uint256 endTime,
            uint256 earliestComplete,
            uint256 lateUnbond,
            uint256 lateComplete,
            uint256 earlyExit
        )
    {
        uint256 t0 = block.timestamp;
        endTime = t0 + 30 days;
        earliestComplete = endTime + 7 days; // endTime + unbondingPeriod
        lateUnbond = endTime + 20 days;
        lateComplete = endTime + 27 days; // inside the old endTime+30d window
        earlyExit = endTime - 1;
    }

    function _stake() internal returns (uint256 id) {
        vm.prank(staker);
        id = staking.stakeOnAgent(agent, 500e18, 30 days, false);
    }

    /// Headline: unbond exactly at lock end, complete the moment the
    /// unbonding period ends — the canonical on-time exit. Must pay 100%.
    function test_OnTimeExitAtEarliestCompletionPaysFull() public {
        (uint256 endTime, uint256 earliestComplete,,,) = _times();
        uint256 id = _stake();

        vm.warp(endTime);
        vm.prank(staker);
        staking.unbondStake(id);

        vm.warp(earliestComplete);
        address treasury = staking.owner();
        uint256 treasuryBefore = token.balanceOf(treasury);
        uint256 stakerBefore = token.balanceOf(staker);
        vm.prank(staker);
        staking.completeUnbonding(id);

        assertEq(token.balanceOf(staker) - stakerBefore, 500e18);
        assertEq(token.balanceOf(treasury) - treasuryBefore, 0);
    }

    /// A late unbond still inside the old 30-day window is equally on-time —
    /// no exit can begin before endTime, so no completion is ever "early".
    function test_LateUnbondInsideOldWindowPaysFull() public {
        (, , uint256 lateUnbond, uint256 lateComplete,) = _times();
        uint256 id = _stake();

        vm.warp(lateUnbond);
        vm.prank(staker);
        staking.unbondStake(id);

        vm.warp(lateComplete);
        uint256 stakerBefore = token.balanceOf(staker);
        vm.prank(staker);
        staking.completeUnbonding(id);

        assertEq(token.balanceOf(staker) - stakerBefore, 500e18);
    }

    /// Guard: exits still cannot begin before the lock ends.
    function test_UnbondBeforeLockEndStillReverts() public {
        (, , , , uint256 earlyExit) = _times();
        uint256 id = _stake();

        vm.warp(earlyExit);
        vm.prank(staker);
        vm.expectRevert(AgentStaking.LockPeriodNotEnded.selector);
        staking.unbondStake(id);
    }

    /// Guard: a genuinely late exit also pays full principal.
    function test_ExitPastOldWindowPaysFull() public {
        (uint256 endTime,,,,) = _times();
        uint256 completeTime = endTime + 31 days;
        uint256 id = _stake();

        vm.warp(endTime);
        vm.prank(staker);
        staking.unbondStake(id);

        vm.warp(completeTime);
        uint256 stakerBefore = token.balanceOf(staker);
        vm.prank(staker);
        staking.completeUnbonding(id);

        assertEq(token.balanceOf(staker) - stakerBefore, 500e18);
    }
}
