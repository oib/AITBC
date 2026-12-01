// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AgentDAO.sol";
import "./AgentDAO1117.t.sol";

/// #3592 pins: the inherited vote entrypoints that take params or a
/// signature (castVoteWithReasonAndParams, castVoteBySig,
/// castVoteWithReasonAndParamsBySig) called Governor._castVote directly,
/// skipping _voteGuards — challenged proposals still took votes and the
/// power floor did not apply. The inherited 4-arg propose also bypassed
/// the typed path entirely (no bond, no snapshot, unchallengeable).
contract AgentDAOInheritedBypass3592Test is Test {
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
        // #3586: timestamp clock — age checkpoints past clock()-1.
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
        pid = dao.propose(targets, values, calldatas, "bypass test", AgentDAO.ProposalType.PARAMETER_CHANGE);
        vm.stopPrank();
    }

    // Pin 1: the params entrypoint is not a bypass — a challenged
    // proposal refuses the vote exactly like castVote does.
    function test_ParamsVoteHonorsChallengeFreeze() public {
        uint256 pid = _propose();
        vm.startPrank(challenger);
        token.approve(address(dao), 1000e18);
        dao.challengeProposal(pid);
        vm.stopPrank();

        vm.warp(block.timestamp + 90_000); // Active, still inside challenge window
        vm.prank(voter);
        vm.expectRevert("Proposal challenged");
        dao.castVoteWithReasonAndParams(pid, 1, "sneaky", hex"");
    }

    // Pin 2: the params entrypoint still works on a live proposal — the
    // funnel guard does not break legitimate params votes.
    function test_ParamsVoteCountsOnLiveProposal() public {
        uint256 pid = _propose();
        vm.warp(block.timestamp + 90_000);
        vm.prank(voter);
        uint256 votes = dao.castVoteWithReasonAndParams(pid, 1, "yes", hex"0123");
        assertEq(votes, 4_000e18);
        (, uint256 forVotes, ) = dao.proposalVotes(pid);
        assertEq(forVotes, 4_000e18);
    }

    // Pin 3: the inherited 4-arg propose is closed — it used to create
    // bond-free, snapshot-less, unchallengeable proposals. The typed
    // 5-arg entrypoint is unaffected.
    function test_FourArgProposeReverts() public {
        address[] memory targets = new address[](1);
        targets[0] = address(this);
        uint256[] memory values = new uint256[](1);
        bytes[] memory calldatas = new bytes[](1);
        calldatas[0] = "";
        vm.prank(voter);
        vm.expectRevert("AgentDAO: use propose with ProposalType");
        dao.propose(targets, values, calldatas, "unguarded");

        // typed path still works
        _propose();
        assertEq(dao.proposalCount(), 1);
    }
}
