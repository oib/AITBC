// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernanceEnhanced.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract AdminBoundsMockToken is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10 ** 18);
    }
}

/**
 * Pins issue #3605: DAOGovernanceEnhanced owner setters were unbounded and
 * emitted nothing; pause()/emergencyPause() succeeded but did nothing.
 *  - setUnbondingPeriod(max) could freeze every staker's principal;
 *  - setExecutionDelay(0) / setQuorum(0) / setRegionalQuorum(0) removed the
 *    #1110 execution guards;
 *  - every admin setter now emits an event;
 *  - pause()/emergencyPause() are real Pausable pauses on the governance
 *    entry points while unstaking stays exitable.
 */
contract DAOGovernanceEnhancedAdminBounds3605Test is Test {
    // Redeclared for expectEmit (same signatures as the contract's events).
    event MinStakeAmountUpdated(uint256 minStakeAmount);
    event UnbondingPeriodUpdated(uint256 unbondingPeriod);
    event QuorumUpdated(uint256 quorum);
    event RegionalQuorumUpdated(uint256 regionalQuorum);
    event ExecutionDelayUpdated(uint256 executionDelay);
    event TargetAllowedUpdated(address indexed target, bool allowed);
    event CouncilMemberUpdated(string indexed region, address indexed member, bool status);

    AdminBoundsMockToken token;
    DAOGovernanceEnhanced dao;

    address voter = address(0xA77AC);

    uint256 constant MIN_STAKE = 100 * 10 ** 18;
    uint256 constant QUORUM = 1000 * 10 ** 18;
    uint256 constant VOTING_PERIOD = 1 days;

    function setUp() public {
        token = new AdminBoundsMockToken();
        dao = new DAOGovernanceEnhanced(address(token), MIN_STAKE);

        token.transfer(voter, 10_000 * 10 ** 18);
        vm.startPrank(voter);
        token.approve(address(dao), 10_000 * 10 ** 18);
        dao.stake(QUORUM);
        vm.stopPrank();
    }

    function _propose() internal returns (uint256 pid) {
        vm.roll(block.number + 1);
        vm.prank(voter);
        pid = dao.createProposal(
            "", "bounds", VOTING_PERIOD, DAOGovernanceEnhanced.ProposalType.PARAMETER_CHANGE,
            address(0), "", 0
        );
    }

    // --- Setter bounds ---

    function test_UnbondingPeriodBounded() public {
        vm.expectRevert("Unbonding period too long");
        dao.setUnbondingPeriod(30 days + 1);
        vm.expectRevert("Unbonding period too long");
        dao.setUnbondingPeriod(type(uint256).max);

        vm.expectEmit(true, false, false, true);
        emit UnbondingPeriodUpdated(30 days);
        dao.setUnbondingPeriod(30 days);
        assertEq(dao.unbondingPeriod(), 30 days);
    }

    function test_QuorumMustBePositive() public {
        vm.expectRevert("Quorum must be positive");
        dao.setQuorum(0);

        vm.expectEmit(true, false, false, true);
        emit QuorumUpdated(500 * 10 ** 18);
        dao.setQuorum(500 * 10 ** 18);
        assertEq(dao.quorum(), 500 * 10 ** 18);
    }

    function test_RegionalQuorumMustBePositive() public {
        vm.expectRevert("Regional quorum must be positive");
        dao.setRegionalQuorum(0);

        vm.expectEmit(true, false, false, true);
        emit RegionalQuorumUpdated(3);
        dao.setRegionalQuorum(3);
        assertEq(dao.regionalQuorum(), 3);
    }

    function test_ExecutionDelayBounded() public {
        vm.expectRevert("Delay too short");
        dao.setExecutionDelay(0);
        vm.expectRevert("Delay too short");
        dao.setExecutionDelay(1 days - 1);
        vm.expectRevert("Delay too long");
        dao.setExecutionDelay(30 days + 1);

        vm.expectEmit(true, false, false, true);
        emit ExecutionDelayUpdated(7 days);
        dao.setExecutionDelay(7 days);
        assertEq(dao.executionDelay(), 7 days);
    }

    function test_SetterEvents() public {
        vm.expectEmit(true, false, false, true);
        emit MinStakeAmountUpdated(200 * 10 ** 18);
        dao.setMinStakeAmount(200 * 10 ** 18);

        vm.expectEmit(true, false, false, true);
        emit TargetAllowedUpdated(address(0xBEEF), true);
        dao.setTargetAllowed(address(0xBEEF), true);

        vm.expectEmit(true, false, false, true);
        emit CouncilMemberUpdated("eu", voter, true);
        dao.setRegionalCouncilMember("eu", voter, true);
    }

    // --- Real pausing ---

    function test_PauseBlocksGovernanceButNotUnstake() public {
        uint256 pid = _propose();

        dao.pause();
        assertTrue(dao.paused());

        // New exposure and governance decisions halt.
        vm.expectRevert();
        vm.prank(voter);
        dao.stake(1 * 10 ** 18);
        vm.expectRevert();
        _propose();
        vm.expectRevert();
        vm.prank(voter);
        dao.castVote(pid, 1);
        vm.expectRevert();
        dao.executeProposal(pid);

        // Funds stay exitable while paused.
        vm.prank(voter);
        dao.initiateUnstake(QUORUM);
        vm.warp(block.timestamp + dao.unbondingPeriod() + 1);
        vm.prank(voter);
        dao.completeUnstake();
        assertEq(token.balanceOf(voter), 10_000 * 10 ** 18);

        dao.unpause();
        assertFalse(dao.paused());
        vm.prank(voter);
        dao.stake(QUORUM);
    }

    function test_EmergencyPauseIsReal() public {
        dao.emergencyPause();
        assertTrue(dao.paused());
        vm.expectRevert();
        _propose();
        dao.emergencyUnpause();
        assertFalse(dao.paused());
        _propose();
    }
}
