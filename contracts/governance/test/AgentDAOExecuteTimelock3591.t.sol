// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AgentDAO.sol";
import "./AgentDAO1117.t.sol";
import "@openzeppelin/contracts/governance/IGovernor.sol";

/// #3591 pins: execute(uint256) required Succeeded but every proposal
/// must queue through the timelock first — the only working path was
/// the permissionless inherited queue(), which skipped the multi-sig,
/// challenge and typed-propose bond checks entirely.
contract AgentDAOExecuteTimelock3591Test is Test {
    MockVotesToken token;
    TimelockController timelock;
    AgentDAO dao;
    address voter = address(0x11);
    uint256 constant TIMELOCK_DELAY = 100;

    function setUp() public {
        token = new MockVotesToken();
        address[] memory proposers = new address[](1);
        proposers[0] = address(this);
        address[] memory executors = new address[](1);
        executors[0] = address(0); // open executor, as on the live deploy
        timelock = new TimelockController(TIMELOCK_DELAY, proposers, executors, address(this));
        dao = new AgentDAO(address(token), timelock);
        timelock.grantRole(timelock.PROPOSER_ROLE(), address(dao));

        token.mint(voter, 4_000e18);
        token.mint(address(0x99), 96_000e18);
        // #3586: timestamp clock — age checkpoints past clock()-1.
        vm.warp(block.timestamp + 10);
    }

    function _propose(AgentDAO.ProposalType t, string memory desc)
        internal
        returns (uint256 pid, address[] memory targets, uint256[] memory values, bytes[] memory calldatas)
    {
        targets = new address[](1);
        targets[0] = address(0xBEEF); // EOA target: the timelock call always succeeds
        values = new uint256[](1);
        calldatas = new bytes[](1);
        calldatas[0] = "";
        vm.startPrank(voter);
        token.approve(address(dao), 1000e18);
        pid = dao.propose(targets, values, calldatas, desc, t);
        vm.stopPrank();
    }

    function _passAndQueue(uint256 pid, address[] memory t, uint256[] memory v, bytes[] memory c, string memory desc)
        internal
    {
        vm.warp(block.timestamp + 90_000); // Active (past the 86400s delay)
        vm.prank(voter);
        dao.castVote(pid, 1);
        vm.warp(block.timestamp + 620_000); // past period -> Succeeded
        dao.queue(t, v, c, keccak256(bytes(desc)));
    }

    // Pin 1 (the dead path): a passed proposal queues, waits out the
    // timelock delay, then executes through execute(uint256) — bond
    // refunded, state Executed. Pre-fix execute() required Succeeded and
    // reverted on every Queued proposal.
    function test_PassedProposalExecutesThroughTimelock() public {
        (uint256 pid, address[] memory t, uint256[] memory v, bytes[] memory c) =
            _propose(AgentDAO.ProposalType.PARAMETER_CHANGE, "exec me");
        _passAndQueue(pid, t, v, c, "exec me");
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Queued));

        vm.warp(block.timestamp + TIMELOCK_DELAY + 1);
        uint256 balBefore = token.balanceOf(voter);
        dao.execute(pid);

        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Executed));
        assertEq(token.balanceOf(voter), balBefore + 1000e18); // bond refunded
        (, , , bool executed, , , , , , , , , , ) = dao.proposals(pid);
        assertTrue(executed);
    }

    // Pin 2: the permissionless queue() now enforces the multi-sig gate —
    // an EMERGENCY_ACTION proposal cannot be queued without the required
    // approvals, then queues and executes once they are in.
    function test_QueueEnforcesMultiSigForEmergency() public {
        (uint256 pid, address[] memory t, uint256[] memory v, bytes[] memory c) =
            _propose(AgentDAO.ProposalType.EMERGENCY_ACTION, "emergency");
        _passAndQueueVoteOnly(pid);

        // 0 approvals -> queue reverts (pre-fix it scheduled on the timelock).
        vm.expectRevert("Insufficient multi-sig approvals");
        dao.queue(t, v, c, keccak256(bytes("emergency")));

        // deployer + two added signers reach multiSigRequired = 3.
        vm.startPrank(address(timelock)); // #3601: signer administration is timelock-owned
        dao.addMultiSigSigner(address(0xA1));
        dao.addMultiSigSigner(address(0xA2));
        vm.stopPrank();
        dao.approveMultiSig(pid);
        vm.prank(address(0xA1));
        dao.approveMultiSig(pid);
        vm.prank(address(0xA2));
        dao.approveMultiSig(pid);
        assertEq(dao.getMultiSigApprovals(pid), 3);

        dao.queue(t, v, c, keccak256(bytes("emergency")));
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Queued));
    }

    function _passAndQueueVoteOnly(uint256 pid) internal {
        vm.warp(block.timestamp + 90_000); // Active
        vm.prank(voter);
        dao.castVote(pid, 1);
        vm.warp(block.timestamp + 620_000); // past period -> Succeeded
    }

    // Pin 3: queue() rejects proposals that never went through the typed
    // propose — fabricated args hash to an unknown proposalId and the
    // state check reverts before the timelock is touched. (The
    // "Unknown proposal" guard inside _queueOperations additionally
    // covers legacy proposals that exist in the OZ mapping but were
    // created before the typed path existed.)
    function test_QueueRejectsUnknownProposal() public {
        address[] memory t = new address[](1);
        t[0] = address(0xBEEF);
        uint256[] memory v = new uint256[](1);
        bytes[] memory c = new bytes[](1);
        c[0] = "";
        bytes32 descHash = keccak256(bytes("never proposed"));
        uint256 pid = dao.getProposalId(t, v, c, descHash);
        vm.expectRevert(
            abi.encodeWithSelector(IGovernor.GovernorNonexistentProposal.selector, pid)
        );
        dao.queue(t, v, c, descHash);
    }
}
