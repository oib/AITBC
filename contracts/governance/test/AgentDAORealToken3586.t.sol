// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AgentDAO.sol";
import "../src/AITBCGovernanceToken.sol";
import "@openzeppelin/contracts/governance/IGovernor.sol";
import "@openzeppelin/contracts/governance/TimelockController.sol";

/**
 * Pins issue #3586 — THE live defect: the Sepolia AgentDAO
 * (0xcdbF…738C) could not govern because AITBCGovernanceToken lacked the
 * IVotes read surface (getVotes/getPastVotes/getPastTotalSupply/clock/
 * CLOCK_MODE) and the Governor's delay/period/challenge fields were in
 * block units the token could never answer. Every propose/vote reverted.
 *
 * These tests wire the REAL AITBCGovernanceToken through the full OZ
 * Governor path — propose -> delay -> vote -> period -> queue -> timelock
 * execute -> bond refund — plus a staked-power quorum leg. If the IVotes
 * surface or the timestamp-clock conversion regresses, these fail.
 */
contract AgentDAORealToken3586Test is Test {
    AITBCGovernanceToken token;
    TimelockController timelock;
    AgentDAO dao;
    address deployer = address(this);

    uint256 constant TIMELOCK_DELAY = 100;

    function setUp() public {
        // Mints TOTAL_SUPPLY (1e9 GOV) to this contract — same as the
        // deploy script's deployer-mints-then-distributes flow.
        token = new AITBCGovernanceToken();
        address[] memory proposers = new address[](1);
        proposers[0] = address(this);
        address[] memory executors = new address[](1);
        executors[0] = address(0); // open executor — the deploy script's choice
        timelock = new TimelockController(TIMELOCK_DELAY, proposers, executors, address(this));
        dao = new AgentDAO(address(token), timelock);
        timelock.grantRole(timelock.PROPOSER_ROLE(), address(dao));
        // Age the mint checkpoint past clock()-1 for propose()'s read.
        vm.warp(block.timestamp + 10);
    }

    function _proposalArgs()
        internal
        pure
        returns (address[] memory t, uint256[] memory v, bytes[] memory c)
    {
        t = new address[](1);
        t[0] = address(0xBEEF); // EOA target — the timelock call always succeeds
        v = new uint256[](1);
        c = new bytes[](1);
        c[0] = "";
    }

    /// Full governance path on the REAL token — the exact calls that
    /// reverted on the live deployment.
    function test_RealTokenProposeVoteQueueExecute() public {
        // The IVotes surface the Governor stack reads.
        assertEq(token.clock(), uint48(block.timestamp));
        // solhint-disable-next-line func-name-mixedcase
        assertEq(token.CLOCK_MODE(), "mode=timestamp&from=default");
        assertEq(dao.clock(), uint48(block.timestamp));
        // solhint-disable-next-line func-name-mixedcase
        assertEq(dao.CLOCK_MODE(), "mode=timestamp&from=default");
        assertEq(dao.votingDelay(), 86_400);
        assertEq(dao.votingPeriod(), 604_800);
        assertGt(token.getVotes(deployer), 1000e18);

        (address[] memory t, uint256[] memory v, bytes[] memory c) = _proposalArgs();
        string memory desc = "real token governance";
        token.approve(address(dao), 2000e18);
        uint256 pid = dao.propose(t, v, c, desc, AgentDAO.ProposalType.PARAMETER_CHANGE);

        // proposals() getter: snapshotId is field index 4 of 14.
        (, , , , uint256 snapshotId, , , , , , , , , ) = dao.proposals(pid);
        // The snapshot view reads past power at the snapshot TIMESTAMP —
        // strictly before it, so the pre-bond mint checkpoint answers the
        // full supply.
        (uint256 snapTs,,,) = dao.votingSnapshots(snapshotId);
        assertEq(snapTs, block.timestamp);
        assertEq(dao.getVotingPower(deployer, snapshotId), token.TOTAL_SUPPLY());

        // Past the 86400s voting delay -> Active; vote counts capped power.
        vm.warp(block.timestamp + 90_000);
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Active));
        uint256 votes = dao.castVote(pid, 1);
        assertGt(votes, 0);
        // ~1e9 raw power capped at 5% of the 1e9 past total supply.
        (, uint256 forVotes, ) = dao.proposalVotes(pid);
        assertEq(forVotes, 50_000_000e18);

        // Past the 604800s period -> Succeeded (quorum 40M <= 50M for).
        vm.warp(block.timestamp + 620_000);
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Succeeded));

        // Queue through the guarded path, wait out the timelock delay,
        // execute — the full path that was dead on the live stack.
        dao.queue(t, v, c, keccak256(bytes(desc)));
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Queued));
        vm.warp(block.timestamp + TIMELOCK_DELAY + 1);
        uint256 balBefore = token.balanceOf(deployer);
        dao.execute(pid);
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Executed));
        // The 1000e18 proposal bond came back exactly once.
        assertEq(token.balanceOf(deployer), balBefore + 1000e18);
    }

    /// A staked voter's 2x power and the stake-adjusted past total supply
    /// feed quorum and the 5% cap — getPastTotalSupply must include the
    /// staked multiplier or the whole tally skews.
    function test_StakedPowerAndTotalSupplyFeedGovernor() public {
        address staker = address(0x57);
        // 100M GOV in, 90M staked under a 30-day lock -> live power
        // 10M balance + 90M*2 = 190M.
        token.transfer(staker, 100_000_000e18);
        vm.prank(staker);
        token.stake(90_000_000e18, 30 days);
        uint256 stakeTime = block.timestamp;

        // The IVotes surface agrees with the custom power views.
        assertEq(token.getVotes(staker), token.getVotingPower(staker));
        assertEq(token.getVotes(staker), 190_000_000e18);
        // Past total supply = TOTAL_SUPPLY + staked*(multiplier-1).
        assertEq(
            token.getPastTotalSupply(stakeTime + 1),
            token.TOTAL_SUPPLY() + 90_000_000e18
        );

        // Deployer proposes; the staker carries the only vote.
        (address[] memory t, uint256[] memory v, bytes[] memory c) = _proposalArgs();
        string memory desc = "staked power quorum";
        token.approve(address(dao), 2000e18);
        uint256 pid = dao.propose(t, v, c, desc, AgentDAO.ProposalType.PARAMETER_CHANGE);

        vm.warp(block.timestamp + 90_000); // Active
        vm.prank(staker);
        dao.castVote(pid, 1);

        // forVotes = min(190M raw, 5% of (1e9 + 90M) = 54.5M) = 54.5M.
        // quorum = 4% of the same = 43.6M -> Succeeded on one vote.
        (, uint256 forVotes, ) = dao.proposalVotes(pid);
        assertEq(forVotes, 54_500_000e18);

        vm.warp(block.timestamp + 620_000); // past the period
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Succeeded));
    }
}
