// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernance.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract T3597Token is ERC20 {
    constructor() ERC20("T", "T") { _mint(msg.sender, 1_000_000e18); }
}

/// #3597 pins: regional council proposals were quorum-checked in token wei
/// against 1-vote-each council tallies — unreachable. The quorum must be a
/// snapshotted council member count instead.
contract DAOGovernanceRegionalQuorum3597Test is Test {
    T3597Token token;
    DAOGovernance gov;
    address alice = makeAddr("alice");
    address bob = makeAddr("bob");
    address carol = makeAddr("carol");
    string region = "eu";

    function setUp() public {
        token = new T3597Token();
        gov = new DAOGovernance(address(token), 1e18);
        address[3] memory actors = [alice, bob, carol];
        for (uint256 i; i < 3; ++i) {
            token.transfer(actors[i], 10e18);
            vm.startPrank(actors[i]);
            token.approve(address(gov), 10e18);
            gov.stake(10e18);
            vm.stopPrank();
        }
        // Council of 20 -> quorum = 20 * 10% = 2 member votes.
        // Only alice/bob/carol stake (they must, to vote); the other 17 are
        // council members without stake — they count toward council size.
        vm.startPrank(address(this));
        gov.setRegionalCouncilMember(region, alice, true);
        gov.setRegionalCouncilMember(region, bob, true);
        gov.setRegionalCouncilMember(region, carol, true);
        for (uint256 i; i < 17; ++i) {
            gov.setRegionalCouncilMember(region, address(uint160(0xBEEF + i)), true);
        }
        vm.stopPrank();
    }

    function _regionalProp() internal returns (uint256 id) {
        vm.prank(alice);
        id = gov.createProposal(region, "h", 2 days);
    }

    function test_RegionalProposalPassesWithCouncilQuorum() public {
        uint256 id = _regionalProp();
        // Two member votes meet the quorum of 2 — orders of magnitude below
        // the token-wei quorum (10% of 30e18 = 3e18) the old code demanded.
        vm.prank(alice);
        gov.castVote(id, true);
        vm.prank(bob);
        gov.castVote(id, true);
        vm.warp(block.timestamp + 2 days + 8 days + 2);
        gov.executeProposal(id); // must not revert "Quorum not reached"
    }

    function test_RegionalQuorumIsSnapshottedCouncilCount() public {
        uint256 id = _regionalProp();
        (,,,,,,,,,,,uint256 quorum,,) = gov.proposals(id);
        assertEq(quorum, 2); // 20 members * 10% — member-count units, not wei

        // Council collapses to alice alone after creation. The snapshot must
        // still demand 2 votes — a live count would drop the quorum to 1.
        vm.startPrank(address(this));
        gov.setRegionalCouncilMember(region, bob, false);
        gov.setRegionalCouncilMember(region, carol, false);
        for (uint256 i; i < 17; ++i) {
            gov.setRegionalCouncilMember(region, address(uint160(0xBEEF + i)), false);
        }
        vm.stopPrank();

        vm.prank(alice);
        gov.castVote(id, true);
        vm.warp(block.timestamp + 2 days + 1);
        vm.expectRevert("Quorum not reached");
        gov.executeProposal(id);
    }

    function test_RegionalQuorumZeroTurnoutStillBlocked() public {
        uint256 id = _regionalProp();
        vm.warp(block.timestamp + 2 days + 1);
        vm.expectRevert("Quorum not reached");
        gov.executeProposal(id);
    }

    function test_GlobalProposalStillUsesTokenQuorum() public {
        vm.prank(alice);
        uint256 id = gov.createProposal("", "h", 2 days);
        (,,,,,,,,,,,uint256 quorum,,) = gov.proposals(id);
        // totalStaked = 30e18, quorumPercentage = 10 -> 3e18.
        assertEq(quorum, 3e18);
    }

    // Validator bounce: removal keeps the array entry (flag cleared), so a
    // remove/re-add cycle used to push a duplicate seat and inflate the
    // council-size quorum snapshot. 19 unique members -> quorum 1; a
    // duplicate would make it 20 -> quorum 2.
    function test_RemoveReaddDoesNotDuplicateCouncilSeat() public {
        DAOGovernance gov2 = new DAOGovernance(address(token), 1e18);
        string memory r = "eu2";
        vm.startPrank(address(this));
        gov2.setRegionalCouncilMember(r, alice, true);
        for (uint256 i; i < 18; ++i) {
            gov2.setRegionalCouncilMember(r, address(uint160(0xC0DE + i)), true);
        }
        gov2.setRegionalCouncilMember(r, alice, false);
        gov2.setRegionalCouncilMember(r, alice, true); // re-add: no second push
        vm.stopPrank();

        // 19 seats -> indices 0..18 valid, 19 must be out of bounds.
        vm.expectRevert();
        gov2.regionalCouncilMembers(r, 19);

        token.transfer(alice, 10e18); // her setUp stake consumed the first 10
        vm.startPrank(alice);
        token.approve(address(gov2), 10e18);
        gov2.stake(10e18);
        uint256 id = gov2.createProposal(r, "h", 2 days);
        vm.stopPrank();
        (,,,,,,,,,,,uint256 quorum,,) = gov2.proposals(id);
        assertEq(quorum, 1); // 19 members * 10% = 1 (floor), not 2

        vm.prank(alice);
        gov2.castVote(id, true);
        vm.warp(block.timestamp + 2 days + 8 days + 2);
        gov2.executeProposal(id); // one vote meets quorum 1; dup -> "Quorum not reached"
    }
}
