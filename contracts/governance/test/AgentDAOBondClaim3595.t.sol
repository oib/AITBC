// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AgentDAO.sol";
import "@openzeppelin/contracts/governance/IGovernor.sol";
import "./AgentDAO1117.t.sol";

/// #3595 pins: proposal/challenge bonds (1000 GOV each) were stranded —
/// no refund path on any terminal state and no challenge resolution.
/// claimBond settles the proposer bond once the proposal is decided;
/// resolveChallenge rules on the challenge bond.
contract AgentDAOBondClaim3595Test is Test {
    MockVotesToken token;
    TimelockController timelock;
    AgentDAO dao;
    address voter = address(0x11);
    address challenger = address(0x33);

    function setUp() public {
        token = new MockVotesToken();
        address[] memory proposers = new address[](1);
        proposers[0] = address(this);
        address[] memory executors = new address[](1);
        executors[0] = address(0);
        timelock = new TimelockController(0, proposers, executors, address(this));
        dao = new AgentDAO(address(token), timelock);
        timelock.grantRole(timelock.PROPOSER_ROLE(), address(dao));

        token.mint(voter, 4_000e18);
        token.mint(challenger, 2_000e18);
        token.mint(address(0x99), 96_000e18);
        vm.roll(block.number + 1);
    }

    function _propose() internal returns (uint256 pid) {
        address[] memory targets = new address[](1);
        targets[0] = address(this);
        uint256[] memory values = new uint256[](1);
        bytes[] memory calldatas = new bytes[](1);
        calldatas[0] = "";
        vm.startPrank(voter);
        token.approve(address(dao), 1000e18);
        pid = dao.propose(targets, values, calldatas, "bond test", AgentDAO.ProposalType.PARAMETER_CHANGE);
        vm.stopPrank();
    }

    function _challenge(uint256 pid) internal {
        vm.startPrank(challenger);
        token.approve(address(dao), 1000e18);
        dao.challengeProposal(pid);
        vm.stopPrank();
    }

    /// Drive a proposal to Defeated: roll past the 7200+50400-block
    /// voting window but stay inside the challenge-resolution timeout
    /// (challengeEnd + 216000 blocks) so unresolved challenges still block.
    function _defeat(uint256 pid) internal {
        vm.roll(block.number + 100_000);
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Defeated));
    }

    // Pin 1: the audit repro — a decided proposal's bond comes back.
    function test_ClaimBondRefundsDefeatedProposal() public {
        uint256 pid = _propose();
        assertEq(token.balanceOf(voter), 3_000e18); // 4000 - 1000 bond
        _defeat(pid);

        uint256 before_ = token.balanceOf(voter);
        dao.claimBond(pid); // permissionless trigger, pays the proposer
        assertEq(token.balanceOf(voter) - before_, 1000e18);
        assertEq(token.balanceOf(address(dao)), 0);

        vm.expectRevert("Bond already settled");
        dao.claimBond(pid);
    }

    // Pin 2: live proposal and unknown proposal cannot claim.
    function test_ClaimBondRejectsLiveAndUnknown() public {
        uint256 pid = _propose();
        vm.expectRevert("Proposal still live");
        dao.claimBond(pid);
        vm.expectRevert("Unknown proposal");
        dao.claimBond(0xdeadbeef);
    }

    // Pin 3: rejected challenge — challenger bond slashed to proposer,
    // proposal bond still claimable on the normal path.
    function test_RejectedChallengeSlashesBondToProposer() public {
        uint256 pid = _propose();
        _challenge(pid);
        _defeat(pid);

        // Challenge unresolved: settlement is blocked even though the
        // proposal is already Defeated.
        vm.expectRevert("Challenge unresolved");
        dao.claimBond(pid);

        vm.prank(address(timelock)); // #3601: owner is the timelock
        dao.resolveChallenge(pid, false);
        assertEq(token.balanceOf(voter), 4_000e18); // 3000 + 1000 slash
        assertEq(token.balanceOf(challenger), 1_000e18); // bond lost

        dao.claimBond(pid);
        assertEq(token.balanceOf(voter), 5_000e18); // + proposal bond back
        assertEq(token.balanceOf(address(dao)), 0);
    }

    // Pin 4: upheld challenge — challenger takes both bonds, proposal bond
    // is settled and can never be claimed by the proposer.
    function test_UpheldChallengeAwardsBothBondsToChallenger() public {
        uint256 pid = _propose();
        _challenge(pid);
        _defeat(pid);

        vm.prank(address(timelock));
        dao.resolveChallenge(pid, true);
        assertEq(token.balanceOf(challenger), 3_000e18); // 2000 - 1000 + 2000
        assertEq(token.balanceOf(voter), 3_000e18); // bond forfeit

        vm.expectRevert("Bond already settled");
        dao.claimBond(pid);
        assertEq(token.balanceOf(address(dao)), 0);
    }

    // Pin 5: owner never rules — after the resolution timeout claimBond
    // treats the challenge as rejected so bonds cannot strand.
    function test_UnresolvedChallengeTimesOutAsRejected() public {
        uint256 pid = _propose();
        _challenge(pid);
        _defeat(pid);

        // Past challengeEnd + 216000-block resolution timeout.
        vm.roll(block.number + 150_000);
        dao.claimBond(pid);
        // proposer: 3000 + 1000 slash + 1000 bond; challenger keeps 1000.
        assertEq(token.balanceOf(voter), 5_000e18);
        assertEq(token.balanceOf(challenger), 1_000e18);
        assertEq(token.balanceOf(address(dao)), 0);
    }

    // Pin 6 (validator rework): the execute-before-owner-ruling ordering.
    // A challenged proposal that passes must NOT settle the proposer bond
    // while the challenge is unresolved — execution is blocked until the
    // owner rules or the timeout treats it as rejected, and every bond
    // settles exactly once.
    function test_ExecuteBlockedUntilChallengeResolvedOrTimeout() public {
        // EOA target so the timelock call succeeds; args are needed
        // verbatim to schedule the identical batch below.
        address[] memory t = new address[](1);
        t[0] = address(0xBEEF);
        uint256[] memory v = new uint256[](1);
        bytes[] memory c = new bytes[](1);
        c[0] = "";
        vm.startPrank(voter);
        token.approve(address(dao), 1000e18);
        uint256 pid = dao.propose(t, v, c, "exec challenge", AgentDAO.ProposalType.PARAMETER_CHANGE);
        vm.stopPrank();
        _challenge(pid);

        // Pass the vote on the block clock (#3596): challengeEnd ≈
        // proposeBlock + 21600, so roll past it (still inside the
        // 50400-block voting period) to lift the freeze, vote, then roll
        // past the deadline -> Succeeded.
        vm.roll(block.number + 22000);
        vm.prank(voter);
        dao.castVote(pid, 1);
        vm.prank(challenger);
        dao.castVote(pid, 1); // 6000 >= 4% quorum of 102000
        vm.roll(block.number + 40000); // past votingPeriod -> Succeeded
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Succeeded));

        // Schedule the identical batch directly on the timelock — the
        // same op queue() would create (salt = bytes20(dao) ^ descHash).
        bytes32 descHash = keccak256(bytes("exec challenge"));
        // delay=0 schedules at the current timestamp — warp first so the
        // stored timestamp isn't 1 (TimelockController's DONE_TIMESTAMP
        // sentinel, which would read the op as already Done).
        vm.warp(block.timestamp + 1);
        timelock.scheduleBatch(t, v, c, bytes32(0), bytes20(address(dao)) ^ descHash, 0);

        // Within the resolution timeout (challengeEnd + 216000 blocks):
        // execute is blocked BEFORE the proposer bond can settle.
        vm.expectRevert("Challenge unresolved");
        dao.execute(pid);

        // Past the timeout: the challenge is treated as rejected —
        // challenger bond slashed to proposer, proposal bond refunded,
        // proposal executes, and no later ruling can pay twice.
        vm.roll(block.number + 200000);
        dao.execute(pid);
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Executed));
        assertEq(token.balanceOf(voter), 5_000e18); // 3000 + 1000 slash + 1000 refund
        assertEq(token.balanceOf(challenger), 1_000e18); // bond slashed, kept 1000
        assertEq(token.balanceOf(address(dao)), 0);

        vm.prank(address(timelock)); // #3601: owner is the timelock
        vm.expectRevert("Already resolved");
        dao.resolveChallenge(pid, true);
        vm.expectRevert("Bond already settled");
        dao.claimBond(pid);
        assertEq(token.balanceOf(address(dao)), 0);
    }

    // Pin 7: a challenge cannot be upheld after the resolution timeout —
    // it is treated as rejected so a late ruling cannot resurrect it.
    function test_LateUpheldRulingRejected() public {
        uint256 pid = _propose();
        _challenge(pid);
        _defeat(pid);

        vm.roll(block.number + 150000); // past challengeEnd + 216000 blocks
        vm.prank(address(timelock));
        vm.expectRevert("Challenge resolution expired");
        dao.resolveChallenge(pid, true);

        // Settlement still completes via the timeout path.
        dao.claimBond(pid);
        assertEq(token.balanceOf(voter), 5_000e18);
        assertEq(token.balanceOf(challenger), 1_000e18);
        assertEq(token.balanceOf(address(dao)), 0);
    }
}
