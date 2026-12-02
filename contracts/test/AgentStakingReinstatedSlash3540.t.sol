// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3540 pins: a stake reinstated by an approved appeal (SLASHED -> ACTIVE)
/// used to sit below slashProgress forever -- checkAndSlashAgent,
/// reportMaliciousAgent and continueSlashing never reached it again, even
/// after the staker topped it up. resolveSlashAppeal now re-appends the id
/// to agentStakes so the next slash round walks it.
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

    /// Headline: round 1 slashes both stakes; stake 0's appeal is approved
    /// (reinstated). Round 2 must slash it again -- unfixed the cursor is
    /// already past its index and it stays ACTIVE forever.
    function test_ReinstatedStakeSlashedByNextRound() public {
        uint256 idA = _stake(STAKE_AMOUNT);
        _stake(STAKE_AMOUNT);
        _makeSlashable();

        // Round 1: default 10% on both ACTIVE stakes.
        staking.checkAndSlashAgent(agent);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));

        // Appeal approved -> ACTIVE again.
        vm.prank(staker);
        staking.appealSlashing(idA, "not my fault");
        staking.resolveSlashAppeal(idA, true);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.ACTIVE));

        // Round 2 must reach the reinstated stake.
        staking.checkAndSlashAgent(agent);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));
        // 10% off the already-reduced remainder: 900 - 90 = 810.
        assertEq(_amount(idA), 810e18);
    }

    /// The topped-up amount is slashable too: addToStake after reinstatement
    /// raises the balance the next round confiscates from.
    function test_ReinstatedStakeTopUpSlashed() public {
        uint256 idA = _stake(STAKE_AMOUNT);
        _stake(STAKE_AMOUNT);
        _makeSlashable();

        staking.checkAndSlashAgent(agent);
        vm.prank(staker);
        staking.appealSlashing(idA, "appeal");
        staking.resolveSlashAppeal(idA, true);

        // Top up while ACTIVE.
        vm.prank(staker);
        staking.addToStake(idA, 500e18);
        assertEq(_amount(idA), 1400e18); // 900 remainder + 500

        staking.checkAndSlashAgent(agent);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));
        // 10% of 1400 = 140 confiscated.
        assertEq(_amount(idA), 1260e18);
    }

    /// Snapshot semantics hold: a round already open when the appeal is
    /// approved does not include the re-appended stake (it sits at index
    /// endIndex); the NEXT round does.
    function test_OpenRoundDoesNotReachReinstatedStake() public {
        staking.setMaxSlashBatch(1);
        uint256 idA = _stake(STAKE_AMOUNT);
        uint256 idB = _stake(STAKE_AMOUNT);
        _makeSlashable();

        // Round 1 opens with endIndex=2, batch=1: only index 0 (idA)
        // slashed; slashProgress=1, idB still queued.
        staking.checkAndSlashAgent(agent);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));
        assertEq(uint256(_status(idB)), uint256(AgentStaking.StakeStatus.ACTIVE));

        // Reinstate idA mid-round: re-appended at index 2 == endIndex, so
        // the open round's continueSlashing must not touch it.
        vm.prank(staker);
        staking.appealSlashing(idA, "appeal");
        staking.resolveSlashAppeal(idA, true);
        assertEq(staking.agentStakes(agent, 2), idA);

        // Finish the open round: idB slashed, idA untouched.
        staking.continueSlashing(agent);
        assertEq(uint256(_status(idB)), uint256(AgentStaking.StakeStatus.SLASHED));
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.ACTIVE));

        // Next round walks index 2 and slashes the reinstated stake.
        staking.checkAndSlashAgent(agent);
        assertEq(uint256(_status(idA)), uint256(AgentStaking.StakeStatus.SLASHED));
    }

    /// Guard: a rejected appeal does not re-append -- the history array
    /// keeps its length and the stake stays SLASHED.
    function test_RejectedAppealDoesNotReappend() public {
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
