// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernanceEnhanced.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract LivenessMockToken is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10 ** 18);
    }
}

contract PokeTarget {
    uint256 public calls;

    function poke() external {
        calls++;
    }
}

contract RevertingTarget {
    function poke() external pure {
        revert("always fails");
    }
}

/**
 * Pins issue #3606: DAOGovernanceEnhanced.executeProposal liveness —
 *  - value>0 proposals could never execute (the DAO holds no ETH);
 *  - a failing target call left the proposal Active and re-executable
 *    by anyone forever;
 *  - allowedTargets revocation was not re-checked at execution;
 *  - activeProposalIds only shrank on successful execution and was
 *    scanned linearly.
 */
contract DAOGovernanceEnhancedLiveness3606Test is Test {
    LivenessMockToken token;
    DAOGovernanceEnhanced dao;
    PokeTarget target;
    RevertingTarget badTarget;

    address owner = address(this);
    address voter = address(0xA77AC);

    uint256 constant MIN_STAKE = 100 * 10 ** 18;
    uint256 constant QUORUM = 1000 * 10 ** 18;
    uint256 constant VOTING_PERIOD = 1 days;

    function setUp() public {
        token = new LivenessMockToken();
        dao = new DAOGovernanceEnhanced(address(token), MIN_STAKE);
        target = new PokeTarget();
        badTarget = new RevertingTarget();
        dao.setTargetAllowed(address(target), true);
        dao.setTargetAllowed(address(badTarget), true);

        token.transfer(voter, 10_000 * 10 ** 18);
        vm.startPrank(voter);
        token.approve(address(dao), 10_000 * 10 ** 18);
        dao.stake(QUORUM);
        vm.stopPrank();
    }

    function _passedProposal(address _target, bytes memory _callData)
        internal
        returns (uint256 pid)
    {
        vm.roll(block.number + 1);
        vm.prank(voter);
        pid = dao.createProposal(
            "", "liveness", VOTING_PERIOD, DAOGovernanceEnhanced.ProposalType.PARAMETER_CHANGE,
            _target, _callData, 0
        );
        vm.prank(voter);
        dao.castVote(pid, 1);
        // Voting over, timelock elapsed, still inside the execution window.
        vm.warp(block.timestamp + VOTING_PERIOD + dao.executionDelay() + 1);
    }

    function _state(uint256 pid) internal view returns (uint256) {
        (, , DAOGovernanceEnhanced.ProposalState s, , , , , , ) = dao.getProposalInfo(pid);
        return uint256(s);
    }

    function _activeIds() internal view returns (uint256[] memory) {
        return dao.getActiveProposals();
    }

    function test_NonZeroValueProposalRejected() public {
        vm.roll(block.number + 1);
        vm.prank(voter);
        vm.expectRevert(
            abi.encodeWithSelector(
                DAOGovernanceEnhanced.ProposalValueNotSupported.selector, uint256(1)
            )
        );
        dao.createProposal(
            "", "value", VOTING_PERIOD, DAOGovernanceEnhanced.ProposalType.TREASURY_ALLOCATION,
            address(target), abi.encodeWithSignature("poke()"), 1
        );
        assertEq(dao.proposalCount(), 0);
    }

    function test_RevokedTargetFailsTerminally() public {
        uint256 pid = _passedProposal(address(target), abi.encodeWithSignature("poke()"));
        assertEq(_state(pid), uint256(DAOGovernanceEnhanced.ProposalState.Active));
        assertEq(_activeIds().length, 1);

        // Owner revokes the target after the proposal passed.
        dao.setTargetAllowed(address(target), false);

        dao.executeProposal(pid);
        assertEq(target.calls(), 0);
        assertEq(_state(pid), uint256(DAOGovernanceEnhanced.ProposalState.ExecutionFailed));
        assertEq(_activeIds().length, 0);

        // Terminal: nobody can retry it forever.
        vm.expectRevert("Invalid proposal state");
        dao.executeProposal(pid);
    }

    function test_FailingCallFailsTerminally() public {
        uint256 pid = _passedProposal(address(badTarget), abi.encodeWithSignature("poke()"));

        dao.executeProposal(pid);
        assertEq(_state(pid), uint256(DAOGovernanceEnhanced.ProposalState.ExecutionFailed));
        assertEq(_activeIds().length, 0);

        vm.expectRevert("Invalid proposal state");
        dao.executeProposal(pid);
    }

    function test_PassedProposalStillExecutes() public {
        uint256 pid = _passedProposal(address(target), abi.encodeWithSignature("poke()"));

        dao.executeProposal(pid);
        assertEq(target.calls(), 1);
        assertEq(_state(pid), uint256(DAOGovernanceEnhanced.ProposalState.Executed));
        assertEq(_activeIds().length, 0);
    }

    function test_ExecutionWindowExpiry() public {
        uint256 pid = _passedProposal(address(target), abi.encodeWithSignature("poke()"));

        // Inside the window expireProposal refuses.
        vm.expectRevert(
            abi.encodeWithSelector(DAOGovernanceEnhanced.ProposalNotExpired.selector, pid)
        );
        dao.expireProposal(pid);

        // Past endTime + delay + window: permissionless expiry, target never runs.
        vm.warp(block.timestamp + dao.PROPOSAL_EXECUTION_WINDOW());
        dao.expireProposal(pid);
        assertEq(_state(pid), uint256(DAOGovernanceEnhanced.ProposalState.Expired));
        assertEq(_activeIds().length, 0);
        assertEq(target.calls(), 0);

        // executeProposal on the expired proposal also settles it cleanly.
        uint256 pid2 = _passedProposal(address(target), abi.encodeWithSignature("poke()"));
        vm.warp(block.timestamp + dao.PROPOSAL_EXECUTION_WINDOW());
        dao.executeProposal(pid2);
        assertEq(_state(pid2), uint256(DAOGovernanceEnhanced.ProposalState.Expired));
        assertEq(target.calls(), 0);
    }

    function test_ActiveProposalIdsIndexedRemoval() public {
        // Three live proposals; expire the middle one — swap-pop must keep
        // the survivors listed correctly (O(1) indexed removal, #3606).
        uint256[] memory pids = new uint256[](3);
        for (uint256 i = 0; i < 3; i++) {
            vm.roll(block.number + 1);
            vm.prank(voter);
            pids[i] = dao.createProposal(
                "", "bulk", VOTING_PERIOD, DAOGovernanceEnhanced.ProposalType.PARAMETER_CHANGE,
                address(0), "", 0
            );
        }
        vm.warp(block.timestamp + VOTING_PERIOD + dao.executionDelay() + 1 + dao.PROPOSAL_EXECUTION_WINDOW());

        dao.executeProposal(pids[1]); // expired via executeProposal
        uint256[] memory ids = _activeIds();
        assertEq(ids.length, 2);
        assertTrue(ids[0] == pids[0] || ids[0] == pids[2]);
        assertTrue(ids[1] == pids[0] || ids[1] == pids[2]);

        dao.expireProposal(pids[0]);
        ids = _activeIds();
        assertEq(ids.length, 1);
        assertEq(ids[0], pids[2]);
    }
}
