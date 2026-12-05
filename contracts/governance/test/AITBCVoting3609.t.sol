// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AITBCGovernanceToken.sol";
import "../src/AITBCVoting.sol";

/// #3609 pins: finalizeProposal resolves an Active proposal to Passed or
/// Rejected once voting ends, only a Passed proposal inside its execution
/// window can execute, and the proposer threshold reads PAST voting power
/// so a same-block (flash) position cannot open a proposal.

contract ExecTarget3609 {
    uint256 public calls;
    function bump() external {
        calls++;
    }
}

/// #4218: a payout-style target that calls back into executeProposal while
/// the proposal's external call is still in flight. pid is set after
/// proposal creation (the execution delay leaves ample time).
contract ReentrantTarget4218 {
    AITBCVoting public voting;
    bytes32 public pid;
    uint256 public calls;
    bool public attempted;
    bool public reentrySucceeded;

    constructor(AITBCVoting _voting) {
        voting = _voting;
    }

    function setPid(bytes32 _pid) external {
        pid = _pid;
    }

    function bump() external {
        calls++;
        if (!attempted) {
            attempted = true;
            (bool ok, ) = address(voting).call(abi.encodeCall(AITBCVoting.executeProposal, (pid)));
            reentrySucceeded = ok;
        }
    }
}

