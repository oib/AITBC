// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3541 pins: checkAndSlashAgent had two defects the report path did not.
/// (a) No totalSubmissions > 0 guard -- a freshly listed agent's
///     averageAccuracy is 0 by initialization, so the first owner check
///     slashed every stake with no evidence.
/// (b) missedJobs was a LIFETIME count (totalSubmissions -
///     successfulSubmissions) while maxMissedJobs is documented as
///     "consecutive" -- an agent with 6 failures scattered across 100
///     mostly-successful jobs stayed slashable on every check.
contract AgentStakingFreshAgentSlash3541Test is Test {
    AIToken token;
    AgentStaking staking;
    PerformanceVerifier pv;
    address agent = makeAddr("agent");
    address staker = makeAddr("staker");
    address oracle = makeAddr("oracle");

    uint256 constant STAKE_AMOUNT = 1000e18;
    uint256 constant LOCK = 30 days;

    function setUp() public {
        token = new AIToken(40000e18);
        vm.warp(block.timestamp + 2 days);
        pv = new PerformanceVerifier(address(0x11), address(0x12), address(0x13));
        staking = new AgentStaking(address(token), address(pv));
        staking.addSupportedAgent(agent, AgentStaking.PerformanceTier.BRONZE);
        staking.addOracle(oracle);
        staking.setPerformanceUpdateDelay(0); // pins need many updates

        staking.setMaxStakesPerDay(100);
        staking.setMaxStakesPerUser(500);
        staking.setStakeCooldown(0);

        token.transfer(staker, 20000e18);
        vm.startPrank(staker);
        token.approve(address(staking), type(uint256).max);
        vm.stopPrank();
    }

    function _stake() internal returns (uint256) {
        vm.prank(staker);
        return staking.stakeOnAgent(agent, STAKE_AMOUNT, LOCK, false);
    }

    function _status(uint256 id) internal view returns (AgentStaking.StakeStatus) {
        (,,,,,,, AgentStaking.StakeStatus status,,,,,,) = staking.stakes(id);
        return status;
    }

    function _report(bool success, uint256 accuracy) internal {
        vm.prank(oracle);
        staking.updateAgentPerformance(agent, accuracy, success);
    }

    /// (a) A fresh agent must not be slashable: checkAndSlashAgent reverts
    /// instead of confiscating every stake on zero evidence. Unfixed it
    /// slashes (avgAccuracy 0 < 50).
    function test_FreshAgentCannotBeSlashed() public {
        uint256 id = _stake();

        vm.expectRevert("No performance submissions");
        staking.checkAndSlashAgent(agent);

        assertEq(uint256(_status(id)), uint256(AgentStaking.StakeStatus.ACTIVE));
        (,,, uint256 amount,,,,,,,,,,) = staking.stakes(id);
        assertEq(amount, STAKE_AMOUNT);
    }

    /// (b) Lifetime misses must not count as consecutive: 8 failures
    /// scattered across 10 submissions (2 successes reset the streak), all
    /// at accuracy 100 so only the missed-jobs branch can fire. avgAccuracy
    /// stays 100 >= minAccuracy. Unfixed missedJobs = 8 > 5 -> slashed.
    function test_ScatteredLifetimeMissesDoNotSlash() public {
        uint256 id = _stake();

        // F F S F F S F F S F -- 8 lifetime misses, max streak 2.
        _report(false, 100);
        _report(false, 100);
        _report(true, 100);
        _report(false, 100);
        _report(false, 100);
        _report(true, 100);
        _report(false, 100);
        _report(false, 100);
        _report(true, 100);
        _report(false, 100);

        staking.checkAndSlashAgent(agent);

        assertEq(uint256(_status(id)), uint256(AgentStaking.StakeStatus.ACTIVE));
        (,,, uint256 amount,,,,,,,,,,) = staking.stakes(id);
        assertEq(amount, STAKE_AMOUNT);
    }

    /// Guard: a genuine consecutive-miss streak still slashes -- the
    /// counter is not a blanket amnesty. Passes on both trees.
    function test_ConsecutiveMissesStillSlash() public {
        uint256 id = _stake();

        // avgAccuracy 70 >= 50 so only the missed-jobs branch can fire;
        // 6 consecutive misses > defaultMaxMissedJobs (5).
        for (uint256 i = 0; i < 6; i++) {
            _report(false, 70);
        }
        staking.checkAndSlashAgent(agent);
        assertEq(uint256(_status(id)), uint256(AgentStaking.StakeStatus.SLASHED));
    }

    /// Guard: the low-accuracy branch is unchanged -- submissions with
    /// averageAccuracy below the minimum still slash.
    function test_LowAccuracyStillSlashes() public {
        uint256 id = _stake();
        _report(false, 30);

        staking.checkAndSlashAgent(agent);
        assertEq(uint256(_status(id)), uint256(AgentStaking.StakeStatus.SLASHED));
    }
}
