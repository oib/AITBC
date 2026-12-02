// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3540 pins, superseded by the #3532 R1 ruling: an approved appeal used to
/// reinstate the stake (SLASHED -> ACTIVE) and re-append its id to
/// agentStakes so future slash rounds could reach it again. The ruling
/// made approval a monetary reversal only -- the escrowed share is
/// refunded but the position never resurrects. These tests now pin the
/// negative accounting: no reactivation, no re-append, no re-slashed
/// ambiguity, and the staker still exits whole via the slashed path.
contract AgentStakingReinstatedSlash3540Test is Test {
    AIToken token;
    AgentStaking staking;
    PerformanceVerifier pv;
    address agent = makeAddr("agent");
    address staker = makeAddr("staker");
    // The oracle needs a known key only so the test can prank it; the
    // updateAgentPerformance call is a plain authorized-oracle call.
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

        staking.setMaxStakesPerDay(100);
        staking.setMaxStakesPerUser(500);
        staking.setStakeCooldown(0);

        token.transfer(staker, 20000e18);
        vm.startPrank(staker);
        token.approve(address(staking), type(uint256).max);
        vm.stopPrank();
    }

    function _stake(uint256 amount) internal returns (uint256) {
        vm.prank(staker);
        return staking.stakeOnAgent(agent, amount, LOCK, false);
    }

    /// #3541: checkAndSlashAgent refuses agents with zero performance
    /// submissions. One low-accuracy oracle update opens the slash path;
    /// accuracy stays under the floor so the default percentage applies.
    function _makeSlashable() internal {
        vm.prank(oracle);
        staking.updateAgentPerformance(agent, 10, false);
    }

    function _status(uint256 id) internal view returns (AgentStaking.StakeStatus) {
        (,,,,,,, AgentStaking.StakeStatus status,,,,,,) = staking.stakes(id);
        return status;
    }

    function _amount(uint256 id) internal view returns (uint256) {
        (,,, uint256 amount,,,,,,,,,,) = staking.stakes(id);
        return amount;
    }

    /// Headline (R1): round 1 slashes both stakes; stake 0's appeal is
    /// approved -- refunded but NOT reinstated. It stays SLASHED, stays
    /// out of every active list, is not re-appended to agentStakes, and
    /// the next slash round cannot reach it again (SLASHED is terminal).
    function test_ApprovedAppealDoesNotReactivate() public {
        uint256 idA = _stake(STAKE_AMOUNT);
        _stake(STAKE_AMOUNT);
        _makeSlashable();

        // Round 1: default 10% on both ACTIVE stakes.
        staking.checkAndSlashAgent(agent);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));
        uint256 lenBefore = staking.getAgentStakes(agent).length;

        // Appeal approved -> refund paid, stake stays SLASHED.
        vm.prank(staker);
        staking.appealSlashing(idA, "not my fault");
        staking.resolveSlashAppeal(idA, true);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));

        // No reactivation bookkeeping: agentStakes keeps its length (no
        // re-append below/above the slashProgress cursor) and the global
        // active list is empty -- both stakes were slashed.
        assertEq(staking.getAgentStakes(agent).length, lenBefore);
        assertEq(staking.getActiveStakes().length, 0);

        // Terminal guards: cannot top up, cannot unbond normally, cannot
        // be slashed again.
        vm.prank(staker);
        vm.expectRevert();
        staking.addToStake(idA, 500e18);
        vm.prank(staker);
        vm.expectRevert();
        staking.unbondStake(idA);
        vm.prank(address(this));
        vm.expectRevert();
        staking.slashStake(idA, 10, "again");

        // Round 2 touches nothing -- the SLASHED stake is invisible to
        // every slash path now and forever.
        staking.checkAndSlashAgent(agent);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));
        assertEq(_amount(idA), 900e18);
    }

    /// The refunded share plus the reduced remainder still exit: the
    /// staker is made whole through the slashed path without the position
    /// ever becoming active again.
    function test_ApprovedRefundThenSlashedExitMakesStakerWhole() public {
        uint256 idA = _stake(STAKE_AMOUNT);
        _makeSlashable();

        staking.checkAndSlashAgent(agent);
        uint256 slashAmount = (STAKE_AMOUNT * 10) / 100; // 100e18
        uint256 remainder = STAKE_AMOUNT - slashAmount;

        vm.prank(staker);
        staking.appealSlashing(idA, "appeal");
        uint256 stakerBefore = token.balanceOf(staker);
        staking.resolveSlashAppeal(idA, true);
        assertEq(token.balanceOf(staker) - stakerBefore, slashAmount);

        // Slashed exit after the unbonding period pays the remainder.
        uint256 exitAt = block.timestamp + staking.unbondingPeriod() + 1;
        vm.warp(exitAt);
        vm.prank(staker);
        staking.withdrawSlashedStake(idA);
        assertEq(token.balanceOf(staker) - stakerBefore, STAKE_AMOUNT);
        assertEq(_amount(idA), remainder);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.COMPLETED));
    }

    /// Snapshot semantics are now trivially safe: with no re-append there
    /// is no cursor edge case -- an open round's endIndex and
    /// slashProgress behave exactly as if the appeal never happened.
    function test_OpenRoundUnaffectedByApprovedAppeal() public {
        staking.setMaxSlashBatch(1);
        uint256 idA = _stake(STAKE_AMOUNT);
        uint256 idB = _stake(STAKE_AMOUNT);
        _makeSlashable();

        // Round 1 opens with endIndex=2, batch=1: only index 0 (idA)
        // slashed; slashProgress=1, idB still queued.
        staking.checkAndSlashAgent(agent);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));
        assertEq(uint256(_status(idB)), uint256(AgentStaking.StakeStatus.ACTIVE));

        // Approved appeal mid-round: refund paid, idA stays SLASHED and
        // is NOT re-appended -- agentStakes length is unchanged.
        vm.prank(staker);
        staking.appealSlashing(idA, "appeal");
        staking.resolveSlashAppeal(idA, true);
        assertEq(staking.getAgentStakes(agent).length, 2);

        // Finish the open round: idB slashed, idA untouched.
        staking.continueSlashing(agent);
        assertEq(uint256(_status(idB)), uint256(AgentStaking.StakeStatus.SLASHED));
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));

        // A later round still cannot reach idA -- SLASHED is terminal.
        staking.checkAndSlashAgent(agent);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));
        assertEq(_amount(idA), 900e18);
    }

    /// Guard: a rejected appeal pays nothing, clears the record, and the
    /// stake stays SLASHED with its escrow intact for the owner to
    /// collect after the window.
    function test_RejectedAppealKeepsStakeSlashed() public {
        uint256 idA = _stake(STAKE_AMOUNT);
        _stake(STAKE_AMOUNT);
        _makeSlashable();

        staking.checkAndSlashAgent(agent);
        uint256 lenBefore = staking.getAgentStakes(agent).length;

        vm.prank(staker);
        staking.appealSlashing(idA, "appeal");
        staking.resolveSlashAppeal(idA, false);

        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));
        assertEq(staking.getAgentStakes(agent).length, lenBefore);
    }
}
