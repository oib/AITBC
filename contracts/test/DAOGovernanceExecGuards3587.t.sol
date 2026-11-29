// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernance.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract Gov3587Token is ERC20 {
    constructor() ERC20("Gov Token", "GOV") {
        _mint(msg.sender, 1_000_000 * 10 ** 18);
    }
}

contract PokeTarget3587 {
    uint256 public calls;

    function poke() external {
        calls++;
    }
}

/**
 * Pins issue #3587: DAOGovernance.createProposalExec let a ~10% staker
 * pass an arbitrary call — including governanceToken.transfer — and drain
 * every staker's principal within the unbonding window. The #1110
 * DAOGovernanceEnhanced guards are now ported: target allowlist that
 * excludes the governance token, execution delay above the unbonding
 * period, a maximum voting period, and snapshot vote weights.
 */
contract DAOGovernanceExecGuards3587Test is Test {
    Gov3587Token token;
    DAOGovernance gov;
    PokeTarget3587 target;

    address alice = makeAddr("alice");
    address bob = makeAddr("bob");
    address carol = makeAddr("carol");

    uint256 constant STAKE = 80 * 10 ** 18;

    function setUp() public {
        token = new Gov3587Token();
        gov = new DAOGovernance(address(token), 1 * 10 ** 18);
        target = new PokeTarget3587();
        gov.setTargetAllowed(address(target), true);

        token.transfer(alice, 100 * 10 ** 18);
        token.transfer(bob, 100 * 10 ** 18);
        token.transfer(carol, 100 * 10 ** 18);
        vm.startPrank(alice);
        token.approve(address(gov), 100 * 10 ** 18);
        gov.stake(STAKE);
        vm.stopPrank();
        vm.startPrank(bob);
        token.approve(address(gov), 100 * 10 ** 18);
        gov.stake(STAKE);
        vm.stopPrank();
        vm.startPrank(carol);
        token.approve(address(gov), 100 * 10 ** 18);
        gov.stake(STAKE);
        vm.stopPrank();
    }

    function _execProposal() internal returns (uint256 id) {
        // Stake must predate the proposal's start block (snapshot rule).
        vm.roll(block.number + 1);
        vm.prank(alice);
        id = gov.createProposalExec(
            "", "h", 2 days, address(target), abi.encodeCall(PokeTarget3587.poke, ())
        );
        vm.prank(bob);
        gov.castVote(id, true);
    }

    function test_GovernanceTokenCanNeverBeTarget() public {
        // The owner cannot allowlist the governance token itself.
        vm.expectRevert("Governance token is not a proposal target");
        gov.setTargetAllowed(address(token), true);

        // And an exec proposal aimed at it reverts even without allowlisting.
        vm.roll(block.number + 1);
        bytes memory steal = abi.encodeWithSignature(
            "transfer(address,uint256)", alice, token.balanceOf(address(gov))
        );
        vm.prank(alice);
        vm.expectRevert("Governance token is not a proposal target");
        gov.createProposalExec("", "drain", 2 days, address(token), steal);
    }

    function test_UnallowlistedTargetRejected() public {
        PokeTarget3587 rogue = new PokeTarget3587();
        vm.roll(block.number + 1);
        vm.prank(alice);
        vm.expectRevert("Target not allowed");
        gov.createProposalExec(
            "", "h", 2 days, address(rogue), abi.encodeCall(PokeTarget3587.poke, ())
        );
    }

    function test_ExecutionWaitsOutUnbondingWindow() public {
        uint256 id = _execProposal();

        // Voting over but executionDelay still running: must refuse even
        // though every staker could not yet have finished unbonding.
        vm.warp(block.timestamp + 2 days + 1);
        vm.expectRevert("Execution delay not passed");
        gov.executeProposal(id);

        // Past endTime + executionDelay (> unbondingPeriod) it executes.
        vm.warp(block.timestamp + gov.executionDelay());
        gov.executeProposal(id);
        assertEq(target.calls(), 1);
    }

    function test_MaxVotingPeriodEnforced() public {
        vm.roll(block.number + 1);
        uint256 maxPeriod = gov.MAX_VOTING_PERIOD();
        vm.startPrank(alice);
        vm.expectRevert("Voting period too long");
        gov.createProposalExec(
            "", "h", maxPeriod + 1, address(target),
            abi.encodeCall(PokeTarget3587.poke, ())
        );
        // Boundary still works.
        uint256 id = gov.createProposalExec(
            "", "h", maxPeriod, address(target),
            abi.encodeCall(PokeTarget3587.poke, ())
        );
        assertGt(id, 0);
        vm.stopPrank();
    }

    function test_StakeAfterSnapshotCannotVote() public {
        vm.roll(block.number + 1);
        vm.prank(alice);
        uint256 id = gov.createProposal("", "x", 2 days);

        // A fresh staker who stakes only now — after the proposal's start
        // block — gets no weight on this proposal.
        address late = makeAddr("late");
        token.transfer(late, 100 * 10 ** 18);
        vm.startPrank(late);
        token.approve(address(gov), 100 * 10 ** 18);
        gov.stake(90 * 10 ** 18);
        vm.expectRevert("Stake after snapshot");
        gov.castVote(id, true);
        vm.stopPrank();

        // bob's pre-snapshot stake still votes.
        vm.prank(bob);
        gov.castVote(id, true);
    }
}
