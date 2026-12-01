// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernance.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract T3598Token is ERC20 {
    constructor() ERC20("T", "T") { _mint(msg.sender, 1_000_000e18); }
}

/// #3598 pins: _createProposal must bound _votingPeriod. castVote locks
/// the voter's entire stake until the proposal ends, so an unbounded
/// period is a 100-year unbonding freeze anyone can impose by voting.
contract DAOGovernanceMaxPeriod3598Test is Test {
    T3598Token token;
    DAOGovernance gov;
    address alice = makeAddr("alice");
    address bob = makeAddr("bob");

    function setUp() public {
        token = new T3598Token();
        gov = new DAOGovernance(address(token), 1e18);
        token.transfer(alice, 100e18);
        token.transfer(bob, 100e18);
        vm.prank(alice); token.approve(address(gov), 100e18);
        vm.prank(bob); token.approve(address(gov), 100e18);
        vm.prank(alice); gov.stake(80e18);
        vm.prank(bob); gov.stake(80e18);
    }

    /// Headline: a 100-year proposal must not be creatable — unfixed code
    /// accepts it and any voter is locked for a century.
    function test_CenturyProposalRejected() public {
        vm.prank(alice);
        vm.expectRevert("Voting period too long");
        gov.createProposal("", "h", 365 days * 100);
    }

    /// The exec path goes through the same _createProposal — bound there too.
    function test_ExecProposalPeriodBounded() public {
        gov.setTargetAllowed(address(this), true);
        vm.prank(alice);
        vm.expectRevert("Voting period too long");
        gov.createProposalExec("", "h", 31 days, address(this), "");
    }

    /// Boundary: exactly MAX_VOTING_PERIOD is accepted.
    function test_MaxPeriodAccepted() public {
        uint256 maxPeriod = 30 days; // literal: pin must compile on the unfixed contract
        vm.prank(alice);
        uint256 id = gov.createProposal("", "h", maxPeriod);
        (, , , , , , , uint256 endTime, , , , , , ) = gov.proposals(id);
        assertEq(endTime, block.timestamp + maxPeriod);
    }

    /// Guard: a vote on a max-period proposal locks stake only until the
    /// (bounded) end — unstake reopens after endTime + unbondingPeriod.
    function test_VoteLockBoundedByMaxPeriod() public {
        uint256 maxPeriod = 30 days; // literal: pin must compile on the unfixed contract
        vm.roll(block.number + 1); // #3587 composition: stake must predate startBlock
        vm.prank(alice);
        uint256 id = gov.createProposal("", "h", maxPeriod);
        vm.prank(bob);
        gov.castVote(id, true);
        vm.prank(bob);
        vm.expectRevert("Voting lock active");
        gov.initiateUnstake(80e18);
        vm.warp(block.timestamp + maxPeriod + 1);
        vm.prank(bob);
        gov.initiateUnstake(80e18); // lock expired with the bounded proposal
    }
}
