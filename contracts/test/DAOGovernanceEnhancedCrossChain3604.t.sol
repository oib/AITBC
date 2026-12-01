// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernanceEnhanced.sol";
import "../contracts/ContractRegistry.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract CcMockToken is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10 ** 18);
    }
}

/// Stand-in for the (nonexistent) CrossChainGovernance implementation.
/// Records the calls the DAO makes so pins can assert the executed
/// payload uses a selector the ICrossChainGovernance interface declares.
contract MockCrossChainGovernance {
    uint256 public submitCalls;
    uint256 public lastSourceChainId;
    bytes32 public lastProposalHash;
    uint256 public voteCalls;
    address public lastVoteCaller;

    function submitCrossChainProposal(uint256 sourceChainId, bytes32 proposalHash) external {
        submitCalls++;
        lastSourceChainId = sourceChainId;
        lastProposalHash = proposalHash;
    }

    function validateCrossChainVote(uint256, bytes32) external {
        voteCalls++;
        lastVoteCaller = msg.sender;
    }

    function executeCrossChainProposal(uint256) external {}

    function getCrossChainProposal(uint256) external pure returns (bytes32, uint256, bool) {
        return (bytes32(0), 0, false);
    }
}

/// Inert stub — only needs code at its address for registry checks.
contract MarkerStub {}

/// Minimal PerformanceAggregator — _updateVotingPower calls
/// getReputationScore + calculateAPYMultiplier on every stake.
contract StubPerformanceAggregator {
    function getReputationScore(address) external pure returns (uint256) {
        return 0;
    }

    function calculateAPYMultiplier(uint256) external pure returns (uint256) {
        return 10000; // 1x
    }
}

/**
 * Pins issue #3604: DAOGovernanceEnhanced's cross-chain path could not do
 * anything real —
 *  - initialize() reverted ContractNotFound unless a contract was
 *    registered as "CrossChainGovernance" (which does not exist);
 *  - the executed payload called validateCrossChainProposal(uint256,bytes32),
 *    a function ICrossChainGovernance does not declare, so every passed
 *    cross-chain proposal ended ExecutionFailed;
 *  - validateCrossChainVote was an ownerless passthrough that made the DAO
 *    call the cross-chain contract with an arbitrary proof.
 *
 * #3585 update: registry registration under the "CrossChainGovernance" id
 * no longer binds anything — the owner opts in explicitly via
 * setCrossChainGovernance(). Tests that exercise the cross-chain path call
 * the setter; test_RegistryRegistrationAloneDoesNotBind pins that the id
 * alone leaves the feature off.
 */
