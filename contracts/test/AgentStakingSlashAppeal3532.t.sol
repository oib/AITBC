// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3532 pins: resolveSlashAppeal used to flip an approved stake back to
/// ACTIVE while the owner kept the confiscated share paid out at slash
/// time -- the staker got nothing back, lost the slashed exit path, and a
/// later slash of the same stake could never be appealed because the
/// appeal record was never cleared.
///
/// Slash proceeds are now escrowed per stake instead of paying the owner
/// immediately: an approved appeal refunds the share to the staker AND
/// re-activates a still-SLASHED stake (the #3534/#3540 bookkeeping
/// composition -- the slash only de-accounted the confiscated share, so the
/// reduced amount stays consistent), a rejected or absent appeal lets the
/// owner collect via collectSlashProceeds once appealWindow has passed,
/// and resolveSlashAppeal clears the appeal record either way. UNBONDING
/// stakes slashed under #3544 escrow the same way and carry the same
/// appeal right; approval refunds the share while the stake keeps
/// exiting via completeUnbonding.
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

    /// The approved appeal refunds the confiscated share to the staker and
    /// re-activates the still-SLASHED stake at its reduced amount (the
    /// #3534/#3540 reactivation composition): the refund plus the reduced
    /// principal still exit, so the staker is made whole. Pre-fix the owner
    /// kept the share, the stake flipped ACTIVE with nothing returned, and
    /// the appeal record stayed filed forever.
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
        (,,,,,,, AgentStaking.StakeStatus status,,,,,,) = staking.stakes(id);
        assertEq(uint256(status), uint256(AgentStaking.StakeStatus.ACTIVE));

        // Nothing left for the owner to collect.
        uint256 readyAt = block.timestamp + staking.appealWindow() + 1;
        vm.warp(readyAt);
        assertFalse(_collect(id));

        // The re-activated stake exits via the normal unbond path at its
        // reduced amount -- refund + remainder = the original stake.
        uint256 lockEnd = block.timestamp + LOCK + staking.unbondingPeriod() + 1;
        vm.warp(lockEnd);
        vm.prank(staker);
        staking.unbondStake(id);
        vm.prank(staker);
        staking.completeUnbonding(id);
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

    /// #3532 x #3544 composition: an UNBONDING stake keeps its status when
    /// slashed but still escrows the confiscated share -- and carries the
    /// same appeal right. Approved: refund to the staker, stake keeps
    /// exiting via completeUnbonding at the reduced amount, staker whole.
    function test_UnbondingSlashAppealRefundsAndExitPaysReduced() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 slashAmount = (STAKE_AMOUNT * SLASH_PCT) / 100;

        // Past the lock: unbond, then slash while UNBONDING.
        uint256 unbondAt = block.timestamp + LOCK + 1;
        vm.warp(unbondAt);
        vm.prank(staker);
        staking.unbondStake(id);
        (,,,,,,, AgentStaking.StakeStatus status,,,,,,) = staking.stakes(id);
        assertEq(uint256(status), uint256(AgentStaking.StakeStatus.UNBONDING));

        _slash(id);
        (,,, uint256 amount,,,, AgentStaking.StakeStatus status2,,,,,,) = staking.stakes(id);
        assertEq(uint256(status2), uint256(AgentStaking.StakeStatus.UNBONDING));
        assertEq(amount, STAKE_AMOUNT - slashAmount);

        // The UNBONDING stake can appeal -- gated on live escrow, not status.
        vm.prank(staker);
        staking.appealSlashing(id, "slashed mid-exit");
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, true);

        // Refund paid; stake still UNBONDING (never resurrected to ACTIVE).
        assertEq(token.balanceOf(staker), 20000e18 - STAKE_AMOUNT + slashAmount);
        (,,,,,,, AgentStaking.StakeStatus status3,,,,,,) = staking.stakes(id);
        assertEq(uint256(status3), uint256(AgentStaking.StakeStatus.UNBONDING));

        // completeUnbonding pays the reduced amount once its window ends.
        uint256 doneAt = block.timestamp + staking.unbondingPeriod() + 1;
        vm.warp(doneAt);
        vm.prank(staker);
        staking.completeUnbonding(id);
        assertEq(token.balanceOf(staker), 20000e18);
    }

    /// Repeated slashes of an UNBONDING stake accumulate escrow (validator
    /// bounce: plain assignment would overwrite the earlier share), and the
    /// owner collects the sum after the window measured from the latest
    /// slash.
    function test_UnbondingSlashEscrowAccumulatesAcrossSlashes() public {
        uint256 id = _stake(STAKE_AMOUNT);
        uint256 unbondAt = block.timestamp + LOCK + 1;
        vm.warp(unbondAt);
        vm.prank(staker);
        staking.unbondStake(id);

        _slash(id); // 10% of 1000 = 100 -> amount 900
        _slash(id); // 10% of 900 = 90 -> escrow total 190

        uint256 ownerBefore = token.balanceOf(staking.owner());
        uint256 readyAt = block.timestamp + staking.appealWindow() + 1;
        vm.warp(readyAt);
        assertTrue(_collect(id));
        assertEq(token.balanceOf(staking.owner()) - ownerBefore, 190e18);
    }

    /// The appeal record is deleted on resolution: a stake slashed, appealed
    /// and approved can be slashed AGAIN and appealed AGAIN -- the old
    /// resolved-record behavior made every later slash unappealable.
    function test_ResolvedAppealDoesNotBlockLaterSlashAppeal() public {
        uint256 id = _stake(STAKE_AMOUNT);
        _slash(id);

        vm.prank(staker);
        staking.appealSlashing(id, "first");
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, true); // refund + reactivate ACTIVE

        // Second slash of the same stake -- new escrow, new appeal right.
        _slash(id);
        vm.prank(staker);
        staking.appealSlashing(id, "second");
        vm.prank(address(this));
        staking.resolveSlashAppeal(id, false); // reject -> owner collects

        uint256 ownerBefore = token.balanceOf(staking.owner());
        uint256 readyAt = block.timestamp + staking.appealWindow() + 1;
        vm.warp(readyAt);
        // Second slash took 10% of the reduced 900e18 = 90e18.
        assertTrue(_collect(id));
        assertEq(token.balanceOf(staking.owner()) - ownerBefore, 90e18);
    }
}
