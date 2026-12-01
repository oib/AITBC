// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "@openzeppelin/contracts/governance/TimelockController.sol";
import "./AgentDAO1117.t.sol";

/// #3601 pins: the 3-of-N multi-sig was a single-key gate — the owner EOA
/// added/removed signers at will, removed signers' approvals kept
/// counting, and any signer could overflow-revert an agent's vote via
/// unbounded reputation.
contract AgentDAOMultiSig3601Test is Test {
    MockVotesToken token;
    TimelockController timelock;
    AgentDAO dao;
    address voter = address(0x11);
    address s1 = address(0xA1);
    address s2 = address(0xA2);
    address s3 = address(0xA3);
    address agent = makeAddr("agent");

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
        token.mint(address(0x99), 96_000e18);
        // #3586: timestamp clock — age checkpoints past clock()-1.
        vm.warp(block.timestamp + 10);
    }

    function _addSigner(address s) internal {
        // Works on both fixed (timelock owner) and unfixed (deployer
        // owner) code so the count assertions stay discriminating.
        vm.prank(address(timelock));
        (bool ok,) = address(dao).call(abi.encodeCall(dao.addMultiSigSigner, (s)));
        if (!ok) {
            vm.prank(address(this));
            dao.addMultiSigSigner(s);
        }
    }

    function _emergencyProposal() internal returns (uint256 pid) {
        address[] memory targets = new address[](1);
        targets[0] = address(this);
        uint256[] memory values = new uint256[](1);
        bytes[] memory calldatas = new bytes[](1);
        calldatas[0] = "";
        vm.startPrank(voter);
        token.approve(address(dao), 1000e18);
        pid = dao.propose(targets, values, calldatas, "ms", AgentDAO.ProposalType.EMERGENCY_ACTION);
        vm.stopPrank();
    }

    /// Headline 1: ownership sits with the timelock — the deployer EOA can
    /// no longer add or remove signers directly.
    function test_OwnerIsTimelockSignerAdminGated() public {
        assertEq(dao.owner(), address(timelock));
        vm.prank(address(this));
        vm.expectRevert(); // OwnableUnauthorizedAccount (OZ custom error)
        dao.addMultiSigSigner(s1);
        assertFalse(dao.multiSigSigners(s1));
        // ...but the timelock path works (governance-approved change).
        _addSigner(s1);
        assertTrue(dao.multiSigSigners(s1));
    }

    /// Headline 2: a removed signer's approvals stop counting toward the
    /// threshold — unfixed code keeps the stale count.
    function test_RemovedSignerApprovalsStopCounting() public {
        uint256 pid = _emergencyProposal();
        _addSigner(s1);
        _addSigner(s2);
        _addSigner(s3);

        vm.prank(s1); dao.approveMultiSig(pid);
        vm.prank(s2); dao.approveMultiSig(pid);
        assertEq(dao.getMultiSigApprovals(pid), 2);

        // Owner removes s2 — their approval must stop counting. Low-level
        // call so the pin still runs (and fails on the count) on the
        // unfixed contract where the timelock is not yet owner.
        vm.prank(address(timelock));
        address(dao).call(abi.encodeCall(dao.removeMultiSigSigner, (s2)));
        assertEq(dao.getMultiSigApprovals(pid), 1);

        // s3's approval brings the VALID count to 2 — still short of 3.
        vm.prank(s3); dao.approveMultiSig(pid);
        assertEq(dao.getMultiSigApprovals(pid), 2);
    }

    /// Headline 3: reputation is bounded — an unbounded value overflow-
    /// reverts applyReputationBonus and bricks the agent's vote.
    function test_ReputationBounded() public {
        _addSigner(s1);
        vm.prank(s1);
        vm.expectRevert("Reputation too high");
        dao.updateAgentReputation(agent, type(uint256).max);
        // Boundary accepted (literal: pin must compile on unfixed code).
        vm.prank(s1);
        dao.updateAgentReputation(agent, 1000);
        (, , uint256 rep, , , ) = dao.agentWallets(agent);
        assertEq(rep, 1000);
    }
}