contract DAOGovernanceEnhancedCrossChain3604Test is Test {
    CcMockToken token;
    ContractRegistry registry;
    DAOGovernanceEnhanced dao;
    MockCrossChainGovernance cc;

    address voter = address(0xA77AC);
    address stranger = address(0x5E7715);

    uint256 constant MIN_STAKE = 100 * 10 ** 18;
    uint256 constant QUORUM = 1000 * 10 ** 18;

    function _initWithCc(bool withCc) internal {
        registry = new ContractRegistry();
        cc = new MockCrossChainGovernance();
        dao = new DAOGovernanceEnhanced(address(token), MIN_STAKE);
        // "DAOGovernanceEnhanced" is only a self-registration marker;
        // initialize() needs getContract(id) to succeed, so pre-register it.
        // (Distinct address — the registry forbids one address under two ids.)
        registry.registerContract(
            keccak256(abi.encodePacked("DAOGovernanceEnhanced")), address(new MarkerStub())
        );
        // The other two integrations are always registered so the fixture
        // isolates the cross-chain findings (pre-fix initialize required
        // all three; post-fix they are optional).
        registry.registerContract(
            keccak256(abi.encodePacked("TreasuryManager")), address(new MarkerStub())
        );
        registry.registerContract(
            keccak256(abi.encodePacked("PerformanceAggregator")), address(new StubPerformanceAggregator())
        );
        if (withCc) {
            registry.registerContract(
                keccak256(abi.encodePacked("CrossChainGovernance")), address(cc)
            );
        }
        dao.initialize(address(registry));
        // #3585: registering the id does NOT bind crossChainGovernance —
        // tests that need the feature opt in via the owner setter below.
    }

    function setUp() public {
        token = new CcMockToken();
        token.transfer(voter, 10_000 * 10 ** 18);
    }

    function _stakeVoter() internal {
        vm.startPrank(voter);
        token.approve(address(dao), 10_000 * 10 ** 18);
        dao.stake(QUORUM);
        vm.stopPrank();
    }

    /// initialize() must succeed when CrossChainGovernance (or any other
    /// integration) is simply not registered — pre-fix it reverted
    /// ContractNotFound inside getContract.
    function test_InitializeWithoutCrossChainGovernance() public {
        _initWithCc(false);
        assertEq(address(dao.crossChainGovernance()), address(0));
    }

    /// #3585 decisive pin: a contract registered under the
    /// "CrossChainGovernance" id WITHOUT an explicit
    /// setCrossChainGovernance call must not become the binding — the old
    /// auto-resolution made any registered contract an allowed proposal
    /// target and vote passthrough. Dies on the pre-fix code, which bound
    /// it during initialize().
    function test_RegistryRegistrationAloneDoesNotBind() public {
        _initWithCc(true); // id registered, setter never called
        assertEq(address(dao.crossChainGovernance()), address(0));
        assertFalse(dao.allowedTargets(address(cc)));

        _stakeVoter();
        vm.roll(block.number + 1);
        vm.prank(voter);
        vm.expectRevert("Cross-chain governance not configured");
        dao.submitCrossChainProposal(7, bytes32(uint256(1)), "cc");
    }

    /// With no cross-chain contract configured, submitting a cross-chain
    /// proposal must revert instead of creating an unexecutable proposal.
    function test_SubmitCrossChainRequiresConfigured() public {
        _initWithCc(false);
        _stakeVoter();
        vm.roll(block.number + 1);
        vm.prank(voter);
        vm.expectRevert("Cross-chain governance not configured");
        dao.submitCrossChainProposal(7, bytes32(uint256(1)), "cc");
    }

    /// A passed cross-chain proposal must execute the interface-declared
    /// submitCrossChainProposal(uint256,bytes32) on the configured contract
    /// — pre-fix the payload called a nonexistent
    /// validateCrossChainProposal and the proposal ended ExecutionFailed.
    function test_CrossChainProposalExecutesInterfaceCall() public {
        _initWithCc(true);
        // #3585: the owner opts the integration in explicitly; the setter
        // also allowlists the target, which proposal execution requires.
        dao.setCrossChainGovernance(address(cc));
        _stakeVoter();
        vm.roll(block.number + 1);
        vm.prank(voter);
        uint256 pid = dao.submitCrossChainProposal(7, bytes32(uint256(0xC0FFEE)), "cc-desc");
        vm.prank(voter);
        dao.castVote(pid, 1);
        vm.warp(block.timestamp + 7 days + dao.executionDelay() + 1);

        (, , DAOGovernanceEnhanced.ProposalState s, , , , , , ) = dao.getProposalInfo(pid);
        assertEq(uint256(s), uint256(DAOGovernanceEnhanced.ProposalState.Active));

        dao.executeProposal(pid);
        (, , s, , , , , , ) = dao.getProposalInfo(pid);
        assertEq(uint256(s), uint256(DAOGovernanceEnhanced.ProposalState.Executed));
        assertEq(cc.submitCalls(), 1);
        assertEq(cc.lastSourceChainId(), 7);
        assertEq(cc.lastProposalHash(), bytes32(uint256(0xC0FFEE)));
    }

    /// validateCrossChainVote forwards a call as the DAO — strangers must
    /// not reach it; the owner path must arrive with msg.sender == dao.
    function test_ValidateCrossChainVoteOwnerOnly() public {
        _initWithCc(true);
        dao.setCrossChainGovernance(address(cc));

        vm.prank(stranger);
        vm.expectRevert();
        dao.validateCrossChainVote(1, bytes32(uint256(9)));
        assertEq(cc.voteCalls(), 0);

        dao.validateCrossChainVote(1, bytes32(uint256(9)));
        assertEq(cc.voteCalls(), 1);
        assertEq(cc.lastVoteCaller(), address(dao));
    }
}
