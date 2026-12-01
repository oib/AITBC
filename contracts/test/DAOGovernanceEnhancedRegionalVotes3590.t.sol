// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernanceEnhanced.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract RegionalVotes3590Token is ERC20 {
    constructor() ERC20("Regional Token", "RTK") {
        _mint(msg.sender, 1_000_000 * 10 ** 18);
    }
}

/**
 * Pins issue #3590: DAOGovernanceEnhanced.castVote admitted non-council,
 * token-weighted, post-creation votes on regional proposals and tallied
 * them against regionalQuorum = 2 member units.
 *  - a non-member staker's token weight must not count on regional votes;
 *  - eligibility is the council membership snapshotted at creation;
 *  - each eligible member votes with weight 1;
 *  - global proposals keep token-weighted voting.
 */
contract DAOGovernanceEnhancedRegionalVotes3590Test is Test {
    RegionalVotes3590Token token;
    DAOGovernanceEnhanced dao;

    string region = "eu-west";

    address m1 = address(0xB0B);
    address m2 = address(0xC0C);
    address m3 = address(0xD0D);
    address whale = address(0xEA1); // non-council whale staker

    uint256 constant MIN_STAKE = 100 * 10 ** 18;
    uint256 constant VOTING_PERIOD = 1 days;

    function setUp() public {
        token = new RegionalVotes3590Token();
        dao = new DAOGovernanceEnhanced(address(token), MIN_STAKE);

        _fundAndStake(m1, MIN_STAKE);
        _fundAndStake(whale, 10_000 * 10 ** 18);

        dao.setRegionalCouncilMember(region, m1, true);
        dao.setRegionalCouncilMember(region, m2, true);
        dao.setRegionalCouncilMember(region, m3, true);
    }

    function _fundAndStake(address who, uint256 amount) internal {
        token.transfer(who, amount);
        vm.startPrank(who);
        token.approve(address(dao), amount);
        dao.stake(amount);
        vm.stopPrank();
    }

    function _createRegional() internal returns (uint256 pid) {
        vm.roll(block.number + 1);
        vm.prank(m1);
        pid = dao.createProposal(
            region, "regional-3590", VOTING_PERIOD,
            DAOGovernanceEnhanced.ProposalType.PARAMETER_CHANGE,
            address(0), "", 0
        );
    }

    function _forVotes(uint256 pid)
        internal
        view
        returns (uint256)
    {
        (, , , , uint256 forVotes, , , , ) = dao.getProposalInfo(pid);
        return forVotes;
    }

    function _state(uint256 pid) internal view returns (DAOGovernanceEnhanced.ProposalState) {
        (, , DAOGovernanceEnhanced.ProposalState st, , , , , , ) = dao.getProposalInfo(pid);
        return st;
    }

    /// The audit repro: a non-council staker with 10,000e18 voting power
    /// must not be able to vote on a regional proposal at all.
    function test_NonMemberTokenWeightRejected() public {
        uint256 pid = _createRegional();

        (, uint256 whalePower, , ) = dao.getStakerInfo(whale);
        assertEq(whalePower, 10_000 * 10 ** 18);

        vm.prank(whale);
        vm.expectRevert();
        dao.castVote(pid, 1);
    }

    /// Council members vote with weight 1 each — two members reach the
    /// regionalQuorum of 2 member units.
    function test_CouncilMembersVoteWeightOne() public {
        uint256 pid = _createRegional();

        vm.prank(m1);
        dao.castVote(pid, 1);
        vm.prank(m2);
        dao.castVote(pid, 1);

        assertEq(_forVotes(pid), 2);
    }

    /// Membership is snapshotted at creation: a member granted AFTER the
    /// proposal was created is not eligible for it.
    function test_MemberAddedAfterCreationCannotVote() public {
        uint256 pid = _createRegional();

        address late = address(0xEA2);
        dao.setRegionalCouncilMember(region, late, true);
        assertTrue(dao.isRegionalCouncilMember(region, late));

        vm.prank(late);
        vm.expectRevert();
        dao.castVote(pid, 1);
    }

    /// Conversely a member removed after creation keeps their snapshot
    /// eligibility — the council cannot be reshuffled mid-vote.
    function test_RemovedMemberRetainsSnapshotVote() public {
        uint256 pid = _createRegional();

        dao.setRegionalCouncilMember(region, m3, false);
        assertFalse(dao.isRegionalCouncilMember(region, m3));

        vm.prank(m3);
        dao.castVote(pid, 1);
        assertEq(_forVotes(pid), 1);
    }

    /// End-to-end: two council votes satisfy regionalQuorum and the
    /// regional proposal executes.
    function test_RegionalExecutesOnCouncilQuorum() public {
        uint256 pid = _createRegional();

        vm.prank(m1);
        dao.castVote(pid, 1);
        vm.prank(m2);
        dao.castVote(pid, 1);

        vm.warp(block.timestamp + VOTING_PERIOD + dao.executionDelay() + 1);
        vm.prank(whale);
        dao.executeProposal(pid);

        assertEq(uint8(_state(pid)), uint8(DAOGovernanceEnhanced.ProposalState.Executed));
    }

    /// Global proposals are unchanged: a non-council staker votes with
    /// full token weight.
    function test_GlobalProposalKeepsTokenWeight() public {
        vm.roll(block.number + 1);
        vm.prank(whale);
        uint256 pid = dao.createProposal(
            "", "global-3590", VOTING_PERIOD,
            DAOGovernanceEnhanced.ProposalType.PARAMETER_CHANGE,
            address(0), "", 0
        );

        vm.prank(whale);
        dao.castVote(pid, 1);

        (, uint256 whalePower, , ) = dao.getStakerInfo(whale);
        assertEq(_forVotes(pid), whalePower);
        assertEq(whalePower, 10_000 * 10 ** 18);
    }
}
