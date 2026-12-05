// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/AgentDAO.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/governance/utils/IVotes.sol";

/// Minimal IVotes token: checkpointed power = balance recorded at mint.
/// The DAO's GovernorVotes base requires an IVotes token (#1117).
/// #3586: timestamp clock to mirror the production AITBCGovernanceToken —
/// AgentDAO's delay/period/challenge constants are now SECONDS, so tests
/// must vm.warp() (not vm.roll()) to move Governor time.
contract MockVotesToken is IERC20, IVotes {
    string public constant name = "Mock";
    string public constant symbol = "MCK";
    uint8 public constant decimals = 18;
    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    mapping(address => uint256[]) _ckTimes;
    mapping(address => uint256[]) _ckVotes;
    uint256[] _supTimes;
    uint256[] _supValues;

    function _checkpointVotes(address acct) internal {
        uint256 t = block.timestamp;
        _ckTimes[acct].push(t);
        _ckVotes[acct].push(balanceOf[acct]);
        _supTimes.push(t);
        _supValues.push(totalSupply);
    }

    function mint(address to, uint256 amount) external {
        balanceOf[to] += amount;
        totalSupply += amount;
        _checkpointVotes(to);
    }
    function transfer(address to, uint256 amount) external returns (bool) {
        balanceOf[msg.sender] -= amount;
        balanceOf[to] += amount;
        _checkpointVotes(to);
        return true;
    }
    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        return true;
    }
    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        allowance[from][msg.sender] -= amount;
        balanceOf[from] -= amount;
        balanceOf[to] += amount;
        return true;
    }
    // IVotes — timestamp clock, strictly-before lookups, no future
    // revert: mirrors AITBCGovernanceToken's #3586 surface.
    function clock() public view returns (uint48) { return uint48(block.timestamp); }
    // solhint-disable-next-line func-name-mixedcase
    function CLOCK_MODE() public pure returns (string memory) { return "mode=timestamp&from=default"; }
    function getVotes(address account) external view returns (uint256) { return balanceOf[account]; }
    function getPastVotes(address account, uint256 timepoint) public view returns (uint256) {
        uint256[] storage votes = _ckVotes[account];
        uint256[] storage times = _ckTimes[account];
        uint256 i = times.length;
        while (i > 0) {
            if (times[i - 1] < timepoint) return votes[i - 1];
            i--;
        }
        return 0;
    }
    function getPastTotalSupply(uint256 timepoint) external view returns (uint256) {
        uint256 i = _supTimes.length;
        while (i > 0) {
            if (_supTimes[i - 1] < timepoint) return _supValues[i - 1];
            i--;
        }
        return 0;
    }
    function delegates(address account) external pure returns (address) { return account; }
    function delegate(address) external pure {}
    function delegateBySig(address, uint256, uint256, uint8, bytes32, bytes32) external pure {}
}

