// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3535 pin: a tier change used to rewrite stake.currentAPY/agentTier on
/// every ACTIVE stake of the agent (~35k gas per stake on upgrade, ~18k on
/// downgrade), so a few hundred staked positions could push
/// updateAgentPerformance past the block gas limit and freeze the agent's
/// tier -- and anyone can grow the active-stake set. Stake APY/tier are now
/// derived lazily from the agent's live tier at read time
/// (_effectiveStakeTerms), making a tier change O(1) in stake count.
contract AgentStaking3535Test is Test {
    AIToken token;
    AgentStaking staking;
    PerformanceVerifier pv;
    address agentWarmup = makeAddr("agentWarmup");
    address agentSmall = makeAddr("agentSmall");
    address agentLarge = makeAddr("agentLarge");
    address oracle = makeAddr("oracle");

    uint256 constant MIN_STAKE = 100e18;
    // Pre-fix the upgrade loop cost ~35k gas per active stake, so 36 extra
    // stakes added ~1.26M gas -- three orders of magnitude over this bound.
    uint256 constant GAS_FLAT_DELTA = 150_000;

    function setUp() public {
        token = new AIToken(40000e18); // to this contract; mint() has a 1-day cooldown
        vm.warp(block.timestamp + 2 days);
        pv = new PerformanceVerifier(address(0x11), address(0x12), address(0x13));
        staking = new AgentStaking(address(token), address(pv));
        staking.addSupportedAgent(agentWarmup, AgentStaking.PerformanceTier.BRONZE);
        staking.addSupportedAgent(agentSmall, AgentStaking.PerformanceTier.BRONZE);
        staking.addSupportedAgent(agentLarge, AgentStaking.PerformanceTier.BRONZE);
        staking.addOracle(oracle);

        // Lift per-user rate limits so the fixture can accumulate stakes.
        staking.setMaxStakesPerDay(100);
        staking.setMaxStakesPerUser(500);
        staking.setStakeCooldown(0);

        // 44 distinct stakers, one stake each (2x MIN_STAKE so addToStake can
        // be exercised on any of them later).
        for (uint256 i = 0; i < 44; i++) {
            address staker = _staker(i);
            token.transfer(staker, 2 * MIN_STAKE);
            vm.prank(staker);
            token.approve(address(staking), type(uint256).max);
        }
    }

    /// Deterministic staker addresses -- makeAddr labels cannot be produced
    /// in a loop. The 0x3535xxxx range cannot collide with the
    /// keccak-derived makeAddr addresses or the test contract's own address.
    function _staker(uint256 i) internal pure returns (address) {
        return address(uint160(0x35350000 + i));
    }

    function _stakeOn(address agent_, uint256 stakerIdx) internal returns (uint256) {
        vm.prank(_staker(stakerIdx));
        return staking.stakeOnAgent(agent_, MIN_STAKE, 30 days, false);
    }

    function _measureUpdate(address agent_, uint256 accuracy, bool successful)
        internal
        returns (uint256 gasUsed)
    {
        vm.prank(oracle);
        uint256 gasBefore = gasleft();
        staking.updateAgentPerformance(agent_, accuracy, successful);
        gasUsed = gasBefore - gasleft();
    }

    function _tierOf(address agent_) internal view returns (AgentStaking.PerformanceTier) {
        (, , , , , , AgentStaking.PerformanceTier t,) = staking.getAgentMetrics(agent_);
        return t;
    }

    function _startTime(uint256 stakeId) internal view returns (uint256) {
        (,,,, uint256 startTime,,,,,,) = staking.getStake(stakeId);
        return startTime;
    }

    /// Mirrors the contract's reward math exactly:
    /// yearlyRewards = amount * apy / 10000; rewards = yearly * elapsed / 365d.
    function _expectedRewards(uint256 amount, uint256 apy, uint256 elapsed)
        internal
        pure
        returns (uint256)
    {
        uint256 yearlyRewards = (amount * apy) / 10000;
        return (yearlyRewards * elapsed) / 365 days;
    }

    /// The decisive pin: tier-change gas must be flat in the agent's active
    /// stake count, in both directions. Pre-fix the refresh loop made an
    /// upgrade cost ~35k gas per active stake (~1.4M for the 40-stake agent
    /// vs ~140k for the 4-stake one) and a downgrade ~18k per stake.
    function test_TierChangeGasFlatInActiveStakeCount() public {
        for (uint256 i = 0; i < 4; i++) {
            _stakeOn(agentSmall, i);
        }
        for (uint256 i = 0; i < 40; i++) {
            _stakeOn(agentLarge, 4 + i);
        }
        assertEq(staking.getAgentActiveStakes(agentSmall).length, 4);
        assertEq(staking.getAgentActiveStakes(agentLarge).length, 40);

        // Warm the oracle-reputation/auth storage slots so both measurements
        // see the same storage temperature (agentWarmup has no stakes, so its
        // own tier change is cheap either way).
        vm.prank(oracle);
        staking.updateAgentPerformance(agentWarmup, 100, true);

        // BRONZE -> DIAMOND on both agents (accuracy 100, 100% success ->
        // score 100 >= 95).
        uint256 gasSmallUp = _measureUpdate(agentSmall, 100, true);
        uint256 gasLargeUp = _measureUpdate(agentLarge, 100, true);
        assertEq(uint8(_tierOf(agentSmall)), uint8(AgentStaking.PerformanceTier.DIAMOND));
        assertEq(uint8(_tierOf(agentLarge)), uint8(AgentStaking.PerformanceTier.DIAMOND));
        assertLt(gasLargeUp, gasSmallUp + GAS_FLAT_DELTA, "upgrade gas grew with active stake count");

        // DIAMOND -> BRONZE: one more (accuracy 0, unsuccessful) update drops
        // the score to 50 < 70. The old loop ran on downgrades too.
        vm.warp(block.timestamp + 1 hours + 1);
        uint256 gasSmallDown = _measureUpdate(agentSmall, 0, false);
        uint256 gasLargeDown = _measureUpdate(agentLarge, 0, false);
        assertEq(uint8(_tierOf(agentSmall)), uint8(AgentStaking.PerformanceTier.BRONZE));
        assertEq(uint8(_tierOf(agentLarge)), uint8(AgentStaking.PerformanceTier.BRONZE));
        assertLt(gasLargeDown, gasSmallDown + GAS_FLAT_DELTA, "downgrade gas grew with active stake count");
    }

    /// Lazy reads must produce the same reward values the eager refresh did:
    /// the new tier's APY applies to the whole lastRewardTime window
    /// (retroactive -- identical to pre-#3535, where the loop rewrote
    /// currentAPY without touching lastRewardTime).
    function test_ActiveStakeReadsLiveTierAndAPY() public {
        uint256 id0 = _stakeOn(agentSmall, 0);
        uint256 id1 = _stakeOn(agentSmall, 1);

        uint256 bronzeApy = staking.calculateAPY(agentSmall, 30 days, AgentStaking.PerformanceTier.BRONZE);
        uint256 diamondApy = staking.calculateAPY(agentSmall, 30 days, AgentStaking.PerformanceTier.DIAMOND);
        assertGt(diamondApy, bronzeApy);

        // 10 days of accrual under BRONZE.
        vm.warp(block.timestamp + 10 days);
        uint256 start0 = _startTime(id0);
        assertEq(
            staking.calculateAccruedRewards(id0),
            _expectedRewards(MIN_STAKE, bronzeApy, block.timestamp - start0),
            "pre-change rewards must accrue at the BRONZE APY"
        );

        // BRONZE -> DIAMOND. No per-stake write may happen.
        vm.prank(oracle);
        staking.updateAgentPerformance(agentSmall, 100, true);

        // getStake reports the live tier/APY for the ACTIVE stake...
        (,,,,,,,, uint256 apyLive, AgentStaking.PerformanceTier tierLive,) = staking.getStake(id0);
        assertEq(uint8(tierLive), uint8(AgentStaking.PerformanceTier.DIAMOND));
        assertEq(apyLive, diamondApy);

        // ...while the stored snapshot is untouched -- direct evidence that
        // no eager per-stake refresh ran.
        (,,,,,,,,,, uint256 storedApy, AgentStaking.PerformanceTier storedTier,,) = staking.stakes(id0);
        assertEq(uint8(storedTier), uint8(AgentStaking.PerformanceTier.BRONZE));
        assertEq(storedApy, bronzeApy);

        // Rewards for the whole window -- including the 10 pre-change days --
        // price at the new APY (retroactive, same as the old eager refresh).
        vm.warp(block.timestamp + 21 days); // past the 30-day lock for unbond
        assertEq(
            staking.calculateAccruedRewards(id0),
            _expectedRewards(MIN_STAKE, diamondApy, block.timestamp - start0),
            "post-change rewards must accrue at the DIAMOND APY over the full window"
        );

        // The unbond path (_calculateRewards) accrues at the live APY too.
        vm.prank(_staker(1));
        staking.unbondStake(id1);
        assertEq(
            staking.calculateAccruedRewards(id1),
            _expectedRewards(MIN_STAKE, diamondApy, block.timestamp - _startTime(id1)),
            "unbond-time accrual must use the live DIAMOND APY"
        );

        // addToStake refreshes the stored snapshot to the live tier, keeping
        // the fields meaningful until the stake's next touch.
        vm.prank(_staker(0));
        staking.addToStake(id0, MIN_STAKE);
        (,,,,,,,,,, uint256 storedApy2, AgentStaking.PerformanceTier storedTier2,,) = staking.stakes(id0);
        assertEq(uint8(storedTier2), uint8(AgentStaking.PerformanceTier.DIAMOND));
        assertEq(storedApy2, diamondApy);
    }
}
