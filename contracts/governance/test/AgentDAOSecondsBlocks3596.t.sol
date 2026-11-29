// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AgentDAO.sol";
import "./AgentDAO1117.t.sol";
import "@openzeppelin/contracts/governance/IGovernor.sol";

/// #3596 pins: VOTING_DELAY/VOTING_PERIOD were seconds read as block counts
/// (~12d / ~84d at ~12s blocks) and the 2-day wall-clock challenge window
/// always expired before voting opened. Delay/period are now block heights
/// (7200/50400) and challengeEnd is a block height derived from the voting
/// snapshot that overlaps the voting period.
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
        vm.roll(block.number + 1);
    }

    function _propose() internal returns (uint256 pid) {
        address[] memory targets = new address[](1);
        targets[0] = address(this);
        uint256[] memory values = new uint256[](1);
        bytes[] memory calldatas = new bytes[](1);
        calldatas[0] = "";
        vm.startPrank(voter);
        token.approve(address(dao), 1000e18);
        pid = dao.propose(targets, values, calldatas, "blocks test", AgentDAO.ProposalType.PARAMETER_CHANGE);
        vm.stopPrank();
    }

    /// proposals() getter: challengeEnd is field 9 of 14.
    function _challengeEnd(uint256 pid) internal view returns (uint256) {
        (, , , , , , , , uint256 challengeEnd, , , , , ) = dao.proposals(pid);
        return challengeEnd;
    }

    // Pin 1: voting opens after ~7200 blocks, not ~86400 — the old
    // seconds-as-blocks delay made proposals Pending for ~12 days.
    function test_VotingOpensAfterBlockDelay() public {
        uint256 pid = _propose();
        vm.roll(block.number + 7000);
        assertTrue(uint256(dao.state(pid)) < uint256(IGovernor.ProposalState.Active));
        vm.roll(block.number + 1000); // +8000 total: past 7200 delay
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Active));
    }

    // Pin 2: challengeEnd derives from the snapshot block — voting delay
    // (7200) + challenge window (14400) past snapshot.blockNumber.
    function test_ChallengeEndDerivesFromSnapshot() public {
        uint256 before = block.number;
        uint256 pid = _propose();
        // createVotingSnapshot stores block.number - 1.
        assertEq(_challengeEnd(pid), before - 1 + 7200 + 14400);
    }

    // Pin 3: the challenge window overlaps voting — a challenge freezes
    // votes while voting is Active, and the window closes while voting
    // is still running (before the 50400-block period ends).
    function test_ChallengeWindowOverlapsVoting() public {
        uint256 pid = _propose();
        vm.startPrank(challenger);
        token.approve(address(dao), 1000e18);
        dao.challengeProposal(pid);
        vm.stopPrank();

        vm.roll(block.number + 8000); // voting Active, window open
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Active));
        vm.prank(voter);
        vm.expectRevert("Proposal challenged");
        dao.castVote(pid, 1);

        // Window ends at ~snapshot+21600 while voting runs to ~+57600.
        vm.roll(block.number + 14000); // ~+22000 total: past challengeEnd
        vm.prank(voter);
        dao.castVote(pid, 1); // no longer frozen
    }

    // Pin 4: challenges are only possible inside the window — after
    // challengeEnd (still mid-voting) challengeProposal reverts.
    function test_ChallengeRejectedAfterWindowEvenWhileVoting() public {
        uint256 pid = _propose();
        vm.roll(block.number + 22000); // past challengeEnd, inside period
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Active));
        vm.startPrank(challenger);
        token.approve(address(dao), 1000e18);
        vm.expectRevert("Challenge period ended");
        dao.challengeProposal(pid);
        vm.stopPrank();
    }
}