contract AgentDAO1117Test is Test {
    MockVotesToken token;
    TimelockController timelock;
    AgentDAO dao;
    address voter = address(0x11);
    address noPower = address(0x22);

    function setUp() public {
        token = new MockVotesToken();
        address[] memory proposers = new address[](1);
        proposers[0] = address(this);
        address[] memory executors = new address[](1);
        executors[0] = address(0);
        timelock = new TimelockController(0, proposers, executors, address(this));
        dao = new AgentDAO(address(token), timelock);
        timelock.grantRole(timelock.PROPOSER_ROLE(), address(dao));

        // voter holds 4% (< 5% cap); filler holders make up quorum supply
        token.mint(voter, 4_000e18);
        token.mint(address(0x99), 96_000e18);
        // #3586: timestamp clock — checkpoints must be strictly before
        // clock()-1 when propose() runs its threshold read.
        vm.warp(block.timestamp + 10);
    }

    function _propose(AgentDAO.ProposalType t) internal returns (uint256 pid) {
        address[] memory targets = new address[](1);
        targets[0] = address(this);
        uint256[] memory values = new uint256[](1);
        bytes[] memory calldatas = new bytes[](1);
        calldatas[0] = "";
        vm.startPrank(voter);
        token.approve(address(dao), 1000e18);
        pid = dao.propose(targets, values, calldatas, "test", t);
        vm.stopPrank();
    }

    // Pin 1: the dead vote path — snapshot power is real now, so a vote
    // through the custom entrypoint actually succeeds.
    function test_VoteSucceedsWithRealSnapshotPower() public {
        uint256 pid = _propose(AgentDAO.ProposalType.PARAMETER_CHANGE);
        vm.warp(block.timestamp + 90_000); // past the 86400s votingDelay, inside the period
        vm.prank(voter);
        uint256 votes = dao.castVoteWithReason(pid, 1, "yes");
        assertGt(votes, 0);
    }

    // Pin 2a: inherited castVote is not a bypass — a challenged proposal
    // still refuses a vote through it.
    function test_InheritedCastVoteHonorsChallengeFreeze() public {
        uint256 pid = _propose(AgentDAO.ProposalType.PARAMETER_CHANGE);
        vm.prank(voter);
        token.approve(address(dao), 1000e18);
        vm.prank(voter);
        dao.challengeProposal(pid);
        vm.warp(block.timestamp + 90_000); // past the 86400s votingDelay, inside the period + challenge window
        vm.prank(voter);
        vm.expectRevert("Proposal challenged");
        dao.castVote(pid, 1);
    }

    // Pin 2b: inherited castVote still enforces real snapshot power.
    function test_InheritedCastVoteRejectsNoPower() public {
        uint256 pid = _propose(AgentDAO.ProposalType.PARAMETER_CHANGE);
        vm.warp(block.timestamp + 90_000); // past the 86400s votingDelay, inside the period
        vm.prank(noPower);
        vm.expectRevert("No voting power");
        dao.castVote(pid, 1);
    }

    // Pin 3: the multi-sig count is real — an EMERGENCY execute needs
    // three distinct signer approvals, not a hard-coded 0.
    function test_MultiSigCountGatesEmergencyExecute() public {
        uint256 pid = _propose(AgentDAO.ProposalType.EMERGENCY_ACTION);
        assertEq(dao.getMultiSigApprovals(pid), 0);
        // #3601: owner is the timelock — signer admin goes through it.
        vm.prank(address(timelock));
        dao.addMultiSigSigner(address(0xA1));
        vm.prank(address(timelock));
        dao.addMultiSigSigner(address(0xA2));
        vm.prank(address(0xA1));
        dao.approveMultiSig(pid);
        vm.prank(address(0xA1));
        vm.expectRevert("Already approved");
        dao.approveMultiSig(pid); // no double-count
        assertEq(dao.getMultiSigApprovals(pid), 1);
        vm.prank(address(0xA2));
        dao.approveMultiSig(pid);
        dao.approveMultiSig(pid); // deployer is signer #3
        assertEq(dao.getMultiSigApprovals(pid), 3);
    }

    // Pin (#1464): propose() must not self-approve the proposer into the
    // multi-sig count. The old assignment-in-require recorded ANY proposer
    // as an approver without the multiSigSigners check — a non-signer got a
    // free seat, and a signer-proposer was recorded without the count (so a
    // later approveMultiSig reverted "Already approved" while never having
    // been counted). Now only a genuine signer occupies a seat, counted once.
    function test_MultiSigSeatOnlyForSignerProposer() public {
        // Non-signer proposer: no approval recorded, count stays 0.
        uint256 pid = _propose(AgentDAO.ProposalType.EMERGENCY_ACTION);
        assertEq(dao.getMultiSigApprovals(pid), 0);
        assertFalse(dao.multiSigApprovals(pid, voter));

        // Signer proposer: legitimately occupies one counted seat. The
        // description must differ — an identical proposal hash would
        // collide with pid above.
        vm.prank(address(timelock));
        dao.addMultiSigSigner(voter);
        address[] memory targets = new address[](1);
        targets[0] = address(this);
        uint256[] memory values = new uint256[](1);
        bytes[] memory calldatas = new bytes[](1);
        calldatas[0] = "";
        vm.startPrank(voter);
        token.approve(address(dao), 1000e18);
        uint256 pid2 = dao.propose(
            targets, values, calldatas, "test signer", AgentDAO.ProposalType.EMERGENCY_ACTION
        );
        vm.stopPrank();
        assertEq(dao.getMultiSigApprovals(pid2), 1);
        assertTrue(dao.multiSigApprovals(pid2, voter));

        // ...and cannot double-approve through approveMultiSig.
        vm.prank(voter);
        vm.expectRevert("Already approved");
        dao.approveMultiSig(pid2);
        assertEq(dao.getMultiSigApprovals(pid2), 1);
    }

    function _succeeded(AgentDAO.ProposalType t) internal returns (uint256 pid) {
        pid = _propose(t);
        vm.warp(block.timestamp + 90_000); // past the 86400s votingDelay, inside the period
        vm.prank(voter);
        dao.castVote(pid, 1);
        vm.warp(block.timestamp + 620_000); // past votingPeriod -> Succeeded
    }

    function _args(uint256 pid)
        internal
        view
        returns (address[] memory, uint256[] memory, bytes[] memory, bytes32)
    {
        pid;
        address[] memory t = new address[](1); t[0] = address(this);
        uint256[] memory v = new uint256[](1);
        bytes[] memory c = new bytes[](1); c[0] = "";
        return (t, v, c, keccak256(bytes("test")));
    }

    // Pin 4a: the 4-arg OZ execute is not a bypass — too few multi-sig
    // approvals reverts like execute(proposalId); with the approvals in it
    // runs the real execution path.
    function test_FourArgExecuteEnforcesMultiSig() public {
        uint256 pid = _propose(AgentDAO.ProposalType.EMERGENCY_ACTION);
        (address[] memory t, uint256[] memory v, bytes[] memory c, bytes32 h) = _args(pid);
        // make it succeed: vote + roll past the period
        vm.warp(block.timestamp + 90_000); // past the 86400s votingDelay, inside the period
        vm.prank(voter);
        dao.castVote(pid, 1);
        vm.warp(block.timestamp + 620_000);
        vm.expectRevert("Insufficient multi-sig approvals");
        dao.execute(t, v, c, h);
    }

    // Pin 4b: unknown proposal reverts through the 4-arg entrypoint.
    function test_FourArgExecuteRejectsUnknownProposal() public {
        address[] memory t = new address[](1); t[0] = address(0xBEEF);
        uint256[] memory v = new uint256[](1);
        bytes[] memory c = new bytes[](1); c[0] = "";
        vm.expectRevert("Unknown proposal");
        dao.execute(t, v, c, keccak256(bytes("never proposed")));
    }

    // Pin 4c (#3596/#3586): the challenge window is a timestamp range
    // ending inside the voting period — once it lapses a challenged
    // proposal executes normally (it reaches the multi-sig gate, not
    // "Proposal challenged").
    function test_FourArgExecuteAfterChallengeWindowLapses() public {
        uint256 pid = _propose(AgentDAO.ProposalType.EMERGENCY_ACTION);
        (address[] memory t, uint256[] memory v, bytes[] memory c, bytes32 h) = _args(pid);
        vm.prank(voter);
        token.approve(address(dao), 1000e18);
        vm.prank(voter);
        dao.challengeProposal(pid); // inside the window
        // challengeEnd = snapshot.timestamp + 86400 + 172800 = +259200;
        // voting deadline = +86400 + 604800 = +691200. +300000 is past
        // the window, still inside voting.
        vm.warp(block.timestamp + 300_000);
        vm.prank(voter);
        dao.castVote(pid, 1);
        vm.warp(block.timestamp + 450_000); // past votingPeriod -> Succeeded
        // #4217: the unresolved-challenge hold no longer extends queue/
        // execute past the challenge window — the freeze ended at
        // challengeEnd (T+259200), so this execute reaches the multi-sig
        // gate directly; the warp is kept only to stay well past it.
        vm.warp(block.timestamp + 2_200_000);
        vm.expectRevert("Insufficient multi-sig approvals");
        dao.execute(t, v, c, h);
    }
}
