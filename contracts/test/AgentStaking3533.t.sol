// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/AIToken.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3533 pins: AgentStaking inherited Pausable and exposed pause()/unpause()
/// but no function carried whenNotPaused -- pause() was a complete no-op and
/// staking, slashing, reward distribution and oracle updates all kept running
/// while "paused". The fix gates the value-moving / accounting entry points
/// (stakeOnAgent, addToStake, distributeAgentEarnings, slashStake,
/// checkAndSlashAgent, continueSlashing, reportMaliciousAgent,
/// updateAgentPerformance, updateAgentPerformanceWithSignature) while leaving
/// every exit and owner recourse open -- unbondStake, completeUnbonding,
/// withdrawSlashedStake, claimPoolRewards, appealSlashing and
/// resolveSlashAppeal must never freeze, the same rule StakingPoolFactory
/// applied in #3538. Owner config setters stay ungated on purpose.
contract AgentStaking3533Test is Test {
    AIToken token;
    AgentStaking staking;
    PerformanceVerifier pv;
    address agent = makeAddr("agent");
    address agent2 = makeAddr("agent2");
    // The oracle needs a known key: updateAgentPerformanceWithSignature is
    // EIP-712 signed and the pin exercises it with a real signature.
    uint256 oraclePk = 0xA11CE;
    address oracle;
    address stakerA = makeAddr("stakerA");
    address stakerB = makeAddr("stakerB");
    address distributor = makeAddr("distributor");

    uint256 constant MIN_STAKE = 100e18;

    function setUp() public {
        oracle = vm.addr(oraclePk);
        token = new AIToken(80000e18); // to this contract; mint() has a 1-day cooldown
        vm.warp(block.timestamp + 2 days);
        pv = new PerformanceVerifier(address(0x11), address(0x12), address(0x13));
        staking = new AgentStaking(address(token), address(pv));
        staking.addSupportedAgent(agent, AgentStaking.PerformanceTier.BRONZE);
        staking.addOracle(oracle);

        // Lift per-user rate limits so fixtures can stack stakes freely.
        staking.setMaxStakesPerDay(100);
        staking.setMaxStakesPerUser(500);
        staking.setStakeCooldown(0);

        token.transfer(stakerA, 20000e18);
        token.transfer(stakerB, 20000e18);
        token.transfer(distributor, 20000e18);
        vm.prank(stakerA);
        token.approve(address(staking), type(uint256).max);
        vm.prank(stakerB);
        token.approve(address(staking), type(uint256).max);
        vm.prank(distributor);
        token.approve(address(staking), type(uint256).max);
    }

    function _stakeOn(address agentWallet, address staker) internal returns (uint256) {
        vm.prank(staker);
        return staking.stakeOnAgent(agentWallet, MIN_STAKE, 30 days, false);
    }

    function _stake(address staker) internal returns (uint256) {
        return _stakeOn(agent, staker);
    }

    /// EIP-712 PerformanceUpdate signature matching PERFORMANCE_UPDATE_TYPEHASH
    /// and EIP712("AgentStaking", "1") in AgentStaking.sol.
    function _signPerfUpdate(
        address agentWallet,
        uint256 accuracy,
        bool successful,
        uint256 timestamp,
        uint256 nonce
    ) internal view returns (bytes memory) {
        bytes32 domainSeparator = keccak256(abi.encode(
            keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
            keccak256("AgentStaking"),
            keccak256("1"),
            block.chainid,
            address(staking)
        ));
        bytes32 structHash = keccak256(abi.encode(
            keccak256("PerformanceUpdate(address agentWallet,uint256 accuracy,bool successful,uint256 timestamp,uint256 nonce)"),
            agentWallet,
            accuracy,
            successful,
            timestamp,
            nonce
        ));
        bytes32 digest = keccak256(abi.encodePacked("\x19\x01", domainSeparator, structHash));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(oraclePk, digest);
        return abi.encodePacked(r, s, v);
    }

    // ---------------- gated entry points revert while paused ----------------

    function test_Paused_StakeOnAgentReverts() public {
        staking.pause();
        vm.prank(stakerA);
        vm.expectRevert("Pausable: paused");
        staking.stakeOnAgent(agent, MIN_STAKE, 30 days, false);
    }

    function test_Paused_AddToStakeReverts() public {
        uint256 id = _stake(stakerA);
        staking.pause();
        vm.prank(stakerA);
        vm.expectRevert("Pausable: paused");
        staking.addToStake(id, MIN_STAKE);
    }

    function test_Paused_DistributeAgentEarningsReverts() public {
        _stake(stakerA); // pool.totalStaked > 0 so only the pause check can fail
        staking.pause();
        vm.prank(distributor);
        vm.expectRevert("Pausable: paused");
        staking.distributeAgentEarnings(agent, 10e18);
    }

    function test_Paused_SlashStakeReverts() public {
        uint256 id = _stake(stakerA);
        staking.pause();
        vm.expectRevert("Pausable: paused");
        staking.slashStake(id, 10, "manual");
    }

    function test_Paused_CheckAndSlashAgentReverts() public {
        _stake(stakerA); // fresh agent: averageAccuracy 0 < defaultMinAccuracy
        staking.pause();
        vm.expectRevert("Pausable: paused");
        staking.checkAndSlashAgent(agent);
    }

    function test_Paused_ContinueSlashingReverts() public {
        _stake(stakerA);
        _stake(stakerB);
        // Open a slash round that cannot finish in one call, so
        // continueSlashing would succeed while paused on pre-fix code.
        staking.setMaxSlashBatch(1);
        // #3541: checkAndSlashAgent requires at least one performance
        // submission -- give the agent a low-accuracy one so the slash round
        // can open at all (same pattern as the reportMalicious pin).
        vm.prank(oracle);
        staking.updateAgentPerformance(agent, 10, false);
        staking.checkAndSlashAgent(agent); // slashes 1 of 2 stakes
        staking.pause();
        vm.expectRevert("Pausable: paused");
        staking.continueSlashing(agent);
    }

    function test_Paused_ReportMaliciousAgentReverts() public {
        _stake(stakerA);
        // One low-accuracy submission: totalSubmissions > 0 and
        // averageAccuracy 10 < defaultMinAccuracy, so the report would slash
        // on pre-fix code.
        vm.prank(oracle);
        staking.updateAgentPerformance(agent, 10, false);
        staking.pause();
        vm.prank(oracle);
        vm.expectRevert("Pausable: paused");
        staking.reportMaliciousAgent(agent, "fake evidence");
    }

    function test_Paused_UpdateAgentPerformanceReverts() public {
        staking.pause();
        vm.prank(oracle);
        vm.expectRevert("Pausable: paused");
        staking.updateAgentPerformance(agent, 90, true);
    }

    function test_Paused_UpdateAgentPerformanceWithSignatureReverts() public {
        uint256 ts = block.timestamp;
        bytes memory sig = _signPerfUpdate(agent, 90, true, ts, 0);
        staking.pause();
        vm.prank(oracle);
        vm.expectRevert("Pausable: paused");
        staking.updateAgentPerformanceWithSignature(agent, 90, true, ts, 0, sig);
    }

    // ------------- exits and owner recourse never freeze --------------------

    /// Every withdrawal/recourse path must keep working while paused: pause
    /// halts new exposure and accounting writes, never user exits (#3538 rule).
    function test_Paused_AllExitsStillWork() public {
        uint256 idUnbond = _stake(stakerA);        // stake 0 -> unbond + complete
        uint256 idSlashWithdraw = _stake(stakerB); // stake 1 -> withdrawSlashedStake
        uint256 idAppeal = _stake(stakerA);        // stake 2 -> appeal + resolve
        _stake(stakerB);                           // stake 3 -> extra pool share

        // Fund the pool BEFORE pausing so claimPoolRewards has accrual to pay.
        vm.prank(distributor);
        staking.distributeAgentEarnings(agent, 10e18);

        // Slash two stakes pre-pause (owner path, unpaused).
        staking.slashStake(idSlashWithdraw, 10, "slash-withdraw");
        staking.slashStake(idAppeal, 10, "slash-appeal");

        staking.pause();

        // claimPoolRewards pays the caller's pool entitlement while paused.
        uint256 balA = token.balanceOf(stakerA);
        vm.prank(stakerA);
        staking.claimPoolRewards(agent);
        assertGt(token.balanceOf(stakerA), balA, "claimPoolRewards must pay while paused");

        // appealSlashing + resolveSlashAppeal (owner recourse) while paused,
        // inside the 3-day appeal window measured from slashedAt.
        vm.prank(stakerA);
        staking.appealSlashing(idAppeal, "not fair");
        staking.resolveSlashAppeal(idAppeal, true); // approves -> refund, stays SLASHED (R1)

        // Past every lock (30d) and unbonding (7d) window, still paused.
        vm.warp(block.timestamp + 40 days);

        // unbondStake + completeUnbonding return principal while paused.
        vm.prank(stakerA);
        staking.unbondStake(idUnbond);
        uint256 balA2 = token.balanceOf(stakerA);
        vm.prank(stakerA);
        staking.completeUnbonding(idUnbond);
        assertEq(token.balanceOf(stakerA), balA2 + MIN_STAKE, "principal must exit while paused");

        // withdrawSlashedStake pays the un-slashed remainder while paused.
        uint256 balB = token.balanceOf(stakerB);
        vm.prank(stakerB);
        staking.withdrawSlashedStake(idSlashWithdraw);
        assertEq(token.balanceOf(stakerB), balB + 90e18, "slash remainder must exit while paused");
    }

    /// Owner config/admin setters are deliberately NOT gated (#3533): pause
    /// freezes user flows and accounting, not the owner's ability to manage
    /// the contract -- including oracle bookkeeping, which stays consistent
    /// with the ungated removeOracle.
    function test_Paused_OwnerAdminStillWorks() public {
        staking.pause();

        staking.addSupportedAgent(agent2, AgentStaking.PerformanceTier.GOLD);
        staking.removeSupportedAgent(agent2);
        staking.updateConfiguration(600, 2500, 200);
        staking.setSlashingConditions(agent, 60, 3, 20);
        staking.setMaxSlashBatch(50);
        staking.setMaxStakesPerDay(50);
        staking.setMaxStakesPerUser(100);
        staking.setStakeCooldown(1 minutes);
        staking.setPerformanceUpdateDelay(2 hours);
        staking.setOracleRotationPeriod(60 days);
        address oracle2 = makeAddr("oracle2");
        staking.addOracle(oracle2);
        staking.removeOracle(oracle2);
        staking.reportDisputedOracle(oracle, "disputed while paused");

        assertTrue(staking.paused(), "pause must persist");
        assertEq(staking.maxStakesPerDay(), 50);
        assertEq(staking.maxStakeAmount(), 100000e18, "sanity: config getters live");
    }

    // ---------------- gated functions work again after unpause ----------------

    function test_Unpaused_GatedFunctionsWorkAgain() public {
        staking.pause();
        staking.unpause();
        assertFalse(staking.paused());

        // stakeOnAgent + addToStake.
        uint256 id = _stake(stakerA);
        assertEq(id, 0);
        vm.prank(stakerA);
        staking.addToStake(id, MIN_STAKE);

        // Oracle updates (both paths).
        vm.prank(oracle);
        staking.updateAgentPerformance(agent, 90, true);
        vm.warp(block.timestamp + 2 hours); // performanceUpdateDelay is 1h
        uint256 ts = block.timestamp;
        bytes memory sig = _signPerfUpdate(agent, 95, true, ts, 0);
        vm.prank(oracle);
        staking.updateAgentPerformanceWithSignature(agent, 95, true, ts, 0, sig);

        // distributeAgentEarnings + slashStake.
        vm.prank(distributor);
        staking.distributeAgentEarnings(agent, 10e18);
        staking.slashStake(id, 10, "manual");

        // checkAndSlashAgent + continueSlashing on a fresh low-accuracy agent
        // with batch=1 so an open round remains for the permissionless finish.
        staking.addSupportedAgent(agent2, AgentStaking.PerformanceTier.BRONZE);
        _stakeOn(agent2, stakerA);
        _stakeOn(agent2, stakerB);
        staking.setMaxSlashBatch(1);
        vm.prank(oracle);
        staking.updateAgentPerformance(agent2, 10, false);
        staking.checkAndSlashAgent(agent2); // slashes 1 of 2
        uint256 slashed = staking.continueSlashing(agent2);
        assertGt(slashed, 0, "continueSlashing must finish the open round");

        // reportMaliciousAgent is reachable again too (agent2 still has an
        // open round and low accuracy; with no ACTIVE stakes left it is a
        // no-op success rather than a revert).
        vm.prank(oracle);
        staking.reportMaliciousAgent(agent2, "post-unpause");
    }
}
