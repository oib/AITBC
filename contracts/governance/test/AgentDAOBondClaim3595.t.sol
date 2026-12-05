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
        // #3586: timestamp clock — age checkpoints past clock()-1.
        vm.warp(block.timestamp + 10);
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

    /// Drive a proposal to Defeated: warp past the 86400+604800-second
    /// voting window but stay inside the challenge-resolution timeout
    /// (challengeEnd + 2592000s) so unresolved challenges still block.
    /// Timeline from propose at T: deadline T+691200, challengeEnd
    /// T+259200, resolution deadline T+2851200 — +700000 lands Defeated
    /// inside the timeout.
    function _defeat(uint256 pid) internal {
        vm.warp(block.timestamp + 700_000);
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

        // Past challengeEnd + 2592000s resolution timeout (deadline was
        // ~T+2851200; _defeat left us at ~T+700010).
        vm.warp(block.timestamp + 2_200_000);
        dao.claimBond(pid);
        // proposer: 3000 + 1000 slash + 1000 bond; challenger keeps 1000.
        assertEq(token.balanceOf(voter), 5_000e18);
        assertEq(token.balanceOf(challenger), 1_000e18);
        assertEq(token.balanceOf(address(dao)), 0);
    }

    // Pin 6 (reworked #4217): the unresolved-challenge hold no longer
    // blocks queue/execute past the challenge window — the freeze ends at
    // challengeEnd, matching the guard's documented intent (the old
    // _expireUnresolvedChallenge held execution for challengeEnd + 30
    // days, ~day 33, and resolveChallenge is timelock-owned so the early
    // exit needed a second challengeable proposal). The 30-day resolution
    // hold now applies only to bond settlement: execute defers the
    // proposer-bond refund while the challenge is unresolved, and every
    // bond still settles exactly once.
    function test_QueueExecuteAllowedAfterChallengeWindowBondDeferred() public {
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

        // challengeEnd = snapshot + 86400 + 172800 ≈ T+259200 (day 3).
        // Warp just past it — still inside the 604800s voting period —
        // and voting resumes: the freeze lifted at the window lapse, not
        // at challengeEnd + 30 days.
        vm.warp(block.timestamp + 300_000);
        vm.prank(voter);
        dao.castVote(pid, 1);
        vm.prank(challenger);
        dao.castVote(pid, 1); // 6000 >= 4% quorum of 102000
        vm.warp(block.timestamp + 450_000); // past votingPeriod -> Succeeded (~day 8)
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Succeeded));

        // Queue + execute succeed with the challenge still unresolved —
        // previously both reverted "Challenge unresolved" until ~day 33.
        bytes32 descHash = keccak256(bytes("exec challenge"));
        vm.warp(block.timestamp + 1);
        dao.queue(t, v, c, descHash);
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Queued));
        dao.execute(pid);
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Executed));

        // The proposer bond was NOT refunded at execute — both bonds stay
        // parked for the resolution path so an upheld ruling can still
        // award challengerBond + proposalBond.
        assertEq(token.balanceOf(voter), 3_000e18);
        assertEq(token.balanceOf(challenger), 1_000e18);
        assertEq(token.balanceOf(address(dao)), 2_000e18);

        // Within the resolution timeout claimBond still holds.
        vm.expectRevert("Challenge unresolved");
        dao.claimBond(pid);

        // Owner upholds inside the window: challenger takes both bonds,
        // exactly once — the deferred refund never double-pays.
        vm.prank(address(timelock)); // #3601: owner is the timelock
        dao.resolveChallenge(pid, true);
        assertEq(token.balanceOf(challenger), 3_000e18); // 1000 + 2000 award
        assertEq(token.balanceOf(voter), 3_000e18); // bond forfeit
        assertEq(token.balanceOf(address(dao)), 0);
        vm.expectRevert("Bond already settled");
        dao.claimBond(pid);
    }

    // Pin 6b (#4217): same window-lapse execution, but the owner never
    // rules — the timeout still treats the challenge as rejected on the
    // bond path, and the deferred bonds settle exactly once.
    function test_ExecuteAllowedThenTimeoutSettlesBondsAsRejected() public {
        address[] memory t = new address[](1);
        t[0] = address(0xBEEF);
        uint256[] memory v = new uint256[](1);
        bytes[] memory c = new bytes[](1);
        c[0] = "";
        vm.startPrank(voter);
        token.approve(address(dao), 1000e18);
        uint256 pid = dao.propose(t, v, c, "exec challenge timeout", AgentDAO.ProposalType.PARAMETER_CHANGE);
        vm.stopPrank();
        _challenge(pid);

        vm.warp(block.timestamp + 300_000);
        vm.prank(voter);
        dao.castVote(pid, 1);
        vm.prank(challenger);
        dao.castVote(pid, 1);
        vm.warp(block.timestamp + 450_000); // Succeeded
        bytes32 descHash = keccak256(bytes("exec challenge timeout"));
        vm.warp(block.timestamp + 1);
        dao.queue(t, v, c, descHash);
        dao.execute(pid);
        assertEq(uint256(dao.state(pid)), uint256(IGovernor.ProposalState.Executed));
        // Bonds deferred at execute: voter 3000, challenger 1000, dao 2000.
        assertEq(token.balanceOf(address(dao)), 2_000e18);

        // Past challengeEnd + 2592000s: claimBond treats the unresolved
        // challenge as rejected — slash to proposer + proposal bond back.
        vm.warp(block.timestamp + 2_200_000);
        dao.claimBond(pid);
        assertEq(token.balanceOf(voter), 5_000e18); // 3000 + 1000 slash + 1000 bond
        assertEq(token.balanceOf(challenger), 1_000e18);
        assertEq(token.balanceOf(address(dao)), 0);
    }

    // Pin 7: a challenge cannot be upheld after the resolution timeout —
    // it is treated as rejected so a late ruling cannot resurrect it.
    function test_LateUpheldRulingRejected() public {
        uint256 pid = _propose();
        _challenge(pid);
        _defeat(pid);

        vm.warp(block.timestamp + 2_200_000); // past challengeEnd + 2592000s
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
