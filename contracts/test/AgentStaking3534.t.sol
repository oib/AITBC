// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3534 pins: activeStakeIds is the GLOBAL active-stake list backing
/// getActiveStakes(). It was append-only on creation and linear-scan
/// swap-removed only by unbondStake, so (a) unbonding a stake late in the
/// array cost O(N) cold SLOADs -- enough to exceed block gas for a large
/// list -- and (b) slashed / withdrawn stakes were never removed, so
/// getActiveStakes() reported dead ids forever. The list is now kept in
/// sync by _addActiveStakeId / _removeActiveStakeId (O(1) swap-remove via
/// activeStakeIndex), mirroring the per-agent agentActiveStakes pattern.
contract AgentStaking3534Test is Test {
    AIToken token;
    AgentStaking staking;
    PerformanceVerifier pv;
    address agent = makeAddr("agent");
    address agent2 = makeAddr("agent2");
    address oracle = makeAddr("oracle");
    address stakerA = makeAddr("stakerA");
    address stakerB = makeAddr("stakerB");

    uint256 constant MIN_STAKE = 100e18;
    uint256 constant STAKE_AMOUNT = 1000e18;
    uint256 constant LOCK = 30 days;

    function setUp() public {
        token = new AIToken(40000e18); // to this contract; mint() has a 1-day cooldown
        vm.warp(block.timestamp + 2 days);
        pv = new PerformanceVerifier(address(0x11), address(0x12), address(0x13));
        staking = new AgentStaking(address(token), address(pv));
        staking.addSupportedAgent(agent, AgentStaking.PerformanceTier.BRONZE);
        staking.addSupportedAgent(agent2, AgentStaking.PerformanceTier.BRONZE);
        staking.addOracle(oracle);

        // Lift per-user rate limits so the fixture can accumulate the stake
        // history the bug feeds on.
        staking.setMaxStakesPerDay(100);
        staking.setMaxStakesPerUser(500);
        staking.setStakeCooldown(0);

        token.transfer(stakerA, 20000e18);
        token.transfer(stakerB, 20000e18);
        vm.startPrank(stakerA);
        token.approve(address(staking), type(uint256).max);
        vm.stopPrank();
        vm.startPrank(stakerB);
        token.approve(address(staking), type(uint256).max);
        vm.stopPrank();
    }

    function _stake(address staker, address ag, uint256 amount) internal returns (uint256) {
        vm.prank(staker);
        return staking.stakeOnAgent(ag, amount, LOCK, false);
    }

    function _contains(uint256[] memory arr, uint256 id) internal pure returns (bool) {
        for (uint256 i = 0; i < arr.length; i++) {
            if (arr[i] == id) return true;
        }
        return false;
    }

    function _count(uint256[] memory arr, uint256 id) internal pure returns (uint256) {
        uint256 n;
        for (uint256 i = 0; i < arr.length; i++) {
            if (arr[i] == id) n++;
        }
        return n;
    }

    function _status(uint256 id) internal view returns (AgentStaking.StakeStatus) {
        (,,,,,,, AgentStaking.StakeStatus s,,,,,,) = staking.stakes(id);
        return s;
    }

    /// Unbond gas must be flat in the stake's position inside activeStakeIds.
    /// Pre-fix, _removeFromActiveStakes scanned the array linearly: the
    /// last-created id sits at the tail and pays ~N cold SLOADs while the
    /// first-created id is found immediately. With N=64 the pre-fix delta is
    /// ~63 x 2100 ~= 130k gas; the O(1) index removal keeps it near zero.
    /// vm.cool forces every storage slot cold so the scan cost is measured
    /// deterministically instead of depending on prior warmth.
    function test_UnbondGasFlatInActiveListPosition() public {
        uint256 n = 64;
        uint256[] memory ids = new uint256[](n);
        for (uint256 i = 0; i < n; i++) {
            ids[i] = _stake(stakerA, agent, MIN_STAKE);
        }
        assertEq(staking.getActiveStakes().length, n);

        // Past lock + unbonding so unbondStake is callable.
        vm.warp(block.timestamp + LOCK + staking.unbondingPeriod() + 1);

        uint256 lastId = ids[n - 1]; // tail of activeStakeIds
        uint256 firstId = ids[0]; // head of activeStakeIds

        vm.startPrank(stakerA);

        vm.cool(address(staking));
        uint256 g = gasleft();
        staking.unbondStake(lastId);
        uint256 gasLast = g - gasleft();

        vm.cool(address(staking));
        g = gasleft();
        staking.unbondStake(firstId);
        uint256 gasFirst = g - gasleft();

        vm.stopPrank();

        uint256 diff = gasLast > gasFirst ? gasLast - gasFirst : gasFirst - gasLast;
        assertLt(diff, 50_000, "unbond gas grew with position in activeStakeIds");
    }

    /// slashStake, checkAndSlashAgent and the continueSlashing batch
    /// continuation all funnel through _applySlash: a slashed stake must
    /// leave the GLOBAL active list, and withdrawSlashedStake must not
    /// leave a dead id behind either.
    function test_SlashedStakeLeavesGlobalActiveList() public {
        uint256 idA = _stake(stakerA, agent, STAKE_AMOUNT);
        uint256 idB = _stake(stakerB, agent, STAKE_AMOUNT);
        uint256 idC = _stake(stakerA, agent2, STAKE_AMOUNT);
        uint256 idD = _stake(stakerB, agent2, STAKE_AMOUNT);
        assertEq(staking.getActiveStakes().length, 4);

        // Owner slash on idA -> SLASHED, out of the global list.
        vm.prank(address(this));
        staking.slashStake(idA, 10, "test");
        uint256[] memory active = staking.getActiveStakes();
        assertEq(active.length, 3);
        assertFalse(_contains(active, idA));
        assertTrue(_contains(active, idB));
        assertTrue(_contains(active, idC));
        assertTrue(_contains(active, idD));

        // Withdrawing the slashed remainder keeps it out (COMPLETED).
        vm.warp(block.timestamp + staking.unbondingPeriod() + 1);
        vm.prank(stakerA);
        staking.withdrawSlashedStake(idA);
        active = staking.getActiveStakes();
        assertEq(active.length, 3);
        assertFalse(_contains(active, idA));

        // Batch path on agent2. #3541: checkAndSlashAgent refuses agents
        // with zero performance submissions, so give agent2 one
        // low-accuracy submission first -- averageAccuracy 10 <
        // defaultMinAccuracy 50 keeps the slash decision identical.
        // maxSlashBatch=1 forces the round across two calls:
        // checkAndSlashAgent opens it and slashes one stake,
        // continueSlashing finishes the second -- both via _applySlash.
        staking.setMaxSlashBatch(1);
        vm.prank(oracle);
        staking.updateAgentPerformance(agent2, 10, false);
        vm.prank(address(this));
        staking.checkAndSlashAgent(agent2);
        // First batch slashed idC (agentStakes order) only; idD is still
        // ACTIVE and must remain listed.
        active = staking.getActiveStakes();
        assertEq(active.length, 2);
        assertTrue(_contains(active, idB));
        assertTrue(_contains(active, idD));
        assertFalse(_contains(active, idC));

        staking.continueSlashing(agent2);
        active = staking.getActiveStakes();
        assertEq(active.length, 1);
        assertTrue(_contains(active, idB));
        assertEq(uint256(_status(idC)), uint256(AgentStaking.StakeStatus.SLASHED));
        assertEq(uint256(_status(idD)), uint256(AgentStaking.StakeStatus.SLASHED));
    }

    /// The normal exit path: unbondStake removes at UNBONDING time and
    /// _settleStakeExit (completeUnbonding) is idempotent on the global list.
    /// Regression guard for the refactor -- the pre-fix linear scan already
    /// removed here, so this pin passes on both revisions.
    function test_UnbondAndCompleteLeaveGlobalActiveList() public {
        uint256 idA = _stake(stakerA, agent, STAKE_AMOUNT);
        uint256 idB = _stake(stakerB, agent, STAKE_AMOUNT);
        assertEq(staking.getActiveStakes().length, 2);

        vm.warp(block.timestamp + LOCK + staking.unbondingPeriod() + 1);

        vm.prank(stakerA);
        staking.unbondStake(idA);
        uint256[] memory active = staking.getActiveStakes();
        assertEq(active.length, 1);
        assertFalse(_contains(active, idA));
        assertTrue(_contains(active, idB));

        vm.prank(stakerA);
        staking.completeUnbonding(idA);
        active = staking.getActiveStakes();
        assertEq(active.length, 1);
        assertFalse(_contains(active, idA));
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.COMPLETED));

        // The surviving stake still unbonds cleanly.
        vm.prank(stakerB);
        staking.unbondStake(idB);
        assertEq(staking.getActiveStakes().length, 0);
    }

    /// An approved appeal refunds the escrowed share but does NOT flip
    /// SLASHED -> ACTIVE (#3532 R1 ruling): the stake stays out of the
    /// global active list and is never re-added.
    function test_SlashAppealDoesNotReadd() public {
        uint256 idA = _stake(stakerA, agent, STAKE_AMOUNT);
        uint256 idB = _stake(stakerB, agent, STAKE_AMOUNT);

        vm.prank(address(this));
        staking.slashStake(idA, 10, "test");
        assertEq(staking.getActiveStakes().length, 1); // idB only

        vm.prank(stakerA);
        staking.appealSlashing(idA, "not my fault");
        vm.prank(address(this));
        staking.resolveSlashAppeal(idA, true);

        uint256[] memory active = staking.getActiveStakes();
        assertEq(active.length, 1);
        assertFalse(_contains(active, idA));
        assertTrue(_contains(active, idB));
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));
    }

    /// End-to-end: after a mixed stake / unbond / slash / withdraw / appeal /
    /// batch-slash sequence, getActiveStakes() contains exactly the stakes
    /// whose status is ACTIVE -- cross-checked against every stake record.
    function test_GetActiveStakesMatchesActiveStatuses() public {
        uint256 idA = _stake(stakerA, agent, STAKE_AMOUNT);   // -> COMPLETED via unbond
        uint256 idB = _stake(stakerB, agent, STAKE_AMOUNT);   // -> COMPLETED via slash+withdraw
        uint256 idC = _stake(stakerA, agent, STAKE_AMOUNT);   // -> SLASHED then appeal-approved -> ACTIVE
        uint256 idD = _stake(stakerB, agent, STAKE_AMOUNT);   // -> stays ACTIVE
        uint256 idE = _stake(stakerA, agent2, STAKE_AMOUNT);  // -> SLASHED via checkAndSlashAgent

        // idA: normal unbond + complete.
        vm.warp(block.timestamp + LOCK + staking.unbondingPeriod() + 1);
        vm.prank(stakerA);
        staking.unbondStake(idA);
        vm.prank(stakerA);
        staking.completeUnbonding(idA);

        // idB: slashed, then remainder withdrawn.
        vm.prank(address(this));
        staking.slashStake(idB, 10, "test");
        vm.warp(block.timestamp + staking.unbondingPeriod() + 1);
        vm.prank(stakerB);
        staking.withdrawSlashedStake(idB);

        // idC: slashed then appeal-approved -- refunded but stays SLASHED
        // (#3532 R1: restitution, not resurrection).
        vm.prank(address(this));
        staking.slashStake(idC, 10, "test");
        vm.prank(stakerA);
        staking.appealSlashing(idC, "appeal");
        vm.prank(address(this));
        staking.resolveSlashAppeal(idC, true);

        // idE: batch-slash path on agent2; left SLASHED. Same #3541
        // submission prerequisite as above.
        vm.prank(oracle);
        staking.updateAgentPerformance(agent2, 10, false);
        vm.prank(address(this));
        staking.checkAndSlashAgent(agent2);

        // Expected survivor: idD only -- idC stays SLASHED after the
        // approved appeal (#3532 R1).
        uint256[] memory active = staking.getActiveStakes();
        assertEq(active.length, 1);
        assertFalse(_contains(active, idC));
        assertTrue(_contains(active, idD));
        assertFalse(_contains(active, idA));
        assertFalse(_contains(active, idB));
        assertFalse(_contains(active, idE));

        // Cross-check against ground truth: count genuinely ACTIVE stakes
        // and verify every listed id really is ACTIVE.
        uint256 activeCount;
        for (uint256 id = 0; id < staking.stakeCounter(); id++) {
            if (_status(id) == AgentStaking.StakeStatus.ACTIVE) activeCount++;
        }
        assertEq(activeCount, 1);
        assertEq(active.length, activeCount);
        for (uint256 i = 0; i < active.length; i++) {
            assertEq(uint256(_status(active[i])), uint256(AgentStaking.StakeStatus.ACTIVE));
        }
    }
}
