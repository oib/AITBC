// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernance.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract T3615Token is ERC20 {
    constructor() ERC20("T", "T") { _mint(msg.sender, 1_000_000e18); }
}

/// #3615 pins: DAOGovernance dead-state hygiene —
///   1. Proposal.canceled was checked but nothing could set it
///   2. setRegionalCouncilMember never removed ex-members from the array
///   3. the unused ProposalState enum is gone (compile-level)
/// (the zero-min-stake constructor pin lives in DAOGovernanceMinStake3615.t.sol
///  so it dies behaviorally unfixed rather than compile-failing with the rest)
contract DAOGovernanceHygiene3615Test is Test {
    T3615Token token;
    DAOGovernance gov;
    address alice = makeAddr("alice");
    address bob = makeAddr("bob");
    address carol = makeAddr("carol");
    string region = "eu";

    function setUp() public {
        token = new T3615Token();
        gov = new DAOGovernance(address(token), 1e18);
        address[3] memory actors = [alice, bob, carol];
        for (uint256 i; i < 3; ++i) {
            token.transfer(actors[i], 10e18);
            vm.startPrank(actors[i]);
            token.approve(address(gov), 10e18);
            gov.stake(10e18);
            vm.stopPrank();
        }
    }

    // --- Arm 2: cancelProposal gives the checked flag a setter ---

    function _proposal() internal returns (uint256 id) {
        vm.prank(alice);
        id = gov.createProposal("", "h", 2 days);
    }

    function test_ProposerCancelsOwnProposal() public {
        uint256 id = _proposal();
        vm.prank(alice);
        gov.cancelProposal(id);
        vm.warp(block.timestamp + 2 days + 8 days + 2);
        vm.expectRevert("Already executed or canceled");
        gov.executeProposal(id);
    }

    function test_OwnerCancelsAnyProposal() public {
        uint256 id = _proposal();
        vm.prank(address(this)); // deployer is owner
        gov.cancelProposal(id);
        vm.warp(block.timestamp + 2 days + 8 days + 2);
        vm.expectRevert("Already executed or canceled");
        gov.executeProposal(id);
    }

    function test_StrangerCannotCancel() public {
        uint256 id = _proposal();
        vm.prank(bob); // staked, but neither proposer nor owner
        vm.expectRevert("Not proposer or owner");
        gov.cancelProposal(id);
    }

    function test_CancelAfterVotingEndedReverts() public {
        uint256 id = _proposal();
        vm.warp(block.timestamp + 2 days + 1);
        vm.prank(alice);
        vm.expectRevert("Voting ended");
        gov.cancelProposal(id);
    }

    // --- Arm 3: council array holds current members only ---

    function test_RemovedMemberLeavesTheArray() public {
        vm.startPrank(address(this));
        gov.setRegionalCouncilMember(region, alice, true);
        gov.setRegionalCouncilMember(region, bob, true);
        gov.setRegionalCouncilMember(region, carol, true);
        gov.setRegionalCouncilMember(region, bob, false);
        vm.stopPrank();

        // Array shrank to the two current members — bob is gone, not flagged.
        (address a0, address a1) = (gov.regionalCouncilMembers(region, 0), gov.regionalCouncilMembers(region, 1));
        assertTrue(a0 == alice || a0 == carol);
        assertTrue(a1 == alice || a1 == carol);
        assertTrue(a0 != a1);
        vm.expectRevert();
        gov.regionalCouncilMembers(region, 2);
        assertFalse(gov.isRegionalCouncilMember(region, bob));
    }

    function test_RemoveReaddCycleKeepsSingleSeat() public {
        vm.startPrank(address(this));
        gov.setRegionalCouncilMember(region, alice, true);
        gov.setRegionalCouncilMember(region, bob, true);
        gov.setRegionalCouncilMember(region, alice, false);
        gov.setRegionalCouncilMember(region, alice, true);
        vm.stopPrank();

        // Exactly two current members: alice once, bob once. Removal
        // swap-pops, so bob sits at index 0 and re-added alice at index 1.
        assertEq(gov.regionalCouncilMembers(region, 0), bob);
        assertEq(gov.regionalCouncilMembers(region, 1), alice);
        vm.expectRevert();
        gov.regionalCouncilMembers(region, 2);
        assertEq(gov.regionalCouncilIndex(region, alice), 1);
        assertEq(gov.regionalCouncilIndex(region, bob), 0);
    }

    function test_IdempotentSetIsNoOp() public {
        vm.startPrank(address(this));
        gov.setRegionalCouncilMember(region, alice, true);
        gov.setRegionalCouncilMember(region, alice, true); // duplicate grant
        gov.setRegionalCouncilMember(region, bob, false); // revoke non-member
        vm.stopPrank();
        assertEq(gov.regionalCouncilMembers(region, 0), alice);
        vm.expectRevert();
        gov.regionalCouncilMembers(region, 1);
    }
}
