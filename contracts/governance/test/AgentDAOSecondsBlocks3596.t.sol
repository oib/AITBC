// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AgentDAO.sol";
import "./AgentDAO1117.t.sol";
import "@openzeppelin/contracts/governance/IGovernor.sol";

/// #3596 pins, carried forward to the #3586 timestamp clock: the Governor
/// delay/period are now SECONDS (86400 / 604800 ≈ 1d / 7d — the same
/// wall-clock the block-height values targeted), and challengeEnd is a
/// TIMESTAMP deadline = snapshot.timestamp + delay + challenge window
/// that overlaps the voting period. Time travel uses vm.warp.
contract AgentDAOSecondsBlocks3596Test is Test {
    MockVotesToken token;
    TimelockController timelock;
    AgentDAO dao;
    address voter = address(0x11);
    address challenger = address(0x33);

    function setUp() public {
        token = new MockVotesToken();
        address[] memory proposers = new address[](1);
        proposers[0] = address(this);
        address[] memory executors = new address[](1);
        executors[0] = address(0);
        timelock = new TimelockController(0, proposers, executors, address(this));
        dao = new AgentDAO(address(token), timelock);
        timelock.grantRole(timelock.PROPOSER_ROLE(), address(dao));

        token.mint(voter, 4_000e18);
        token.mint(challenger, 2_000e18);
        token.mint(address(0x99), 96_000e18);
        // #3586: timestamp clock — checkpoints must be strictly before
        // clock()-1 when propose() runs its threshold read.
        vm.warp(block.timestamp + 10);
    }

    function _propose() internal returns (uint256 pid) {
        address[] memory targets = new address[](1);
        targets[0] = address(this);
        uint256[] memory values = new uint256[](1);
        bytes[] memory calldatas = new bytes[](1);
        calldatas[0] = "";
        vm.startPrank(voter);
        token.approve(address(dao), 1000e18);
        pid = dao.propose(targets, values, calldatas, "seconds test", AgentDAO.ProposalType.PARAMETER_CHANGE);
        vm.stopPrank();
    }

    /// proposals() getter: challengeEnd is field 9 of 14.
    function _challengeEnd(uint256 pid) internal view returns (uint256) {
        (, , , , , , , , uint256 challengeEnd, , , , , ) = dao.proposals(pid);
        return challengeEnd;
    }

    // Pin 1: voting opens after ~86400 SECONDS, not ~86400 blocks — the
    // delay is wall-clock on the token's timestamp clock.
    function test_VotingOpensAfterTimestampDelay() public {
        uint256 pid = _propose();
        vm.warp(block.timestamp + 80_000);
        assertTrue(uint256(dao.state(pid)) < uint256(IGovernor.ProposalState.Active));
        vm.warp(block.timestamp + 10_000); // +90000 total: past 86400 delay
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Active));
    }

    // Pin 2: challengeEnd derives from the snapshot TIMESTAMP — voting
    // delay (86400) + challenge window (172800) past snapshot.timestamp.
    function test_ChallengeEndDerivesFromSnapshot() public {
        uint256 before = block.timestamp;
        uint256 pid = _propose();
        // createVotingSnapshot stores block.timestamp in the same tx.
        assertEq(_challengeEnd(pid), before + 86400 + 172_800);
    }

    // Pin 3: the challenge window overlaps voting — a challenge freezes
    // votes while voting is Active, and the window closes while voting
    // is still running (before the 604800s period ends).
    function test_ChallengeWindowOverlapsVoting() public {
        uint256 pid = _propose();
        vm.startPrank(challenger);
        token.approve(address(dao), 1000e18);
        dao.challengeProposal(pid);
        vm.stopPrank();

        // +90000: past the 86400s delay (Active), inside the +259200s
        // challengeEnd window.
        vm.warp(block.timestamp + 90_000);
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Active));
        vm.prank(voter);
        vm.expectRevert("Proposal challenged");
        dao.castVote(pid, 1);

        // challengeEnd = ~snapshot+259200 while voting runs to
        // ~snapshot+691200 — +300000 total is past the window, still Active.
        vm.warp(block.timestamp + 220_000); // ~+310000 total: past challengeEnd
        vm.prank(voter);
        dao.castVote(pid, 1); // no longer frozen
    }

    // Pin 4: challenges are only possible inside the window — after
    // challengeEnd (still mid-voting) challengeProposal reverts.
    function test_ChallengeRejectedAfterWindowEvenWhileVoting() public {
        uint256 pid = _propose();
        // +300000: past challengeEnd (+259200), inside the period
        // (+691200) — still Active.
        vm.warp(block.timestamp + 300_000);
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Active));
        vm.startPrank(challenger);
        token.approve(address(dao), 1000e18);
        vm.expectRevert("Challenge period ended");
        dao.challengeProposal(pid);
        vm.stopPrank();
    }

    // Pin 5 (#3586): the Governor clock follows the token — CLOCK_MODE is
    // the timestamp mode the token advertises, and votingDelay/
    // votingPeriod are the second-valued constants.
    function test_GovernorClockIsTimestamp() public {
        assertEq(token.clock(), uint48(block.timestamp));
        assertEq(token.CLOCK_MODE(), "mode=timestamp&from=default");
        assertEq(dao.clock(), uint48(block.timestamp));
        assertEq(dao.CLOCK_MODE(), "mode=timestamp&from=default");
        assertEq(dao.votingDelay(), 86_400);
        assertEq(dao.votingPeriod(), 604_800);
    }
}