contract AITBCVoting3609Test is Test {
    AITBCGovernanceToken token;
    AITBCVoting voting;
    ExecTarget3609 target;

    address whale = address(0x1); // 200M — quorum-capable (quorum = 100M)
    address small = address(0x2); // 2M — above MIN_PROPOSAL_POWER (1M)
    address fresh = address(0x3); // receives tokens in the same block it proposes

    uint256 constant PERIOD = 7 days;

    function setUp() public {
        token = new AITBCGovernanceToken();
        voting = new AITBCVoting(address(token));
        target = new ExecTarget3609();
        token.transfer(whale, 200_000_000 * 10**18);
        token.transfer(small, 2_000_000 * 10**18);
        vm.warp(block.timestamp + 1); // checkpoints must predate proposal creation
    }

    function _propose(address proposer) internal returns (bytes32) {
        vm.prank(proposer);
        return voting.createProposal(
            "t",
            "title",
            "d",
            abi.encode(address(target), abi.encodeCall(ExecTarget3609.bump, ())),
            PERIOD
        );
    }

    function _votingEnd(bytes32 pid) internal view returns (uint256) {
        return voting.getProposal(pid).votingEnd;
    }

    // ── finalizeProposal ──────────────────────────────────────────────

    function test_FinalizePassesOnQuorumAndYesMajority() public {
        bytes32 pid = _propose(whale);
        vm.prank(whale);
        voting.vote(pid, true);

        uint256 vend = _votingEnd(pid);

        // Boundary matches vote(): voting is still open AT votingEnd, so
        // finalize must refuse there — and a last-minute vote still counts.
        vm.warp(vend);
        vm.prank(small);
        voting.vote(pid, true); // 2M yes, still inside the window
        vm.expectRevert("Voting still active");
        voting.finalizeProposal(pid);

        // One second past the end the vote resolves to Passed.
        vm.warp(vend + 1);
        vm.expectEmit(true, false, false, true);
        emit AITBCVoting.ProposalFinalized(pid, AITBCVoting.ProposalStatus.Passed);
        voting.finalizeProposal(pid);
        assertEq(uint256(voting.getProposal(pid).status), uint256(AITBCVoting.ProposalStatus.Passed));
    }

    function test_FinalizeRejectsWhenQuorumUnmet() public {
        bytes32 pid = _propose(whale);
        // whale does not vote; only small's 2M yes — far below the 100M quorum
        vm.prank(small);
        voting.vote(pid, true);

        vm.warp(_votingEnd(pid) + 1);
        vm.expectEmit(true, false, false, true);
        emit AITBCVoting.ProposalFinalized(pid, AITBCVoting.ProposalStatus.Rejected);
        voting.finalizeProposal(pid);
        assertEq(uint256(voting.getProposal(pid).status), uint256(AITBCVoting.ProposalStatus.Rejected));
    }

    function test_FinalizeRejectsWhenNoOutvotesYes() public {
        bytes32 pid = _propose(whale);
        vm.prank(whale);
        voting.vote(pid, false); // 200M no — quorum is met (202M total)
        vm.prank(small);
        voting.vote(pid, true);  // 2M yes

        vm.warp(_votingEnd(pid) + 1);
        voting.finalizeProposal(pid);
        assertEq(uint256(voting.getProposal(pid).status), uint256(AITBCVoting.ProposalStatus.Rejected));
    }

    function test_FinalizeRevertsOnTerminalAndUnknown() public {
        // Unknown proposal sits at Draft — not Active.
        vm.expectRevert("Proposal not active");
        voting.finalizeProposal(keccak256("no-such-proposal"));

        // Passed is terminal: a second finalize reverts.
        bytes32 passed = _propose(whale);
        vm.prank(whale);
        voting.vote(passed, true);
        vm.warp(_votingEnd(passed) + 1);
        voting.finalizeProposal(passed);
        vm.expectRevert("Proposal not active");
        voting.finalizeProposal(passed);

        // Rejected is terminal too.
        bytes32 rejected = _propose(whale);
        vm.prank(whale);
        voting.vote(rejected, false);
        vm.warp(_votingEnd(rejected) + 1);
        voting.finalizeProposal(rejected);
        vm.expectRevert("Proposal not active");
        voting.finalizeProposal(rejected);

        // Executed is terminal: finalize after a successful execute reverts.
        bytes32 executed = _propose(whale);
        vm.prank(whale);
        voting.vote(executed, true);
        uint256 vend = _votingEnd(executed);
        vm.warp(vend + voting.EXECUTION_DELAY());
        voting.finalizeProposal(executed);
        voting.executeProposal(executed);
        vm.expectRevert("Proposal not active");
        voting.finalizeProposal(executed);
    }

    // ── executeProposal gates ─────────────────────────────────────────

    function test_ExecuteRevertsOnUnfinalizedActive() public {
        bytes32 pid = _propose(whale);
        vm.prank(whale);
        voting.vote(pid, true);

        // Well past voting end AND the execution delay, but still Active —
        // nothing has resolved the vote yet.
        vm.warp(_votingEnd(pid) + voting.EXECUTION_DELAY() + 1);
        vm.expectRevert("Proposal not passed");
        voting.executeProposal(pid);
    }

    function test_ExecuteRevertsOnRejected() public {
        bytes32 pid = _propose(whale);
        vm.prank(whale);
        voting.vote(pid, false);

        uint256 vend = _votingEnd(pid);
        vm.warp(vend + voting.EXECUTION_DELAY());
        voting.finalizeProposal(pid);
        assertEq(uint256(voting.getProposal(pid).status), uint256(AITBCVoting.ProposalStatus.Rejected));

        vm.expectRevert("Proposal not passed");
        voting.executeProposal(pid);
    }

    function test_ExecuteRevertsBeforeDelayEvenWhenPassed() public {
        bytes32 pid = _propose(whale);
        vm.prank(whale);
        voting.vote(pid, true);

        uint256 vend = _votingEnd(pid);
        vm.warp(vend + 1); // finalized, but EXECUTION_DELAY not yet met
        voting.finalizeProposal(pid);
        vm.expectRevert("Execution delay not met");
        voting.executeProposal(pid);
    }

    function test_ExecuteRevertsAfterExecutionWindow() public {
        bytes32 pid = _propose(whale);
        vm.prank(whale);
        voting.vote(pid, true);

        uint256 vend = _votingEnd(pid);
        vm.warp(vend + 1);
        voting.finalizeProposal(pid);
        assertEq(uint256(voting.getProposal(pid).status), uint256(AITBCVoting.ProposalStatus.Passed));

        // One second past votingEnd + EXECUTION_WINDOW the Passed proposal
        // has lapsed and can never execute.
        vm.warp(vend + voting.EXECUTION_WINDOW() + 1);
        vm.expectRevert("Execution window expired");
        voting.executeProposal(pid);
        // Status stays Passed — it did pass; it just expired unexecuted.
        assertEq(uint256(voting.getProposal(pid).status), uint256(AITBCVoting.ProposalStatus.Passed));
    }

    function test_PassedProposalExecutesWithinWindow() public {
        bytes32 pid = _propose(whale);
        vm.prank(whale);
        voting.vote(pid, true);

        uint256 vend = _votingEnd(pid);
        vm.warp(vend + 1);
        voting.finalizeProposal(pid);

        // Exactly at the EXECUTION_DELAY boundary the call is allowed.
        vm.warp(vend + voting.EXECUTION_DELAY());
        voting.executeProposal(pid);
        assertEq(uint256(voting.getProposal(pid).status), uint256(AITBCVoting.ProposalStatus.Executed));
        assertEq(target.calls(), 1, "the encoded call actually ran");
    }

    // ── executeProposal reentrancy (#4218) ────────────────────────────

    function test_ExecuteProposalRejectsReentrantCall() public {
        ReentrantTarget4218 evil = new ReentrantTarget4218(voting);

        vm.prank(whale);
        bytes32 pid = voting.createProposal(
            "t",
            "payout",
            "d",
            abi.encode(address(evil), abi.encodeCall(ReentrantTarget4218.bump, ())),
            PERIOD
        );
        evil.setPid(pid);

        vm.prank(whale);
        voting.vote(pid, true);

        uint256 vend = _votingEnd(pid);
        vm.warp(vend + 1);
        voting.finalizeProposal(pid);
        vm.warp(vend + voting.EXECUTION_DELAY());

        voting.executeProposal(pid);

        // The re-entered executeProposal must revert (nonReentrant), so the
        // approved call ran exactly once and the reentry attempt failed.
        assertEq(evil.calls(), 1, "proposal call executed more than once");
        assertFalse(evil.reentrySucceeded(), "reentrant executeProposal succeeded");
        assertEq(uint256(voting.getProposal(pid).status), uint256(AITBCVoting.ProposalStatus.Executed));
    }

    // ── proposer threshold reads past power ───────────────────────────

    function test_SameBlockPowerCannotPropose() public {
        // fresh receives a large bag and tries to open a proposal in the
        // SAME block — the position is flash-equivalent, so its checkpoint
        // is not strictly in the past and must not count.
        vm.prank(whale);
        token.transfer(fresh, 50_000_000 * 10**18);

        vm.prank(fresh);
        vm.expectRevert("Below proposal threshold");
        voting.createProposal("t", "flash", "d", bytes(""), PERIOD);

        // Once the checkpoint is strictly in the past the same balance
        // does count — the rejection was the same-block exclusion.
        vm.warp(block.timestamp + 1);
        vm.prank(fresh);
        bytes32 pid = voting.createProposal("t", "flash", "d", bytes(""), PERIOD);
        assertEq(voting.getProposal(pid).proposer, fresh);
    }
}
