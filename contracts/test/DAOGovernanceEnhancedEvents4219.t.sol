// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernanceEnhanced.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract EventsMockToken is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10 ** 18);
    }
}

contract EventsPokeTarget {
    function poke() external {}
}

contract EventsRevertingTarget {
    function poke() external pure {
        revert("always fails");
    }
}

/**
 * Pins issue #4219: executeProposal emitted ProposalExecuted
 * unconditionally — a Defeated proposal logged "executed", and an
 * ExecutionFailed one logged both ProposalExecutionFailed and
 * ProposalExecuted. Now: Executed → ProposalExecuted, ExecutionFailed →
 * ProposalExecutionFailed only, Defeated → ProposalDefeated only.
 */
contract DAOGovernanceEnhancedEvents4219Test is Test {
    EventsMockToken token;
    DAOGovernanceEnhanced dao;
    EventsPokeTarget target;
    EventsRevertingTarget badTarget;

    address voter = address(0xB4219);

    uint256 constant MIN_STAKE = 100 * 10 ** 18;
    uint256 constant QUORUM = 1000 * 10 ** 18;
    uint256 constant VOTING_PERIOD = 1 days;

    bytes32 constant EXECUTED_TOPIC = keccak256("ProposalExecuted(uint256)");
    bytes32 constant FAILED_TOPIC = keccak256("ProposalExecutionFailed(uint256)");
    bytes32 constant DEFEATED_TOPIC = keccak256("ProposalDefeated(uint256)");

    function setUp() public {
        token = new EventsMockToken();
        dao = new DAOGovernanceEnhanced(address(token), MIN_STAKE);
        target = new EventsPokeTarget();
        badTarget = new EventsRevertingTarget();
        dao.setTargetAllowed(address(target), true);
        dao.setTargetAllowed(address(badTarget), true);

        token.transfer(voter, 10_000 * 10 ** 18);
        vm.startPrank(voter);
        token.approve(address(dao), 10_000 * 10 ** 18);
        dao.stake(QUORUM);
        vm.stopPrank();
    }

    function _proposal(address _target, bytes memory _callData, bool _voteFor)
        internal
        returns (uint256 pid)
    {
        vm.roll(block.number + 1);
        vm.prank(voter);
        pid = dao.createProposal(
            "", "events", VOTING_PERIOD, DAOGovernanceEnhanced.ProposalType.PARAMETER_CHANGE,
            _target, _callData, 0
        );
        if (_voteFor) {
            vm.prank(voter);
            dao.castVote(pid, 1);
        } else {
            vm.prank(voter);
            dao.castVote(pid, 0); // against — defeats on forVotes <= againstVotes
        }
        vm.warp(block.timestamp + VOTING_PERIOD + dao.executionDelay() + 1);
    }

    function _emittedTopics() internal returns (bytes32[] memory topics) {
        Vm.Log[] memory logs = vm.getRecordedLogs();
        topics = new bytes32[](logs.length);
        for (uint256 i = 0; i < logs.length; i++) {
            topics[i] = logs[i].topics[0];
        }
    }

    function _hasTopic(bytes32[] memory topics, bytes32 topic) internal pure returns (bool) {
        for (uint256 i = 0; i < topics.length; i++) {
            if (topics[i] == topic) return true;
        }
        return false;
    }

    function test_ExecutedEmitsOnlyProposalExecuted() public {
        uint256 pid = _proposal(address(target), abi.encodeWithSignature("poke()"), true);

        vm.recordLogs();
        dao.executeProposal(pid);
        bytes32[] memory topics = _emittedTopics();

        assertTrue(_hasTopic(topics, EXECUTED_TOPIC), "missing ProposalExecuted");
        assertFalse(_hasTopic(topics, FAILED_TOPIC), "unexpected ProposalExecutionFailed");
        assertFalse(_hasTopic(topics, DEFEATED_TOPIC), "unexpected ProposalDefeated");
    }

    function test_ExecutionFailedEmitsOnlyProposalExecutionFailed() public {
        uint256 pid = _proposal(address(badTarget), abi.encodeWithSignature("poke()"), true);

        vm.recordLogs();
        dao.executeProposal(pid);
        bytes32[] memory topics = _emittedTopics();

        assertTrue(_hasTopic(topics, FAILED_TOPIC), "missing ProposalExecutionFailed");
        assertFalse(_hasTopic(topics, EXECUTED_TOPIC), "ExecutionFailed also logged ProposalExecuted");
        assertFalse(_hasTopic(topics, DEFEATED_TOPIC), "unexpected ProposalDefeated");
    }

    function test_DefeatedEmitsOnlyProposalDefeated() public {
        uint256 pid = _proposal(address(target), abi.encodeWithSignature("poke()"), false);

        vm.recordLogs();
        dao.executeProposal(pid);
        bytes32[] memory topics = _emittedTopics();

        assertTrue(_hasTopic(topics, DEFEATED_TOPIC), "missing ProposalDefeated");
        assertFalse(_hasTopic(topics, EXECUTED_TOPIC), "Defeated also logged ProposalExecuted");
        assertFalse(_hasTopic(topics, FAILED_TOPIC), "unexpected ProposalExecutionFailed");
    }
}
