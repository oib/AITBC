// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #1457 pin: SLASHED used to be terminal -- unbondStake requires ACTIVE and
/// completeUnbonding requires UNBONDING, so the un-slashed remainder of every
/// slashed stake was stranded in the contract forever, and the slash also
/// never unwound agentMetrics.totalStaked / pool stakerShares / totalStaked.
/// The remainder now exits via withdrawSlashedStake after unbondingPeriod
/// measured from slashedAt, and the confiscated share leaves the accounting
/// at slash time.
contract AgentStakingSlashExit1457Test is Test {
    AIToken token;
    AgentStaking staking;
    PerformanceVerifier pv;
    address agent = makeAddr("agent");
    address staker = makeAddr("staker");
    address other = makeAddr("other");
    address oracle = makeAddr("oracle");

    uint256 constant STAKE_AMOUNT = 1000e18;
    uint256 constant SLASH_PCT = 10; // percent

    function setUp() public {
        token = new AIToken(40000e18);
        vm.warp(block.timestamp + 2 days);
        pv = new PerformanceVerifier(address(0x11), address(0x12), address(0x13));
        staking = new AgentStaking(address(token), address(pv));
        staking.addSupportedAgent(agent, AgentStaking.PerformanceTier.BRONZE);

        staking.setMaxStakesPerDay(100);
        staking.setMaxStakesPerUser(500);
        staking.setStakeCooldown(0);

        token.transfer(staker, 20000e18);
        token.transfer(other, 20000e18);
        vm.startPrank(staker);
        token.approve(address(staking), type(uint256).max);
        vm.stopPrank();
        vm.startPrank(other);
        token.approve(address(staking), type(uint256).max);
        vm.stopPrank();
    }

    function _stake(address who, uint256 amount) internal returns (uint256) {
        vm.prank(who);
        return staking.stakeOnAgent(agent, amount, 30 days, false);
    }

    function _slashPctAmount(uint256 amount) internal pure returns (uint256) {
        return (amount * SLASH_PCT) / 100;
    }

    /// slashStake (owner path): exactly slashPct is confiscated, the
    /// remainder is recoverable, and metrics/pool unwind completely.
    function test_SlashRemainderWithdrawable() public {
        uint256 id = _stake(staker, STAKE_AMOUNT);
        uint256 slashAmount = _slashPctAmount(STAKE_AMOUNT);
        uint256 remainder = STAKE_AMOUNT - slashAmount;

        uint256 ownerBefore = token.balanceOf(address(this));
        uint256 stakerBefore = token.balanceOf(staker);

        vm.prank(address(this));
        staking.slashStake(id, SLASH_PCT, "test");

        // Only the configured percentage was confiscated -- and #3532: the
        // owner is NOT paid at slash time; the share sits in per-stake
        // escrow until the appeal window closes.
        assertEq(token.balanceOf(address(this)) - ownerBefore, 0);
        assertEq(token.balanceOf(staker), stakerBefore); // nothing paid yet

        // Accounting: the confiscated share left metrics + pool at slash time.
        (uint256 metricsStaked,,,,,,,) = staking.getAgentMetrics(agent);
        assertEq(metricsStaked, remainder);
        (uint256 poolStaked,,,) = staking.getStakingPool(agent);
        assertEq(poolStaked, remainder);

        // Too early: the unbonding delay measured from slashedAt still applies.
        vm.warp(block.timestamp + 6 days);
        vm.prank(staker);
        vm.expectRevert(AgentStaking.UnbondingPeriodNotEnded.selector);
        staking.withdrawSlashedStake(id);

        vm.warp(block.timestamp + 2 days);
        vm.prank(staker);
        staking.withdrawSlashedStake(id);

        assertEq(token.balanceOf(staker) - stakerBefore, remainder);

        // Fully unwound: metrics and pool back to zero for this agent.
        (metricsStaked,,,,,,,) = staking.getAgentMetrics(agent);
        assertEq(metricsStaked, 0);
        (poolStaked,,,) = staking.getStakingPool(agent);
        assertEq(poolStaked, 0);

        (,,, uint256 stakedAmount,,,,,,,,,,) = staking.stakes(id);
        (,,,,,,, AgentStaking.StakeStatus stakedStatus,,,,,,) = staking.stakes(id);
        assertEq(uint8(stakedStatus), uint8(AgentStaking.StakeStatus.COMPLETED));
        assertEq(stakedAmount, remainder);

        // Terminal: no second withdrawal, no unbonding path.
        vm.prank(staker);
        vm.expectRevert(AgentStaking.StakeNotSlashed.selector);
        staking.withdrawSlashedStake(id);
        vm.prank(staker);
        vm.expectRevert(AgentStaking.StakeNotActive.selector);
        staking.unbondStake(id);

        // #3532: the escrowed share is collectable once the appeal window
        // (3d, already past) has closed -- no appeal was filed.
        staking.collectSlashProceeds(id);
        assertEq(token.balanceOf(address(this)) - ownerBefore, slashAmount);
    }

    /// checkAndSlashAgent -> _slashAllStakesForAgent path: same guarantees
    /// across the batched slash loop.
    function test_BatchedSlashRemainderWithdrawable() public {
        uint256 idA = _stake(staker, STAKE_AMOUNT);
        uint256 idB = _stake(other, STAKE_AMOUNT);

        // #3541: checkAndSlashAgent requires >=1 submission; one low-accuracy
        // oracle report makes the agent slashable (avg 30 < defaultMinAccuracy).
        staking.addOracle(oracle);
        vm.prank(oracle);
        staking.updateAgentPerformance(agent, 30, false);

        // Slashable agent: averageAccuracy 30 (< defaultMinAccuracy), so the
        // owner's check slashes every stake at defaultSlashingPercentage.
        uint256 slashPct = staking.defaultSlashingPercentage();
        uint256 slashEach = (STAKE_AMOUNT * slashPct) / 100;
        uint256 remainderEach = STAKE_AMOUNT - slashEach;

        uint256 ownerBefore = token.balanceOf(address(this));
        vm.prank(address(this));
        staking.checkAndSlashAgent(agent);
        // #3532: proceeds escrow per stake, nothing reaches the owner yet.
        assertEq(token.balanceOf(address(this)) - ownerBefore, 0);

        (uint256 metricsStaked,,,,,,,) = staking.getAgentMetrics(agent);
        assertEq(metricsStaked, remainderEach * 2);
        (uint256 poolStaked,,,) = staking.getStakingPool(agent);
        assertEq(poolStaked, remainderEach * 2);

        uint256 unbonding = staking.unbondingPeriod();
        vm.warp(block.timestamp + unbonding + 1);

        uint256 stakerBefore = token.balanceOf(staker);
        uint256 otherBefore = token.balanceOf(other);
        vm.prank(staker);
        staking.withdrawSlashedStake(idA);
        vm.prank(other);
        staking.withdrawSlashedStake(idB);

        assertEq(token.balanceOf(staker) - stakerBefore, remainderEach);
        assertEq(token.balanceOf(other) - otherBefore, remainderEach);

        // #3532: both stakes' escrowed shares collect to the owner now that
        // the appeal window has passed.
        staking.collectSlashProceeds(idA);
        staking.collectSlashProceeds(idB);
        assertEq(token.balanceOf(address(this)) - ownerBefore, slashEach * 2);

        (metricsStaked,,,,,,,) = staking.getAgentMetrics(agent);
        assertEq(metricsStaked, 0);
        (poolStaked,,,) = staking.getStakingPool(agent);
        assertEq(poolStaked, 0);
    }

    /// Guards: only the staker can withdraw, and only while SLASHED.
    function test_WithdrawGuards() public {
        uint256 id = _stake(staker, STAKE_AMOUNT);
        vm.prank(address(this));
        staking.slashStake(id, SLASH_PCT, "test");

        vm.prank(other);
        vm.expectRevert(AgentStaking.NotStakeOwner.selector);
        staking.withdrawSlashedStake(id);

        // An ACTIVE stake cannot use the slashed-exit path.
        uint256 id2 = _stake(other, STAKE_AMOUNT);
        vm.prank(other);
        vm.expectRevert(AgentStaking.StakeNotSlashed.selector);
        staking.withdrawSlashedStake(id2);
    }

    /// #3532: an approved appeal on a stake whose remainder was already
    /// withdrawn still refunds the escrowed share -- but must NOT resurrect
    /// the COMPLETED stake (that would mint a phantom balance).
    function test_AppealCannotResurrectWithdrawnStake() public {
        uint256 id = _stake(staker, STAKE_AMOUNT);
        uint256 slashAmount = _slashPctAmount(STAKE_AMOUNT);
        vm.prank(address(this));
        staking.slashStake(id, SLASH_PCT, "test");

        vm.prank(staker);
        staking.appealSlashing(id, "not my fault");
        vm.warp(block.timestamp + staking.unbondingPeriod() + 1);
        vm.prank(staker);
        staking.withdrawSlashedStake(id);

        uint256 stakerBefore = token.balanceOf(staker);
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, true);

        // Escrowed share refunded; status stays COMPLETED -- no phantom
        // balance, and the resolved record is cleared.
        assertEq(token.balanceOf(staker) - stakerBefore, slashAmount);
        (,,,,,,, AgentStaking.StakeStatus status,,,,,,) = staking.stakes(id);
        assertEq(uint8(status), uint8(AgentStaking.StakeStatus.COMPLETED));
        (, address appellant,,,,) = staking.slashAppeals(id);
        assertEq(appellant, address(0));

        vm.prank(staker);
        vm.expectRevert(AgentStaking.StakeNotActive.selector);
        staking.unbondStake(id);
    }

    /// While still SLASHED (inside the appeal window), an approved appeal
    /// refunds the escrowed share (#3532) but does NOT resurrect the
    /// position (R1 ruling): the stake stays SLASHED and exits via the
    /// slashed remainder path.
    function test_AppealRestoreStillWorks() public {
        uint256 id = _stake(staker, STAKE_AMOUNT);
        uint256 slashAmount = _slashPctAmount(STAKE_AMOUNT);
        vm.prank(address(this));
        staking.slashStake(id, SLASH_PCT, "test");

        uint256 stakerBefore = token.balanceOf(staker);
        vm.prank(staker);
        staking.appealSlashing(id, "not my fault");
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, true);

        // #3532: the confiscated share went back to the staker.
        assertEq(token.balanceOf(staker) - stakerBefore, slashAmount);

        // R1: still SLASHED -- restitution without reactivation.
        (,,,,,, AgentStaking.StakeStatus status,,,,) = staking.getStake(id);
        assertEq(uint8(status), uint8(AgentStaking.StakeStatus.SLASHED));

        // Remainder still accounted exactly once: metrics/pool hold it, and
        // the slashed exit pays out only the remainder (slash share gone).
        (uint256 metricsStaked,,,,,,,) = staking.getAgentMetrics(agent);
        assertEq(metricsStaked, STAKE_AMOUNT - slashAmount);
    }
}
