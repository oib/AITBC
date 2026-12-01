// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3530 pins: continueSlashing must finish an explicitly opened slash round
/// -- never slash an unassessed agent, never walk stakes created after the
/// round opened, and always use the round's recorded percentage.
///
/// Pre-fix continueSlashing was callable by anyone and only checked
/// `slashProgress < agentStakes.length`. Since slashProgress defaults to 0
/// for every agent, any address could slash up to maxSlashBatch ACTIVE
/// stakes of ANY agent at the default 10% -- agents never assessed, stakes
/// opened after the call included -- with proceeds to the owner.
contract AgentStakingContinueSlashing3530Test is Test {
    AIToken token;
    AgentStaking staking;
    PerformanceVerifier pv;
    address agent = makeAddr("agent");
    address staker = makeAddr("staker");
    address attacker = makeAddr("attacker");
    address oracle = makeAddr("oracle");

    uint256 constant STAKE_AMOUNT = 1000e18;
    uint256 constant LOCK = 30 days;

    function setUp() public {
        token = new AIToken(40000e18);
        vm.warp(block.timestamp + 2 days);
        pv = new PerformanceVerifier(address(0x11), address(0x12), address(0x13));
        staking = new AgentStaking(address(token), address(pv));
        staking.addSupportedAgent(agent, AgentStaking.PerformanceTier.BRONZE);
        // #3541: checkAndSlashAgent requires >=1 submission; one low-accuracy
        // oracle report makes the agent slashable through the accuracy branch.
        staking.addOracle(oracle);
        vm.prank(oracle);
        staking.updateAgentPerformance(agent, 30, false);

        staking.setMaxStakesPerDay(100);
        staking.setMaxStakesPerUser(500);
        staking.setStakeCooldown(0);
        staking.setMaxSlashBatch(1); // force multi-call rounds

        token.transfer(staker, 20000e18);
        vm.startPrank(staker);
        token.approve(address(staking), type(uint256).max);
        vm.stopPrank();
    }

    function _stake(uint256 amount) internal returns (uint256) {
        vm.prank(staker);
        return staking.stakeOnAgent(agent, amount, LOCK, false);
    }

    /// The headline bug: an agent that was never assessed must be
    /// un-slashable through continueSlashing. Pre-fix the call walked the
    /// agent's ACTIVE stakes at 10% and paid the owner.
    function test_ContinueSlashingRequiresOpenedRound() public {
        _stake(STAKE_AMOUNT);
        _stake(STAKE_AMOUNT);

        uint256 ownerBefore = token.balanceOf(address(staking.owner()));

        vm.prank(attacker);
        vm.expectRevert(AgentStaking.NothingLeftToSlash.selector);
        staking.continueSlashing(agent);

        // Stakes untouched, nothing confiscated.
        assertEq(token.balanceOf(address(staking.owner())), ownerBefore);
        (,,,,,,, AgentStaking.StakeStatus status,,,,,,) = staking.stakes(0);
        assertEq(uint256(status), uint256(AgentStaking.StakeStatus.ACTIVE));
    }

    /// A stake created after the round opened must survive the round:
    /// continueSlashing walks only up to the snapshot endIndex. Pre-fix it
    /// re-read agentStakes.length, found the late stake in range, and
    /// slashed it.
    function test_StakesCreatedAfterRoundAreNotSlashed() public {
        staking.setMaxSlashBatch(2);
        _stake(STAKE_AMOUNT);
        _stake(STAKE_AMOUNT);

        // Owner assesses the agent: batch=2 slashes both stakes and the
        // round completes at endIndex=2.
        staking.checkAndSlashAgent(agent);
        assertEq(staking.slashProgress(agent), 2);

        // A new stake lands at index 2 -- after the snapshot.
        uint256 lateId = _stake(STAKE_AMOUNT);

        // The round is finished: nothing left in-range. Pre-fix this call
        // re-read the live length, saw index 2, and slashed the late stake.
        vm.prank(attacker);
        vm.expectRevert(AgentStaking.NothingLeftToSlash.selector);
        staking.continueSlashing(agent);

        (,,,,,,, AgentStaking.StakeStatus lateStatus,,,,,,) = staking.stakes(lateId);
        assertEq(uint256(lateStatus), uint256(AgentStaking.StakeStatus.ACTIVE));
        (,,, uint256 lateAmount,,,,,,,,,,) = staking.stakes(lateId);
        assertEq(lateAmount, STAKE_AMOUNT);
    }

    /// The round pins the percentage recorded at assessment time: changing
    /// slashingConditions mid-round must not alter what continueSlashing
    /// confiscates. Pre-fix it re-read the live conditions (50% here).
    function test_RoundKeepsAssessmentPercentage() public {
        _stake(STAKE_AMOUNT);
        _stake(STAKE_AMOUNT);

        // Assessment at the default 10%.
        staking.checkAndSlashAgent(agent);
        assertEq(staking.slashProgress(agent), 1);

        // Owner raises the agent's slash percentage mid-round.
        staking.setSlashingConditions(agent, 50, 5, 50);

        staking.continueSlashing(agent);

        // Index 1 slashed at the round's 10%, not the new 50%.
        uint256 id1 = staking.agentStakes(agent, 1);
        (,,, uint256 amount1,,,,,,,,,,) = staking.stakes(id1);
        assertEq(amount1, STAKE_AMOUNT - (STAKE_AMOUNT * 10) / 100);
    }
}
