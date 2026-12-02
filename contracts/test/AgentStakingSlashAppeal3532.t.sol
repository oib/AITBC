// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3532 pins (Director ruling: refund-not-reactivate R1 + UNBONDING U1):
/// resolveSlashAppeal used to flip an approved stake back to ACTIVE while
/// the owner kept the confiscated share paid out at slash time -- the
/// staker got nothing back, lost the slashed exit path, and a later slash
/// of the same stake could never be appealed because the appeal record was
/// never cleared.
///
/// ACTIVE slash proceeds are escrowed per stake instead of paying the
/// owner immediately: an approved appeal refunds the share to the staker
/// (minus the agent's outstanding reporter-reward debt, recovered
/// pro-rata) while the stake stays SLASHED -- approval is a monetary
/// reversal, never a resurrection -- and the staker exits via
/// withdrawSlashedStake at the reduced remainder. A rejected or absent
/// appeal lets the owner collect via collectSlashProceeds once
/// appealWindow has passed, and resolveSlashAppeal deletes the appeal
/// record either way so a later filing is not blocked.
///
/// UNBONDING stakes slashed under #3544 follow U1: the slash is final --
/// the owner is paid immediately at slash time, nothing is escrowed, no
/// slashedAt is stamped, and appealSlashing rejects them.
contract AgentStakingSlashAppeal3532Test is Test {
    AIToken token;
    AgentStaking staking;
    PerformanceVerifier pv;
    address agent = makeAddr("agent");
    address staker = makeAddr("staker");
    address oracle = makeAddr("oracle");

    uint256 constant STAKE_AMOUNT = 1000e18;
    uint256 constant SLASH_PCT = 10; // percent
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

    function _slash(uint256 id) internal {
        vm.prank(address(this));
        staking.slashStake(id, SLASH_PCT, "test");
    }

    /// Low-level collect so the pin compiles against the pre-fix contract
    /// (which has no collectSlashProceeds) -- on unfixed code the call
    /// simply fails and the success assertions die.
    function _collect(uint256 id) internal returns (bool ok) {
        (ok,) = address(staking).call(abi.encodeWithSignature("collectSlashProceeds(uint256)", id));
    }

    /// Headline: at slash time the owner must NOT be paid -- the share is
    /// escrowed until the appeal window closes. Pre-fix the owner balance
    /// jumped by the full slash amount here.
    function test_SlashProceedsEscrowedNotPaidToOwner() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 slashAmount = (STAKE_AMOUNT * SLASH_PCT) / 100;

        uint256 ownerBefore = token.balanceOf(staking.owner());
        _slash(id);

        assertEq(token.balanceOf(staking.owner()), ownerBefore);
        (,,,,,,, AgentStaking.StakeStatus status,,,,,,) = staking.stakes(id);
        assertEq(uint256(status), uint256(AgentStaking.StakeStatus.SLASHED));
        assertEq(slashAmount, 100e18);
    }

    /// After the appeal window with no appeal, anyone can push the escrowed
    /// proceeds to the owner. Pre-fix the call does not exist.
    function test_OwnerCollectsEscrowedProceedsAfterWindow() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 slashAmount = (STAKE_AMOUNT * SLASH_PCT) / 100;
        _slash(id);

        // Precomputed warp target -- reading block.timestamp after vm.warp
        // inside the same expression is unreliable under via_ir.
        uint256 readyAt = block.timestamp + staking.appealWindow() + 1;
        vm.warp(readyAt);

        uint256 ownerBefore = token.balanceOf(staking.owner());
        assertTrue(_collect(id));
        assertEq(token.balanceOf(staking.owner()) - ownerBefore, slashAmount);

        // Escrow consumed: a second collect finds nothing.
        assertFalse(_collect(id));
    }

    /// Collect is gated twice: not before slashedAt + appealWindow, and not
    /// while an appeal is still pending resolution.
    function test_CollectGatedByWindowAndPendingAppeal() public {
        uint256 id = _stake(STAKE_AMOUNT);
        _slash(id);

        // Inside the window: too early.
        assertFalse(_collect(id));

        // File an appeal inside the window, then move past it -- the pending
        // appeal still blocks the owner.
        uint256 appealDeadline = block.timestamp + staking.appealWindow() - 1;
        vm.warp(appealDeadline);
        vm.prank(staker);
        staking.appealSlashing(id, "not my fault");

        uint256 afterWindow = block.timestamp + 2;
        vm.warp(afterWindow);
        assertFalse(_collect(id));

        // Owner rejects -> record cleared -> collect succeeds.
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, false);
        assertTrue(_collect(id));
    }

    /// The approved appeal refunds the confiscated share to the staker but
    /// does NOT resurrect the position (R1): the stake stays SLASHED and
    /// exits through the slashed remainder path. Refund + remainder = the
    /// original stake, so the staker is made whole without being forced
    /// back under the lock. Pre-fix the owner kept the share, the stake
    /// flipped ACTIVE with nothing returned, and the appeal record stayed
    /// filed forever.
    function test_ApprovedAppealRefundsStakerShare() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 slashAmount = (STAKE_AMOUNT * SLASH_PCT) / 100;
        uint256 remainder = STAKE_AMOUNT - slashAmount;
        _slash(id);

        uint256 stakerBefore = token.balanceOf(staker);
        vm.prank(staker);
        staking.appealSlashing(id, "not my fault");
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, true);

        // The escrowed share went back to the staker, not the owner.
        assertEq(token.balanceOf(staker) - stakerBefore, slashAmount);
        // R1: still SLASHED -- approval is restitution, not reactivation.
        // It is NOT in the active lists and cannot be topped up or
        // unbonded normally.
        (,,,,,,, AgentStaking.StakeStatus status,,,,,,) = staking.stakes(id);
        assertEq(uint256(status), uint256(AgentStaking.StakeStatus.SLASHED));
        // Sole stake in the test -- the global active list must be empty:
        // no reactivation bookkeeping ran.
        assertEq(staking.getActiveStakes().length, 0);

        // Nothing left for the owner to collect.
        uint256 readyAt = block.timestamp + staking.appealWindow() + 1;
        vm.warp(readyAt);
        assertFalse(_collect(id));

        // The SLASHED stake exits via withdrawSlashedStake at its reduced
        // remainder once the unbonding period passes -- refund + remainder
        // = the original stake.
        uint256 exitAt = block.timestamp + staking.unbondingPeriod() + 1;
        vm.warp(exitAt);
        vm.prank(staker);
        staking.withdrawSlashedStake(id);
        assertEq(token.balanceOf(staker) - stakerBefore, STAKE_AMOUNT);
        assertGt(remainder, 0);
        assertEq(remainder, STAKE_AMOUNT - slashAmount);
    }

    /// Validator bounce respin: the staker may withdraw the SLASHED
    /// remainder while the appeal is still open (withdrawSlashedStake does
    /// not block on a pending appeal). Once the stake is COMPLETED the
    /// approved appeal must STILL refund the escrowed share -- the proceeds
    /// never left the contract. Pre-respin resolveSlashAppeal reverted at
    /// "Stake no longer slashed" and the escrowed share was stuck forever.
    function test_ApprovedAppealRefundsAfterRemainderWithdrawn() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 slashAmount = (STAKE_AMOUNT * SLASH_PCT) / 100;
        _slash(id);

        // Appeal inside the window, then let the unbonding period pass and
        // withdraw the remainder BEFORE the owner resolves.
        vm.prank(staker);
        staking.appealSlashing(id, "not my fault");

        uint256 unbondingAt = block.timestamp + staking.unbondingPeriod() + 1;
        vm.warp(unbondingAt);
        vm.prank(staker);
        staking.withdrawSlashedStake(id);
        (,,,,,,, AgentStaking.StakeStatus status,,,,,,) = staking.stakes(id);
        assertEq(uint256(status), uint256(AgentStaking.StakeStatus.COMPLETED));

        uint256 stakerBefore = token.balanceOf(staker);
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, true);

        // Escrowed share refunded even though the stake already exited.
        assertEq(token.balanceOf(staker) - stakerBefore, slashAmount);

        // Staker recovered remainder + share: made whole (started with
        // 20000e18, staked 1000e18, got back 900e18 remainder + 100e18 share).
        assertEq(token.balanceOf(staker), 20000e18);
    }

    /// A rejected appeal leaves the proceeds for the owner and clears the
    /// appeal record so collect is no longer blocked.
    function test_RejectedAppealClearsRecordAndOwnerCollects() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 slashAmount = (STAKE_AMOUNT * SLASH_PCT) / 100;
        _slash(id);

        vm.prank(staker);
        staking.appealSlashing(id, "please");
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, false);

        // Appeal record cleared: appellant is zeroed (pre-fix it stayed the
        // staker forever with resolved=true).
        (, address appellant,,,,) = staking.slashAppeals(id);
        assertEq(appellant, address(0));

        uint256 readyAt = block.timestamp + staking.appealWindow() + 1;
        vm.warp(readyAt);
        uint256 ownerBefore = token.balanceOf(staking.owner());
        assertTrue(_collect(id));
        assertEq(token.balanceOf(staking.owner()) - ownerBefore, slashAmount);
    }

    /// reportMaliciousAgent pays the reporter immediately out of the same
    /// proceeds; the owner's later collect is reduced by exactly that
    /// reward, so escrow + reward == the amount slashed (#1460 preserved).
    function test_ReporterRewardRecoveredFromOwnerCollect() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 slashAmount = (STAKE_AMOUNT * SLASH_PCT) / 100;

        // One performance submission at low accuracy makes the agent
        // reportable; the report slashes at defaultSlashingPercentage.
        vm.prank(oracle);
        staking.updateAgentPerformance(agent, 30, false);

        uint256 rewardBps = staking.slashReporterReward();
        uint256 expectedReward = (slashAmount * rewardBps) / 10000;

        uint256 oracleBefore = token.balanceOf(oracle);
        uint256 ownerBefore = token.balanceOf(staking.owner());
        vm.prank(oracle);
        staking.reportMaliciousAgent(agent, "bad output");
        // #3543: the reporter share is redirected to the owner -- the oracle
        // that can influence the accuracy floor must not profit from reports.
        assertEq(token.balanceOf(oracle), oracleBefore);
        assertEq(token.balanceOf(staking.owner()) - ownerBefore, expectedReward);

        uint256 readyAt = block.timestamp + staking.appealWindow() + 1;
        vm.warp(readyAt);
        assertTrue(_collect(id));

        // The reward advance is recovered from the escrowed proceeds, so
        // the owner's total across report + collect still equals the
        // confiscated share.
        assertEq(token.balanceOf(staking.owner()) - ownerBefore, slashAmount);
    }

    /// U1 ruling: an UNBONDING stake's slash is final. The owner is paid
    /// the confiscated share immediately at slash time, nothing is
    /// escrowed, no slashedAt is stamped, and the stake has no appeal
    /// right -- it exits via completeUnbonding at the reduced amount.
    function test_UnbondingSlashPaysOwnerImmediatelyNoAppeal() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 slashAmount = (STAKE_AMOUNT * SLASH_PCT) / 100;

        // Past the lock: unbond, then slash while UNBONDING.
        uint256 unbondAt = block.timestamp + LOCK + 1;
        vm.warp(unbondAt);
        vm.prank(staker);
        staking.unbondStake(id);
        (,,,,,,, AgentStaking.StakeStatus status,,,,,,) = staking.stakes(id);
        assertEq(uint256(status), uint256(AgentStaking.StakeStatus.UNBONDING));

        uint256 ownerBefore = token.balanceOf(staking.owner());
        _slash(id);
        (,,, uint256 amount,,,, AgentStaking.StakeStatus status2,,,,,,) = staking.stakes(id);
        assertEq(uint256(status2), uint256(AgentStaking.StakeStatus.UNBONDING));
        assertEq(amount, STAKE_AMOUNT - slashAmount);

        // U1: owner paid NOW -- no escrow, no appeal window.
        assertEq(token.balanceOf(staking.owner()) - ownerBefore, slashAmount);
        uint256 readyAt = block.timestamp + staking.appealWindow() + 1;
        vm.warp(readyAt);
        assertFalse(_collect(id));

        // No appeal right: a stake already exiting forfeits it.
        vm.prank(staker);
        vm.expectRevert(AgentStaking.NotSlashed.selector);
        staking.appealSlashing(id, "slashed mid-exit");

        // completeUnbonding pays the reduced amount once its window ends.
        uint256 doneAt = block.timestamp + staking.unbondingPeriod() + 1;
        vm.warp(doneAt);
        uint256 stakerBefore = token.balanceOf(staker);
        vm.prank(staker);
        staking.completeUnbonding(id);
        assertEq(token.balanceOf(staker) - stakerBefore, STAKE_AMOUNT - slashAmount);
    }

    /// U1: repeated slashes of an UNBONDING stake each pay the owner
    /// immediately -- there is no escrow to accumulate and no window to
    /// wait out. 10% of 1000 = 100, then 10% of the 900 remainder = 90.
    function test_UnbondingSlashPaysOwnerEachTime() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 unbondAt = block.timestamp + LOCK + 1;
        vm.warp(unbondAt);
        vm.prank(staker);
        staking.unbondStake(id);

        uint256 ownerBefore = token.balanceOf(staking.owner());
        _slash(id);
        _slash(id);
        assertEq(token.balanceOf(staking.owner()) - ownerBefore, 190e18);

        // And still nothing to collect -- UNBONDING never escrows.
        uint256 readyAt = block.timestamp + staking.appealWindow() + 1;
        vm.warp(readyAt);
        assertFalse(_collect(id));
    }

    /// The appeal record is deleted on resolution: after an approved
    /// appeal the staker can file AGAIN within the window (the old
    /// resolved-record behavior made every later filing impossible), and a
    /// second resolution cannot pay out twice -- the escrow was already
    /// consumed by the first refund.
    function test_ResolvedAppealDoesNotBlockLaterFiling() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 slashAmount = (STAKE_AMOUNT * SLASH_PCT) / 100;
        _slash(id);

        vm.prank(staker);
        staking.appealSlashing(id, "first");
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, true); // refund; stake stays SLASHED

        // Re-file within the window -- the deleted record does not block.
        vm.prank(staker);
        staking.appealSlashing(id, "second");
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, false); // reject -> record cleared

        // The first refund already consumed the escrow: nothing left for
        // the owner to collect and no second refund is possible.
        uint256 ownerBefore = token.balanceOf(staking.owner());
        uint256 readyAt = block.timestamp + staking.appealWindow() + 1;
        vm.warp(readyAt);
        assertFalse(_collect(id));
        assertEq(token.balanceOf(staking.owner()), ownerBefore);
        assertEq(slashAmount, 100e18);
    }

    /// Mandate 5: an approved appeal on a report-path slash recovers the
    /// agent's outstanding reporter-reward debt pro-rata BEFORE paying the
    /// staker. Without the cut the owner would keep the 5% advance AND the
    /// staker the full share -- the general pool subsidizes the reward.
    /// Here: 100e18 escrowed, 5e18 advance to owner; approval refunds the
    /// staker 95e18 and zeroes the debt, so owner + staker == the slash.
    function test_ApprovedAppealCutsRewardDebtBeforeRefund() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 slashAmount = (STAKE_AMOUNT * SLASH_PCT) / 100;

        vm.prank(oracle);
        staking.updateAgentPerformance(agent, 30, false);
        uint256 rewardBps = staking.slashReporterReward();
        uint256 expectedReward = (slashAmount * rewardBps) / 10000;
        assertGt(expectedReward, 0);

        uint256 stakerBefore = token.balanceOf(staker);
        uint256 ownerBefore = token.balanceOf(staking.owner());
        vm.prank(oracle);
        staking.reportMaliciousAgent(agent, "bad output");
        // Owner took only the reward advance; the share sits in escrow.
        assertEq(token.balanceOf(staking.owner()) - ownerBefore, expectedReward);

        vm.prank(staker);
        staking.appealSlashing(id, "appeal");
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, true);

        // Staker refund = escrow minus the debt cut.
        assertEq(token.balanceOf(staker) - stakerBefore, slashAmount - expectedReward);
        // Owner keeps exactly the advance; nothing remains to collect.
        assertEq(token.balanceOf(staking.owner()) - ownerBefore, expectedReward);
        uint256 readyAt = block.timestamp + staking.appealWindow() + 1;
        vm.warp(readyAt);
        assertFalse(_collect(id));
    }

    /// U1 conservation: a report that slashes ONLY an UNBONDING stake pays
    /// the owner the full slashed total immediately -- the reward advance
    /// is capped at the escrowed (ACTIVE) total, so owner entitlement is
    /// exactly totalSlashed and no debt is stranded against empty escrow.
    function test_UnbondingOnlyReportPaysOwnerExactlySlashedTotal() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 unbondAt = block.timestamp + LOCK + 1;
        vm.warp(unbondAt);
        vm.prank(staker);
        staking.unbondStake(id);

        vm.prank(oracle);
        staking.updateAgentPerformance(agent, 30, false);
        // No conditions set -> defaultSlashingPercentage (10%) applies:
        // 10% of 1000e18 = 100e18 slashed.
        uint256 expectedSlash = (STAKE_AMOUNT * 10) / 100;

        uint256 ownerBefore = token.balanceOf(staking.owner());
        vm.prank(oracle);
        staking.reportMaliciousAgent(agent, "bad output");

        // Owner got the whole slashed share once -- NOT share + a second
        // reward advance drawn from the general pool.
        assertEq(token.balanceOf(staking.owner()) - ownerBefore, expectedSlash);
        // The event still reports the notional reward for accountability.
        uint256 rewardBps = staking.slashReporterReward();
        assertEq((expectedSlash * rewardBps) / 10000, 5e18);
    }
}
