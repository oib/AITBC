// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AgentDAO.sol";
import "./AgentDAO1117.t.sol";
import "./GovWalletDelegate3599.t.sol";
import "@openzeppelin/contracts/governance/IGovernor.sol";
import "@openzeppelin/contracts/governance/TimelockController.sol";

/// #3593 pins: _voteGuards evaluated the 5% cap and voting power at the
/// propose-block VotingSnapshot while OZ counts weight at voteStart
/// (propose + delay) — a buyer during the delay was refused, and a
/// >5%-at-voteStart whale was counted uncapped. Guards now read
/// getPastVotes(voter, proposalSnapshot(pid)) and _getVotes caps the
/// counted weight instead of reverting.
contract AgentDAOVoteSnapshot3593Test is Test {
    MockVotesToken token;
    TimelockController timelock;
    AgentDAO dao;

    address proposer = address(0x01);
    address latecomer = address(0x02);
    address seller = address(0x03);
    address buyer = address(0x04);
    address whale = address(0x05);
    address filler = address(0x99);

    function setUp() public {
        token = new MockVotesToken();
        address[] memory proposers = new address[](1);
        proposers[0] = address(this);
        address[] memory executors = new address[](1);
        executors[0] = address(0);
        timelock = new TimelockController(0, proposers, executors, address(this));
        dao = new AgentDAO(address(token), timelock);
        timelock.grantRole(timelock.PROPOSER_ROLE(), address(dao));

        // 100_000e18 total supply -> 5% cap = 5_000e18.
        token.mint(proposer, 5_000e18);
        token.mint(filler, 90_100e18);
        // #3586: timestamp clock — age checkpoints past clock()-1.
        vm.warp(block.timestamp + 10);
    }

    uint256 private _seq;

    function _propose() internal returns (uint256 pid, uint256 proposeTime) {
        address[] memory targets = new address[](1);
        targets[0] = address(this);
        uint256[] memory values = new uint256[](1);
        bytes[] memory calldatas = new bytes[](1);
        calldatas[0] = "";
        proposeTime = block.timestamp;
        vm.startPrank(proposer);
        token.approve(address(dao), 1000e18);
        pid = dao.propose(
            targets, values, calldatas,
            string(abi.encodePacked("snap", ++_seq)),
            AgentDAO.ProposalType.PARAMETER_CHANGE
        );
        vm.stopPrank();
    }

    function _forVotes(uint256 pid) internal view returns (uint256) {
        (, uint256 forVotes, ) = dao.proposalVotes(pid);
        return forVotes;
    }

    // Pin 1 (audit leg b): zero power at the propose block but acquired
    // during the delay — the old guard read the propose-block snapshot
    // and reverted "No voting power" even though OZ would count the
    // voteStart weight. Now the vote succeeds with full weight.
    function test_AcquiredDuringDelayVotesAtVoteStart() public {
        (uint256 pid, uint256 proposeTime) = _propose();
        // voteStart = proposeTime + 86400 (timestamp clock, #3586).
        vm.warp(proposeTime + 100);
        token.mint(latecomer, 4_000e18); // checkpoint lands before voteStart

        vm.warp(proposeTime + 90_000); // Active
        vm.prank(latecomer);
        dao.castVote(pid, 1);

        assertEq(_forVotes(pid), 4_000e18);
    }

    // Pin 2 (audit leg a): 4.9% at propose, buys to 30% during the delay.
    // The old guard passed the 4.9% and OZ then tallied the full 30%
    // uncapped. Now the counted weight is capped at 5% of the voteStart
    // total supply (100_100e18 * 5% = 5_005e18).
    function test_DelayPurchaseIsCappedNotFullWeight() public {
        token.mint(whale, 4_900e18); // 4.9% of ~100k at propose time
        vm.warp(block.timestamp + 10); // whale's checkpoint strictly before propose
        (uint256 pid, uint256 proposeTime) = _propose();

        vm.warp(proposeTime + 100);
        token.mint(whale, 25_100e18); // whale now 30_000e18 at voteStart

        vm.warp(proposeTime + 90_000); // Active
        vm.prank(whale);
        dao.castVote(pid, 1);

        // supply at voteStart = 5_000 + 90_100 + 4_900 + 25_100 = 125_100e18
        // cap = 6_255e18; whale raw 30_000e18 -> counted 6_255e18.
        assertEq(_forVotes(pid), 6_255e18);
    }

    // Pin 3 (symmetric leg): power held at the propose block but moved
    // during the delay — the old guard saw the stale propose-block power
    // and let a zero-weight vote through. Now eligibility reads the
    // voteStart snapshot and reverts. Needs a real ERC20Votes token:
    // MockVotesToken only checkpoints the transfer recipient, so a
    // sender's recorded power never decreases.
    function test_SoldBeforeVoteStartCannotVote() public {
        RealVotesToken real = new RealVotesToken();
        address[] memory proposers = new address[](1);
        proposers[0] = address(this);
        address[] memory executors = new address[](1);
        executors[0] = address(0);
        TimelockController tl = new TimelockController(0, proposers, executors, address(this));
        AgentDAO realDao = new AgentDAO(address(real), tl);
        tl.grantRole(tl.PROPOSER_ROLE(), address(realDao));

        real.mint(proposer, 5_000e18);
        real.mint(seller, 4_000e18);
        real.mint(filler, 91_000e18);
        vm.startPrank(proposer);
        real.delegate(proposer);
        real.approve(address(realDao), 1000e18);
        vm.stopPrank();
        vm.startPrank(seller);
        real.delegate(seller);
        vm.stopPrank();
        // #3586: timestamp clock — age checkpoints past clock()-1.
        vm.warp(block.timestamp + 10);

        uint256 proposeTime = block.timestamp;
        address[] memory targets = new address[](1);
        targets[0] = address(this);
        uint256[] memory values = new uint256[](1);
        bytes[] memory calldatas = new bytes[](1);
        calldatas[0] = "";
        vm.prank(proposer);
        uint256 pid = realDao.propose(
            targets, values, calldatas, "real snap", AgentDAO.ProposalType.PARAMETER_CHANGE
        );

        vm.warp(proposeTime + 100);
        vm.prank(seller);
        real.transfer(buyer, 4_000e18); // seller's delegated power -> 0

        vm.warp(proposeTime + 90_000); // Active
        vm.prank(seller);
        vm.expectRevert("No voting power");
        realDao.castVote(pid, 1);
    }
}
