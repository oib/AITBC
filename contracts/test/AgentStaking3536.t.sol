// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3536 pins: AUDIT-CT-STAKE-DISTRIBUTION-LOOP-STAKERS-DUST-1.
///
/// Three defects, one fix (reward-per-share accumulator + O(1) staker
/// removal + tracked remainder):
///
///   1. distributeAgentEarnings looped pool.stakers and wrote
///      pendingRewards per entry -- ~27k gas per distinct staker, so
///      ~1.1k stakers exceeded the block gas limit and distribution became
///      impossible. It is now O(1): accRewardPerShare += amount*SCALE/total.
///   2. _updateStakingPool linearly scanned pool.stakers to remove a
///      zero-share staker -- reached from _settleStakeExit and _applySlash,
///      so exits for late-array stakers grew with pool size. The membership
///      array is gone entirely: a stakerCount scalar is decremented on the
///      >0 -> 0 share transition, so exits are O(1) with no bookkeeping.
///   3. The per-staker floor dust stayed in the contract unassigned. The
///      accumulator remainder is now tracked in undistributedRewards and
///      rolled into the next distribution.
contract AgentStaking3536Test is Test {
    AIToken token;
    AgentStaking staking;
    PerformanceVerifier pv;

    address agentSmall = makeAddr("agentSmall");
    address agentLarge = makeAddr("agentLarge");
    address agentExit = makeAddr("agentExit");
    address agentRewards = makeAddr("agentRewards");
    address agentDust = makeAddr("agentDust");

    uint256 constant MIN_STAKE = 100e18;
    uint256 constant EARNINGS = 1000e18;
    uint256 constant N_LARGE = 40;

    function setUp() public {
        token = new AIToken(2_000_000e18);
        vm.warp(block.timestamp + 2 days);
        pv = new PerformanceVerifier(address(0x11), address(0x12), address(0x13));
        staking = new AgentStaking(address(token), address(pv));

        // Lift per-user rate limits so fixtures can accumulate many stakes.
        staking.setMaxStakesPerDay(100);
        staking.setMaxStakesPerUser(500);
        staking.setStakeCooldown(0);

        for (uint256 i = 0; i < N_LARGE + 8; i++) {
            address staker = _staker(i);
            token.transfer(staker, 10_000e18);
            vm.prank(staker);
            token.approve(address(staking), type(uint256).max);
        }
        // The test contract distributes earnings and claims nothing itself.
        token.approve(address(staking), type(uint256).max);
    }

    function _staker(uint256 i) internal pure returns (address) {
        return address(uint160(0xB000 + i));
    }

    function _stakeOn(address agent, uint256 stakerIdx, uint256 amount, uint256 lockPeriod) internal returns (uint256) {
        vm.prank(_staker(stakerIdx));
        return staking.stakeOnAgent(agent, amount, lockPeriod, false);
    }

    /// Distribution must cost the same whether the pool has 2 stakers or 40.
    /// Pre-fix the per-staker loop made the 40-staker call ~1M gas dearer.
    function test_DistributeGasIsFlatInStakerCount() public {
        staking.addSupportedAgent(agentSmall, AgentStaking.PerformanceTier.BRONZE);
        staking.addSupportedAgent(agentLarge, AgentStaking.PerformanceTier.BRONZE);

        _stakeOn(agentSmall, 0, MIN_STAKE, 30 days);
        _stakeOn(agentSmall, 1, MIN_STAKE, 30 days);
        for (uint256 i = 0; i < N_LARGE; i++) {
            _stakeOn(agentLarge, i, MIN_STAKE, 30 days);
        }

        // Warmup pass so the measured call sees identical storage warmth.
        staking.distributeAgentEarnings(agentSmall, EARNINGS);
        staking.distributeAgentEarnings(agentLarge, EARNINGS);

        uint256 g0 = gasleft();
        staking.distributeAgentEarnings(agentSmall, EARNINGS);
        uint256 gasSmall = g0 - gasleft();

        uint256 g1 = gasleft();
        staking.distributeAgentEarnings(agentLarge, EARNINGS);
        uint256 gasLarge = g1 - gasleft();

        assertLt(gasLarge, gasSmall + 100_000, "distribution grew with staker count");
    }

    /// A zero-share exit must not scale with pool membership: the last-
    /// joined staker's exit costs the same as the first-joined one's.
    /// Pre-fix the linear stakers[] scan made the late exit ~N cold SLOADs
    /// dearer.
    function test_ExitGasIsFlatInJoinOrder() public {
        staking.addSupportedAgent(agentExit, AgentStaking.PerformanceTier.BRONZE);

        uint256 lock = 30 days; // #3549: shortest listed lock tier (1 days is rejected)
        uint256[] memory ids = new uint256[](N_LARGE);
        for (uint256 i = 0; i < N_LARGE; i++) {
            ids[i] = _stakeOn(agentExit, i, MIN_STAKE, lock);
        }

        // Past lock end + unbondingPeriod (7 days) so completeUnbonding runs.
        vm.warp(block.timestamp + lock + 8 days);

        // Exit the LAST-joined staker first (pre-fix array tail = longest scan).
        address lastStaker = _staker(N_LARGE - 1);
        vm.prank(lastStaker);
        staking.unbondStake(ids[N_LARGE - 1]);
        uint256 g0 = gasleft();
        vm.prank(lastStaker);
        staking.completeUnbonding(ids[N_LARGE - 1]);
        uint256 gasLast = g0 - gasleft();

        // Then the FIRST-joined staker.
        address firstStaker = _staker(0);
        vm.prank(firstStaker);
        staking.unbondStake(ids[0]);
        uint256 g1 = gasleft();
        vm.prank(firstStaker);
        staking.completeUnbonding(ids[0]);
        uint256 gasFirst = g1 - gasleft();

        assertLt(gasLast, gasFirst + 20_000, "exit cost scaled with join order");
    }

    /// Two stakers with different shares split a distribution floor-exactly,
    /// each claims via claimPoolRewards, and claimed + remainder == the
    /// distributable amount -- no principal is touched.
    function test_RewardSplitClaimAndRemainder() public {
        staking.addSupportedAgent(agentRewards, AgentStaking.PerformanceTier.BRONZE);
        // No platform fee keeps the distributable amount exact.
        staking.updateConfiguration(500, 2000, 0);

        address stakerP = _staker(0);
        address stakerQ = _staker(1);
        _stakeOn(agentRewards, 0, 300e18, 30 days);
        _stakeOn(agentRewards, 1, 100e18, 30 days);

        uint256 balBefore = token.balanceOf(address(staking));
        staking.distributeAgentEarnings(agentRewards, EARNINGS);
        // Only reward tokens entered: distributableAmount == EARNINGS (fee 0).
        assertEq(token.balanceOf(address(staking)) - balBefore, EARNINGS);

        // 300:100 split of 1000e18 -> 750e18 / 250e18, exact at SCALE=1e18.
        assertEq(staking.pendingPoolRewards(agentRewards, stakerP), 750e18);
        assertEq(staking.pendingPoolRewards(agentRewards, stakerQ), 250e18);

        uint256 pBefore = token.balanceOf(stakerP);
        uint256 qBefore = token.balanceOf(stakerQ);
        vm.prank(stakerP);
        staking.claimPoolRewards(agentRewards);
        vm.prank(stakerQ);
        staking.claimPoolRewards(agentRewards);

        assertEq(token.balanceOf(stakerP) - pBefore, 750e18);
        assertEq(token.balanceOf(stakerQ) - qBefore, 250e18);
        assertEq(staking.pendingPoolRewards(agentRewards, stakerP), 0);
        assertEq(staking.pendingPoolRewards(agentRewards, stakerQ), 0);

        // Every reward token paid out; principal (400e18) untouched.
        assertEq(token.balanceOf(address(staking)), balBefore);
        (uint256 poolStaked,,,) = staking.getStakingPool(agentRewards);
        assertEq(poolStaked, 400e18);

        // Second claim reverts: nothing left.
        vm.prank(stakerP);
        vm.expectRevert(AgentStaking.NoRewardsToClaim.selector);
        staking.claimPoolRewards(agentRewards);
    }

    /// Accrued rewards survive a full exit: settle-before-mutate moves them
    /// into pendingRewards, and the exited staker can still claim them.
    function test_AccruedRewardsSurviveFullExit() public {
        staking.addSupportedAgent(agentRewards, AgentStaking.PerformanceTier.BRONZE);
        staking.updateConfiguration(500, 2000, 0);

        address stakerP = _staker(0);
        address stayer = _staker(1);
        uint256 idP = _stakeOn(agentRewards, 0, 100e18, 30 days); // #3549: listed tier
        _stakeOn(agentRewards, 1, 300e18, 30 days); // stays, keeps pool alive

        staking.distributeAgentEarnings(agentRewards, EARNINGS); // 1000e18, fee 0

        // stakerP is owed 250e18 (100 of 400 totalStaked). Exit fully.
        vm.warp(block.timestamp + 38 days); // past the 30-day lock + 7-day unbonding
        vm.prank(stakerP);
        staking.unbondStake(idP);
        vm.prank(stakerP);
        staking.completeUnbonding(idP);

        // Entitlement was settled into pendingRewards at exit -- claimable.
        assertEq(staking.pendingPoolRewards(agentRewards, stakerP), 250e18);
        uint256 pBefore = token.balanceOf(stakerP);
        vm.prank(stakerP);
        staking.claimPoolRewards(agentRewards);
        assertEq(token.balanceOf(stakerP) - pBefore, 250e18);

        // The remaining stayer keeps accruing on later distributions: it
        // still holds the unsettled 750e18 from the first distribution, plus
        // ~1000e18 from the second (now sole staker, T=300e18) -- the accDelta
        // floor leaves 100 wei in undistributedRewards, so the live accrual
        // is 1749999999999999999900, not exactly 1750e18.
        staking.distributeAgentEarnings(agentRewards, EARNINGS);
        assertEq(staking.pendingPoolRewards(agentRewards, stayer), 1_749_999_999_999_999_999_900);
        assertEq(staking.pendingPoolRewards(agentRewards, stakerP), 0);
    }

    /// The accumulator floor leaves a remainder that must be tracked, not
    /// burned: 3 x 100e18 stakers, distribute 100e18 -> accDelta floors and
    /// undistributedRewards must hold the shortfall and roll forward.
    function test_RemainderIsTrackedAndRecycled() public {
        staking.addSupportedAgent(agentDust, AgentStaking.PerformanceTier.BRONZE);
        staking.updateConfiguration(500, 2000, 0);

        for (uint256 i = 0; i < 3; i++) {
            _stakeOn(agentDust, i, MIN_STAKE, 30 days);
        }

        // T = 300e18, D = 100e18. accDelta = floor(100e18*1e18/300e18)
        //        = 333333333333333333; committed = accDelta*T/SCALE
        //        = 99999999999999999900 -> remainder = 100 wei.
        staking.distributeAgentEarnings(agentDust, 100e18);

        // stakingPools() getter returns the struct's value-type members in
        // declaration order, skipping mappings: (agentWallet, totalStaked,
        // totalRewards, poolAPY, lastDistributionTime, accRewardPerShare,
        // undistributedRewards, stakerCount).
        (,,,,, uint256 accAfterFirst, uint256 remAfterFirst, uint256 membersAfterFirst) = staking.stakingPools(agentDust);
        assertEq(membersAfterFirst, 3);
        assertEq(accAfterFirst, 333333333333333333);
        assertEq(remAfterFirst, 100);

        // Each staker's claimable: floor(100e18 * 333333333333333333 / 1e18)
        // = 33333333333333333300 -> sum = 99999999999999999900.
        // claimed(99999999999999999900) + rem(100) == distributable(100e18).
        uint256 sumClaimable;
        for (uint256 i = 0; i < 3; i++) {
            sumClaimable += staking.pendingPoolRewards(agentDust, _staker(i));
        }
        assertEq(sumClaimable, 99_999_999_999_999_999_900);
        assertEq(sumClaimable + remAfterFirst, 100e18);

        // Second distribution recycles the remainder into effectiveAmount:
        // eff = 100e18 + 100; accDelta2 = floor(eff*1e18/300e18)
        //      = 333333333333333333 (same floor); committed identical;
        // remainder grows to 200 -- the dust is carried, not stranded.
        staking.distributeAgentEarnings(agentDust, 100e18);
        (,,,,, uint256 accAfterSecond, uint256 remAfterSecond, uint256 membersAfterSecond) = staking.stakingPools(agentDust);
        assertEq(membersAfterSecond, 3);
        assertEq(accAfterSecond, 666666666666666666);
        assertEq(remAfterSecond, 200);

        // Total claimable now covers both distributions minus carried dust:
        // 2 * 99999999999999999900 committed + 200 remainder = 200e18 + 200 - 200...
        // claimed-side entitlement = 2*99999999999999999900 = 199999999999999999800;
        // + rem 200 = 200000000000000000000 == 2 * 100e18 received. Exact.
        uint256 sumClaimable2;
        for (uint256 i = 0; i < 3; i++) {
            sumClaimable2 += staking.pendingPoolRewards(agentDust, _staker(i));
        }
        assertEq(sumClaimable2, 199_999_999_999_999_999_800);
        assertEq(sumClaimable2 + remAfterSecond, 200e18);
    }
}
