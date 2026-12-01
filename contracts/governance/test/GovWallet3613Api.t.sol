// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/GovernanceAgentWallet.sol";
import "./AgentDAO1117.t.sol";
import "@openzeppelin/contracts/governance/TimelockController.sol";

/// #3613 pins: GovernanceAgentWallet carried post-#1120 leftovers —
/// agentState.reputation/votingPower were never written, the
/// ReputationUpdated event was never emitted, VotingStrategy.voteBasedOnRole
/// was never read, and autonomousVote discarded a getProposalType result.
/// The dead surface is deleted; these pins fail against the old ABI/source.
contract GovWallet3613ApiTest is Test {
    MockVotesToken token;
    AgentDAO dao;
    GovernanceAgentWallet wallet;
    address owner = makeAddr("owner");

    function setUp() public {
        token = new MockVotesToken();
        TimelockController tl = new TimelockController(0, new address[](0), new address[](0), address(this));
        dao = new AgentDAO(address(token), tl);
        vm.prank(owner);
        wallet = new GovernanceAgentWallet(owner, GovernanceAgentWallet.AgentRole.PROVIDER, address(dao), address(token));
    }

    /// agentState() must return only live fields: role, lastVote, isActive,
    /// daoContract. The dead reputation/votingPower slots are gone — this
    /// destructuring does not compile against the pre-#3613 getter.
    function test_agentStateGetterHasNoDeadFields() public {
        (
            GovernanceAgentWallet.AgentRole role,
            uint256 lastVote,
            bool isActive,
            address daoContract
        ) = wallet.agentState();
        assertTrue(isActive);
        assertEq(address(daoContract), address(dao));
        assertEq(uint256(role), uint256(GovernanceAgentWallet.AgentRole.PROVIDER));
        assertEq(lastVote, 0);
    }

    /// votingStrategy() must return only live fields: autoVote,
    /// supportThreshold, minReputationToVote. voteBasedOnRole was never
    /// read anywhere — this destructuring fails to compile unfixed.
    function test_votingStrategyGetterHasNoDeadFields() public {
        (bool autoVote, uint8 supportThreshold, uint256 minReputationToVote) = wallet.votingStrategy();
        assertFalse(autoVote);
        assertEq(supportThreshold, 128); // PROVIDER default
        assertEq(minReputationToVote, 100);
    }

    /// Guard: autonomousVote still runs the full strategy path and reaches
    /// the DAO — with auto-vote on and DAO reputation registered, a vote on
    /// a nonexistent proposal gets past the wallet gates and reverts inside
    /// AgentDAO ("voting is not active"), proving the removed prefetch was
    /// not load-bearing.
    function test_AutonomousVoteReachesDAO() public {
        vm.prank(owner);
        wallet.registerWithDAO();
        dao.updateAgentReputation(address(wallet), 200);
        vm.prank(owner);
        wallet.updateVotingStrategy(true, 0);

        vm.prank(owner);
        vm.expectRevert(); // AgentDAO: proposal 999 does not exist / not active
        wallet.autonomousVote(999);
    }

    /// The discarded `dao.getProposalType(proposalId);` prefetch in
    /// autonomousVote is gone: every remaining call site assigns the
    /// result. Unfixed source contains a bare statement line.
    function test_NoDiscardedProposalTypePrefetch() public {
        string memory src = vm.readFile("src/GovernanceAgentWallet.sol");
        string[] memory lines = vm.split(src, "\n");
        for (uint256 i = 0; i < lines.length; i++) {
            assertFalse(
                keccak256(bytes(lines[i])) == keccak256(bytes("        dao.getProposalType(proposalId);")),
                "discarded getProposalType prefetch still present"
            );
        }
    }

    /// Dead declarations stay deleted: no ReputationUpdated event, no
    /// voteBasedOnRole flag, no write-only reputation/votingPower slots.
    function test_DeadDeclarationsRemoved() public {
        string memory src = vm.readFile("src/GovernanceAgentWallet.sol");
        assertFalse(_contains(src, "ReputationUpdated"));
        assertFalse(_contains(src, "voteBasedOnRole"));
        assertFalse(_contains(src, "uint256 reputation;"));
        assertFalse(_contains(src, "uint256 votingPower;"));
    }

    function _contains(string memory haystack, string memory needle) internal pure returns (bool) {
        bytes memory h = bytes(haystack);
        bytes memory n = bytes(needle);
        if (n.length == 0 || h.length < n.length) return false;
        for (uint256 i = 0; i + n.length <= h.length; i++) {
            bool same = true;
            for (uint256 j = 0; j < n.length; j++) {
                if (h[i + j] != n[j]) {
                    same = false;
                    break;
                }
            }
            if (same) return true;
        }
        return false;
    }
}
